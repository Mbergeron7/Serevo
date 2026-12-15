"""
connectors/sync_engine.py — Sync Engine
=========================================
Executes sync jobs: pulls data from external APIs via platform
connections, applies field/value mappings, and writes to Serevo tables.

Supports PeopleWare (new + legacy APIs) natively, with generic REST
support for other platforms.
"""

import json
import logging
import time
import requests
from datetime import datetime, date, timedelta
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("serevo.sync_engine")

TIMEOUT = 20


def _make_session():
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _get_creds(connection):
    """Parse credentials JSON from an APIConnection."""
    try:
        return json.loads(connection.credentials) if connection.credentials else {}
    except Exception:
        return {}


def _build_headers(connection):
    """Build auth headers from an APIConnection."""
    creds = _get_creds(connection)
    headers = {"Accept": "application/json", "Content-Type": "application/json"}

    if connection.auth_type == "bearer":
        token = creds.get("access_token", "")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif connection.auth_type == "api_key":
        token = creds.get("api_key", "")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif connection.auth_type == "basic":
        import base64
        u = creds.get("username", "")
        p = creds.get("password", "")
        if u:
            b64 = base64.b64encode(f"{u}:{p}".encode()).decode()
            headers["Authorization"] = f"Basic {b64}"

    return headers


def _apply_value_mapping(value, field_name, value_mapping):
    """Apply value mapping if defined for this field."""
    if not value_mapping or field_name not in value_mapping:
        return value
    mapping = value_mapping[field_name]
    return mapping.get(str(value), value)


def _resolve_status_from_color(color):
    """PeopleWare-specific: translate color code to Active/Inactive/LOA."""
    c = str(color)
    if c == "16711680":
        return "LOA"
    if c in ("3739363", "255"):
        return "Inactive"
    return "Active"


def _pick_contract(contracts):
    """PeopleWare-specific: pick the best contract from a list."""
    today = date.today()
    active, past = [], []
    for c in contracts:
        s = c.get("start_date")
        e = c.get("end_date")
        try:
            start = datetime.strptime(s, "%Y-%m-%d").date() if s else None
        except Exception:
            start = None
        try:
            end = datetime.strptime(e, "%Y-%m-%d").date() if e and e != "4000-01-01" else None
        except Exception:
            end = None
        if start and start <= today and (end is None or today <= end):
            active.append((start, c))
        elif end and end < today:
            past.append((start, c))
    if active:
        return max(active, key=lambda x: x[0])[1]
    if past:
        return max(past, key=lambda x: x[0])[1]
    return contracts[0] if contracts else None


def _update_progress(sync_job, step, current=0, total=0, detail=""):
    """Update the sync job's live progress for the UI to poll."""
    from app.models import db
    pct = int((current / total * 100) if total > 0 else 0)
    progress = {"step": step, "current": current, "total": total, "pct": pct, "detail": detail}
    try:
        sync_job.progress_json = json.dumps(progress)
        db.session.commit()
    except Exception:
        db.session.rollback()


# ═══════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ═══════════════════════════════════════════════════════════════

def run_sync_job(sync_job):
    """Execute a sync job. Returns a dict with results."""
    from app.models import db, APIConnection

    connection = APIConnection.query.get(sync_job.connection_id)
    if not connection:
        return {"status": "error", "error": "Connection not found"}

    try:
        # Route to the right sync handler
        if connection.provider == "peopleware":
            result = _sync_peopleware(sync_job, connection)
        else:
            result = _sync_generic(sync_job, connection)

        # Update job status
        sync_job.last_status = "success"
        sync_job.last_records = result.get("pulled", 0)
        sync_job.last_error = ""
        db.session.commit()

        return result

    except Exception as e:
        log.exception(f"Sync job {sync_job.id} failed")
        sync_job.last_status = "error"
        sync_job.last_error = str(e)[:500]
        db.session.commit()
        return {"status": "error", "error": str(e)}


# ═══════════════════════════════════════════════════════════════
# PEOPLEWARE SYNC
# ═══════════════════════════════════════════════════════════════

def _sync_peopleware(sync_job, connection):
    """Route PeopleWare sync to the right handler by sync_type."""
    if sync_job.sync_type == "employees":
        return _pw_sync_employees(sync_job, connection)
    elif sync_job.sync_type == "forecasts":
        return _pw_sync_forecasts(sync_job, connection)
    elif sync_job.sync_type == "aht":
        return _pw_sync_aht(sync_job, connection)
    elif sync_job.sync_type == "requirements":
        return _pw_sync_requirements(sync_job, connection)
    else:
        return {"status": "error", "error": f"Unsupported sync type '{sync_job.sync_type}' for PeopleWare"}


def _cleanup_duplicate_assignments(db):
    """Remove duplicate active junction records (planning units, contracts, skills).
    Keeps the most recent record for each employee and removes older duplicates."""
    from app.models import EmployeePlanningUnit, EmployeeContract
    removed = 0

    # Clean duplicate active planning unit assignments per employee+PU combo
    # (same employee, same PU, both with no end date)
    dup_combos = db.session.query(
        EmployeePlanningUnit.employee_id,
        EmployeePlanningUnit.planning_unit_id,
    ).filter(
        EmployeePlanningUnit.valid_to.is_(None)
    ).group_by(
        EmployeePlanningUnit.employee_id,
        EmployeePlanningUnit.planning_unit_id,
    ).having(
        db.func.count(EmployeePlanningUnit.id) > 1
    ).all()

    for emp_id, pu_id in dup_combos:
        dupes = EmployeePlanningUnit.query.filter(
            EmployeePlanningUnit.employee_id == emp_id,
            EmployeePlanningUnit.planning_unit_id == pu_id,
            EmployeePlanningUnit.valid_to.is_(None),
        ).order_by(EmployeePlanningUnit.valid_from.desc().nullslast(),
                    EmployeePlanningUnit.id.desc()).all()
        # Keep the first (newest), remove the rest
        for d in dupes[1:]:
            db.session.delete(d)
            removed += 1

    # Clean duplicate active contracts per employee
    try:
        dup_contracts = db.session.query(
            EmployeeContract.employee_id,
            EmployeeContract.contract_id,
        ).filter(
            EmployeeContract.valid_to.is_(None)
        ).group_by(
            EmployeeContract.employee_id,
            EmployeeContract.contract_id,
        ).having(
            db.func.count(EmployeeContract.id) > 1
        ).all()

        for emp_id, contract_id in dup_contracts:
            dupes = EmployeeContract.query.filter(
                EmployeeContract.employee_id == emp_id,
                EmployeeContract.contract_id == contract_id,
                EmployeeContract.valid_to.is_(None),
            ).order_by(EmployeeContract.valid_from.desc().nullslast(),
                        EmployeeContract.id.desc()).all()
            for d in dupes[1:]:
                db.session.delete(d)
                removed += 1
    except Exception:
        pass  # EmployeeContract table might not exist

    if removed:
        db.session.commit()
    return removed


def _upsert_planning_unit_assignment(db, employee_db_id, planning_unit_id, pw_assignment_date=None):
    """Update or create the employee's primary planning unit assignment
    in the EmployeePlanningUnit junction table (the source of truth).
    Only updates if the PeopleWare assignment is newer than what Serevo has.
    _sync_planning_units() then copies it to Employee.planning_unit_id."""
    from app.models import EmployeePlanningUnit
    today = date.today()
    # Find current active assignment (no end date, started today or earlier)
    current = EmployeePlanningUnit.query.filter(
        EmployeePlanningUnit.employee_id == employee_db_id,
        EmployeePlanningUnit.valid_to.is_(None),
        db.or_(
            EmployeePlanningUnit.valid_from.is_(None),
            EmployeePlanningUnit.valid_from <= today,
        ),
    ).order_by(EmployeePlanningUnit.priority).first()

    if current:
        if current.planning_unit_id != planning_unit_id:
            # Only update if PW assignment is newer than what Serevo already has
            if pw_assignment_date:
                try:
                    pw_date = datetime.strptime(pw_assignment_date, "%Y-%m-%d").date() if isinstance(pw_assignment_date, str) else pw_assignment_date
                except Exception:
                    pw_date = None
                if pw_date and current.valid_from and pw_date < current.valid_from:
                    # PeopleWare data is older than Serevo — skip
                    return
                if pw_date and not current.valid_from:
                    # Serevo has no date — keep existing unless PW is clearly newer
                    # (treat unknown date as "could be recent, don't overwrite")
                    return
            else:
                # No PW assignment date — can't verify freshness, skip
                return
            # End-date the old assignment and create a new one
            current.valid_to = today - timedelta(days=1)
            new_assign = EmployeePlanningUnit(
                employee_id=employee_db_id,
                planning_unit_id=planning_unit_id,
                priority=1,
                valid_from=today,
            )
            db.session.add(new_assign)
        # else: already correct, do nothing
    else:
        # No current assignment — create one
        new_assign = EmployeePlanningUnit(
            employee_id=employee_db_id,
            planning_unit_id=planning_unit_id,
            priority=1,
            valid_from=today,
        )
        db.session.add(new_assign)


def _pw_sync_employees(sync_job, connection):
    """Pull employees from PeopleWare and upsert into Serevo."""
    from app.models import db, Employee, PlanningUnit, Contract

    headers = _build_headers(connection)
    session = _make_session()
    # PeopleWare always uses these two fixed base URLs regardless of what
    # the user entered in the connection (they may have added /people for testing)
    base_legacy = "https://legacy-api.peopleware.com/v1"
    base_new = "https://api.peopleware.com"

    value_mapping = json.loads(sync_job.value_mapping) if sync_job.value_mapping else {}
    org_id = sync_job.organization_id or connection.organization_id

    _update_progress(sync_job, "Fetching planning units...", 0, 0)

    # 1. Fetch planning unit names for mapping
    pu_names = {}
    try:
        r = session.get(f"{base_legacy}/planning_units", headers=headers, timeout=TIMEOUT)
        if r.ok:
            for u in r.json().get("planning_units", []):
                pu_names[int(u.get("planning_unit_id", 0))] = u.get("name", "").strip()
    except Exception as e:
        log.warning(f"PW planning units fetch: {e}")

    _update_progress(sync_job, "Fetching employment periods...", 0, 0)

    # 2. Fetch employment periods
    emp_periods = {}
    try:
        r = session.get(f"{base_legacy}/employee_employment_periods", headers=headers, timeout=TIMEOUT)
        if r.ok:
            for p in r.json().get("employee_employment_periods", []):
                emp_periods[str(p.get("employee_id"))] = {
                    "start": p.get("start_date", ""),
                    "end": "" if p.get("end_date") == "4000-01-01" else p.get("end_date", ""),
                }
    except Exception as e:
        log.warning(f"PW employment periods fetch: {e}")

    _update_progress(sync_job, "Fetching contract types...", 0, 0)

    # 3. Fetch contract types
    contract_lookup = {}
    try:
        r = session.get(f"{base_legacy}/contracts", headers=headers, timeout=TIMEOUT)
        if r.ok:
            for c in r.json().get("contracts", []):
                if "contract_id" in c:
                    contract_lookup[str(c["contract_id"])] = c.get("name", "")
    except Exception as e:
        log.warning(f"PW contracts fetch: {e}")

    _update_progress(sync_job, "Fetching employee list...", 0, 0)

    # 4. Fetch employee list
    r = session.get(f"{base_legacy}/employees", headers=headers, timeout=TIMEOUT)
    r.raise_for_status()
    employees = r.json().get("employees", [])
    log.info(f"PW employees: {len(employees)} found")

    _update_progress(sync_job, "Fetching job titles...", 0, len(employees), f"{len(employees)} employees found")

    # 5. Fetch titles from new API
    title_lookup = {}
    try:
        page = 1
        while True:
            r = session.get(f"{base_new}/people", headers=headers,
                            params={"include": "employeeId", "page[size]": 100, "page[number]": page},
                            timeout=TIMEOUT)
            if not r.ok:
                break
            data = r.json()
            for p in data.get("data", []):
                eid = p.get("employeeId")
                if eid:
                    title_lookup[str(eid)] = p.get("title", "") or ""
            if not data.get("next"):
                break
            page += 1
    except Exception as e:
        log.warning(f"PW titles fetch: {e}")

    # 6. Build PU lookup in Serevo (name → id)
    serevo_pus = {}
    for pu in PlanningUnit.query.filter_by(organization_id=org_id).all():
        serevo_pus[pu.name] = pu.id
        serevo_pus[pu.name.lower()] = pu.id

    # 7. Process each employee
    created = 0
    updated = 0
    skipped = 0
    total_emps = len(employees)

    for idx, emp in enumerate(employees):
        emp_id = str(emp.get("employee_id", ""))
        if not emp_id:
            skipped += 1
            continue

        # Update progress every 10 employees
        if idx % 10 == 0:
            _update_progress(sync_job, "Processing employees...", idx, total_emps,
                             f"{emp.get('first_name', '')} {emp.get('last_name', '')} ({created} new, {updated} updated)")

        # Fetch per-employee details
        planning_unit_name = ""
        pw_assign_date = None
        try:
            ar = session.get(f"{base_legacy}/employees/{emp_id}/planning_units",
                             headers=headers, timeout=TIMEOUT)
            if ar.ok:
                assign_data = ar.json().get("data", [])
                if assign_data:
                    # Filter to only active assignments (no end_date, or end_date
                    # is the PW sentinel 4000-01-01 meaning "no end")
                    active_assigns = [a for a in assign_data
                                      if not a.get("end_date")
                                      or a.get("end_date") == "4000-01-01"]
                    # Fall back to all if none are active (shouldn't happen)
                    pool = active_assigns if active_assigns else assign_data
                    if "assignment_date" in pool[0]:
                        pool.sort(key=lambda x: x.get("assignment_date", ""), reverse=True)
                    latest = pool[0]
                    pu_id = int(latest.get("planning_unit_id", 0))
                    planning_unit_name = pu_names.get(pu_id, "")
                    pw_assign_date = (latest.get("assignment_date") or
                                      latest.get("start_date") or
                                      latest.get("valid_from") or "")
        except Exception:
            pass

        # Apply value mapping for planning unit
        mapped_pu_name = _apply_value_mapping(planning_unit_name, "planning_unit", value_mapping)
        serevo_pu_id = serevo_pus.get(mapped_pu_name) or serevo_pus.get(mapped_pu_name.lower())

        # Contract
        ct_type = ""
        ct_start = ""
        ct_end = ""
        try:
            cr = session.get(f"{base_legacy}/employees/{emp_id}/contracts",
                             headers=headers, timeout=TIMEOUT)
            if cr.ok:
                chosen = _pick_contract(cr.json().get("data", []))
                if chosen:
                    ct_type = contract_lookup.get(str(chosen.get("contract_id", "")), "")
                    ct_start = chosen.get("start_date", "")
                    ct_end = "" if chosen.get("end_date") == "4000-01-01" else chosen.get("end_date", "")
        except Exception:
            pass

        # Skills
        all_skills_list = []
        try:
            sr = session.get(f"{base_legacy}/employees/{emp_id}/skill_levels",
                             headers=headers, timeout=TIMEOUT)
            if sr.ok:
                skill_data = sr.json().get("data", [])
                today = date.today()
                for s in skill_data:
                    end_str = s.get("end_date")
                    if not end_str or datetime.strptime(end_str, "%Y-%m-%d").date() >= today:
                        sid = s.get("skill_id")
                        # Use value mapping for skills if provided
                        skill_name = _apply_value_mapping(str(sid), "skills", value_mapping)
                        all_skills_list.append(skill_name)
        except Exception:
            pass

        # Address / email (per-employee call, rate-limited)
        emp_email = ""
        try:
            addr_resp = session.get(
                f"{base_legacy}/employee_current_addresses/{emp_id}",
                headers=headers, timeout=TIMEOUT)
            if addr_resp.ok:
                addr_data = addr_resp.json()
                # Unwrap common envelope keys
                if isinstance(addr_data, dict):
                    for key in ("employee_current_address", "employee_current_addresses", "data"):
                        if key in addr_data and addr_data[key]:
                            addr_data = addr_data[key]
                            break
                if isinstance(addr_data, list):
                    addr_data = addr_data[0] if addr_data else {}
                if isinstance(addr_data, dict):
                    emp_email = (addr_data.get("email") or "").strip()
        except Exception:
            pass

        # Status from color
        status = _resolve_status_from_color(emp.get("color"))
        status = _apply_value_mapping(status, "status", value_mapping)

        # Employment periods
        period = emp_periods.get(emp_id, {})
        start_date_str = period.get("start", "")
        end_date_str = period.get("end", "")

        # Parse dates
        def _parse_date(s):
            if not s:
                return None
            try:
                return datetime.strptime(s, "%Y-%m-%d").date()
            except Exception:
                return None

        # Upsert into Serevo
        existing = Employee.query.filter_by(employee_id=emp_id, organization_id=org_id).first()

        if existing and existing.manually_edited:
            skipped += 1
            continue

        # External IDs from the bulk employee response
        personnel_num = str(emp.get("personnel_number", "") or "").strip()
        id_card = str(emp.get("current_identification", "") or "").strip()

        if existing:
            if sync_job.conflict_mode == "skip":
                skipped += 1
                continue
            # Update
            existing.first_name = emp.get("first_name", existing.first_name)
            existing.last_name = emp.get("last_name", existing.last_name)
            existing.status = status
            existing.start_date = _parse_date(start_date_str) or existing.start_date
            existing.end_date = _parse_date(end_date_str) or existing.end_date
            existing.contract_type = ct_type or existing.contract_type
            existing.all_skills = ", ".join(all_skills_list) if all_skills_list else existing.all_skills
            if emp_email:
                existing.email = emp_email
            if id_card:
                existing.external_id_1 = id_card
            if personnel_num:
                existing.external_id_2 = personnel_num
            # Update LOB via junction table (source of truth), not Employee.planning_unit_id directly
            if serevo_pu_id:
                _upsert_planning_unit_assignment(db, existing.id, serevo_pu_id, pw_assign_date)
            updated += 1
        else:
            new_emp = Employee(
                employee_id=emp_id,
                organization_id=org_id,
                first_name=emp.get("first_name", ""),
                last_name=emp.get("last_name", ""),
                status=status,
                start_date=_parse_date(start_date_str),
                end_date=_parse_date(end_date_str),
                contract_type=ct_type or "Full-Time",
                all_skills=", ".join(all_skills_list),
                email=emp_email or None,
                external_id_1=id_card or None,
                external_id_2=personnel_num or None,
            )
            db.session.add(new_emp)
            db.session.flush()  # get the ID for the junction table insert
            if serevo_pu_id:
                _upsert_planning_unit_assignment(db, new_emp.id, serevo_pu_id, pw_assign_date)
            created += 1

        # Throttle to avoid hitting PW rate limits (extra pause for the address call)
        time.sleep(0.1)

    db.session.commit()

    # Clean up any duplicate junction records created by earlier buggy syncs
    _update_progress(sync_job, "Cleaning up duplicates...", total_emps, total_emps)
    try:
        dupes_removed = _cleanup_duplicate_assignments(db)
        if dupes_removed:
            log.info(f"PW sync: removed {dupes_removed} duplicate junction records")
    except Exception as e:
        log.warning(f"PW sync: duplicate cleanup failed: {e}")
        db.session.rollback()

    # Re-sync Employee.planning_unit_id from the junction table (EmployeePlanningUnit)
    _update_progress(sync_job, "Syncing planning unit assignments...", total_emps, total_emps)
    try:
        from app.routes.people import _sync_planning_units
        pu_fixed = _sync_planning_units()
        if pu_fixed:
            log.info(f"PW sync: re-synced {pu_fixed} employee planning unit assignments")
        db.session.commit()
    except Exception as e:
        log.warning(f"PW sync: planning unit re-sync failed: {e}")
        db.session.rollback()

    _update_progress(sync_job, "Complete", total_emps, total_emps,
                     f"{created} created, {updated} updated, {skipped} skipped")
    log.info(f"PW employee sync: {created} created, {updated} updated, {skipped} skipped")

    return {
        "status": "success",
        "pulled": len(employees),
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "details": {"planning_units_found": len(pu_names), "titles_found": len(title_lookup)},
    }


def _pw_sync_forecasts(sync_job, connection):
    """Pull forecast data from PeopleWare and write to ForecastInterval."""
    from app.models import db, ForecastInterval, PlanningUnit
    import pandas as pd

    headers = _build_headers(connection)
    session = _make_session()
    base_new = "https://api.peopleware.com"
    value_mapping = json.loads(sync_job.value_mapping) if sync_job.value_mapping else {}
    filter_json = json.loads(sync_job.filter_json) if sync_job.filter_json else {}
    org_id = sync_job.organization_id or connection.organization_id

    # Get workload IDs from field mapping or use all known
    field_mapping = json.loads(sync_job.field_mapping) if sync_job.field_mapping else {}
    workload_ids = filter_json.get("workload_ids", {})  # {workload_id: "LOB Name"}

    if not workload_ids:
        return {"status": "error", "error": "No workload_ids configured in filter settings. Add workload ID → LOB name pairs in the filter config."}

    # Build PU lookup
    serevo_pus = {}
    for pu in PlanningUnit.query.filter_by(organization_id=org_id).all():
        serevo_pus[pu.name] = pu.id
        serevo_pus[pu.name.lower()] = pu.id

    # Date range: default to today + 365 days
    start_date = filter_json.get("start_date", datetime.utcnow().strftime("%Y-%m-%d"))
    end_date = filter_json.get("end_date", (datetime.utcnow() + timedelta(days=365)).strftime("%Y-%m-%d"))

    total_created = 0
    total_updated = 0
    total_pulled = 0

    for wid, lob_name in workload_ids.items():
        mapped_lob = _apply_value_mapping(lob_name, "lob", value_mapping)
        pu_id = serevo_pus.get(mapped_lob) or serevo_pus.get(mapped_lob.lower())
        if not pu_id:
            log.warning(f"No PU found for LOB '{mapped_lob}', skipping workload {wid}")
            continue

        log.info(f"Pulling forecast for {lob_name} ({wid})...")
        dates = []
        d = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
        while d <= end:
            dates.append(d)
            d += timedelta(days=1)

        for day in dates:
            open_dt = pd.Timestamp(f"{day} 08:00").tz_localize("America/Toronto")
            close_dt = pd.Timestamp(f"{day} 22:00").tz_localize("America/Toronto")
            start_utc = open_dt.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
            end_utc = close_dt.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")

            url = f"{base_new}/workloads/{wid}/forecasts?startTime={start_utc}&endTime={end_utc}"
            try:
                resp = session.get(url, headers=headers, timeout=TIMEOUT)
                if not resp.ok:
                    continue
                result = resp.json()
                raw_data = result.get("data", result)
                interval = pd.to_timedelta(
                    raw_data.get("intervalDuration", "PT30M") if isinstance(raw_data, dict) else "PT30M"
                )
                forecasts = raw_data.get("forecasts", {}) if isinstance(raw_data, dict) else {}
                fc_block = forecasts.get("operational") or forecasts.get("auto") or {}

                offered = fc_block.get("offered", {})
                offered_vals = offered.get("values", []) if isinstance(offered, dict) else []
                aht_field = fc_block.get("averageHandlingTime", {})
                aht_vals = aht_field.get("values", []) if isinstance(aht_field, dict) else []

                for idx, val in enumerate(offered_vals):
                    ts = open_dt + idx * interval
                    if ts >= close_dt:
                        break
                    ts_naive = ts.tz_localize(None).to_pydatetime()
                    offered_val = float(val or 0)
                    aht_val = float(aht_vals[idx]) if idx < len(aht_vals) and aht_vals[idx] else 0

                    existing = ForecastInterval.query.filter_by(
                        planning_unit_id=pu_id, timestamp=ts_naive).first()
                    if existing:
                        existing.offered = offered_val
                        existing.aht = aht_val
                        existing.source = "api"
                        total_updated += 1
                    else:
                        db.session.add(ForecastInterval(
                            planning_unit_id=pu_id, timestamp=ts_naive,
                            offered=offered_val, aht=aht_val, source="api"
                        ))
                        total_created += 1
                    total_pulled += 1

                time.sleep(0.05)
            except Exception as e:
                log.warning(f"Forecast fetch {lob_name} {day}: {e}")

        db.session.commit()

    return {
        "status": "success",
        "pulled": total_pulled,
        "created": total_created,
        "updated": total_updated,
        "skipped": 0,
    }


def _pw_sync_aht(sync_job, connection):
    """AHT is pulled together with forecasts in _pw_sync_forecasts.
    A standalone AHT sync uses the same endpoint but only writes the AHT field."""
    # Reuse forecast sync — it already pulls both offered and AHT
    return _pw_sync_forecasts(sync_job, connection)


def _pw_sync_requirements(sync_job, connection):
    """Pull staffing requirements from PeopleWare legacy API."""
    from app.models import db, RequirementInterval, PlanningUnit
    import pandas as pd

    headers = _build_headers(connection)
    session = _make_session()
    base_legacy = "https://legacy-api.peopleware.com/v1"
    value_mapping = json.loads(sync_job.value_mapping) if sync_job.value_mapping else {}
    filter_json = json.loads(sync_job.filter_json) if sync_job.filter_json else {}
    org_id = sync_job.organization_id or connection.organization_id

    # Activity ID → LOB name mapping from value_mapping
    activity_map = value_mapping.get("activity_id", {})
    if not activity_map:
        return {"status": "error", "error": "No activity_id value mapping configured. Map activity IDs to LOB names."}

    # Build PU lookup
    serevo_pus = {}
    for pu in PlanningUnit.query.filter_by(organization_id=org_id).all():
        serevo_pus[pu.name] = pu.id
        serevo_pus[pu.name.lower()] = pu.id

    # Fetch PW planning units
    pw_units = []
    try:
        r = session.get(f"{base_legacy}/planning_units", headers=headers, timeout=TIMEOUT)
        if r.ok:
            pw_units = r.json().get("planning_units", [])
    except Exception as e:
        log.warning(f"PW planning units fetch: {e}")

    # Date range
    start_date = filter_json.get("start_date", datetime.utcnow().strftime("%Y-%m-%d"))
    end_date = filter_json.get("end_date", (datetime.utcnow() + timedelta(days=365)).strftime("%Y-%m-%d"))

    dates = []
    d = datetime.strptime(start_date, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_date, "%Y-%m-%d").date()
    while d <= end_d:
        dates.append(d)
        d += timedelta(days=1)

    total_created = 0
    total_updated = 0
    total_pulled = 0

    for pu in pw_units:
        pu_id = str(pu.get("planning_unit_id") or pu.get("id", ""))
        pu_name = pu.get("name", "")
        if not pu_id:
            continue

        log.info(f"Pulling requirements for {pu_name}...")

        for day in dates:
            url = f"{base_legacy}/planning_units/{pu_id}/requirements/{day.strftime('%Y-%m-%d')}"
            try:
                resp = session.get(url, headers=headers, timeout=TIMEOUT)
                if not resp.ok:
                    continue
                result = resp.json()
                items = result if isinstance(result, list) else (
                    result.get("requirements") or result.get("data") or
                    result.get("planning_unit_requirements") or [])

                for item in items:
                    act_id = str(item.get("activity_id", ""))
                    lob_name = activity_map.get(act_id, "")
                    if not lob_name:
                        continue

                    mapped_lob = _apply_value_mapping(lob_name, "lob", value_mapping)
                    serevo_pu_id = serevo_pus.get(mapped_lob) or serevo_pus.get(mapped_lob.lower())
                    if not serevo_pu_id:
                        continue

                    raster_s = item.get("raster", 1800)
                    try:
                        i_mins = int(raster_s) // 60
                    except Exception:
                        i_mins = 30
                    if i_mins < 1:
                        i_mins = 30

                    values = item.get("values", [])
                    day_start = pd.Timestamp(f"{day} 00:00:00").tz_localize("America/Toronto")

                    for idx, val in enumerate(values):
                        slot = day_start + pd.Timedelta(minutes=idx * i_mins)
                        ts_naive = slot.tz_localize(None).to_pydatetime()
                        fval = float(val or 0)

                        existing = RequirementInterval.query.filter_by(
                            planning_unit_id=serevo_pu_id, timestamp=ts_naive).first()
                        if existing:
                            if fval != 0 or existing.agents_required == 0:
                                existing.agents_required = fval
                                existing.source = "api"
                            total_updated += 1
                        else:
                            db.session.add(RequirementInterval(
                                planning_unit_id=serevo_pu_id, timestamp=ts_naive,
                                agents_required=fval, source="api"
                            ))
                            total_created += 1
                        total_pulled += 1

                time.sleep(0.05)
            except Exception as e:
                log.warning(f"Requirements {pu_name} {day}: {e}")

        db.session.commit()

    return {
        "status": "success",
        "pulled": total_pulled,
        "created": total_created,
        "updated": total_updated,
        "skipped": 0,
    }


# ═══════════════════════════════════════════════════════════════
# GENERIC REST SYNC
# ═══════════════════════════════════════════════════════════════

def _sync_generic(sync_job, connection):
    """Generic REST API sync — fetches an endpoint and maps fields."""
    headers = _build_headers(connection)
    session = _make_session()

    endpoint = sync_job.endpoint_path or ""
    base = (connection.base_url or "").rstrip("/")
    url = f"{base}/{endpoint.lstrip('/')}" if endpoint else base

    if not url:
        return {"status": "error", "error": "No URL configured (connection base_url + endpoint_path)"}

    try:
        if sync_job.request_method.upper() == "POST":
            resp = session.post(url, headers=headers, timeout=TIMEOUT)
        else:
            resp = session.get(url, headers=headers, timeout=TIMEOUT)

        resp.raise_for_status()
        data = resp.json()

        # Determine the array of records
        records = data
        if isinstance(data, dict):
            # Try common wrapper keys
            for key in ("data", "results", "items", "records", "employees", "rows"):
                if key in data and isinstance(data[key], list):
                    records = data[key]
                    break

        if not isinstance(records, list):
            return {"status": "success", "pulled": 0, "created": 0, "updated": 0, "skipped": 0,
                    "details": {"message": "Response was not an array of records"}}

        return {
            "status": "success",
            "pulled": len(records),
            "created": 0,
            "updated": 0,
            "skipped": len(records),
            "details": {"message": f"Generic sync pulled {len(records)} records. Field mapping engine for non-PeopleWare platforms coming soon."},
        }

    except Exception as e:
        return {"status": "error", "error": str(e)}
