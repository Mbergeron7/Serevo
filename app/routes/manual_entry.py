"""
routes/manual_entry.py — Manual data entry endpoints (Phase 1.4)
================================================================
JSON API endpoints for creating/editing employees, forecast intervals,
and requirement intervals via modal forms.
"""

import logging
from datetime import datetime

from flask import Blueprint, request, jsonify
from app.auth import supervisor_required
from app.models import db, Employee, PlanningUnit, ForecastInterval, RequirementInterval, EmployeeAvailability, User, org_scope_emp, org_scope_pu, org_get
from app.constants import DEFAULT_TIMEZONE

log = logging.getLogger("serevo.manual_entry")

manual_entry_bp = Blueprint("manual_entry", __name__, url_prefix="/api")


def _demo_guard():
    """Return a mock-success JSON response if the current user is a demo user, else None."""
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify(success=True, demo=True, message="Changes are not saved in demo mode.")
    return None


# ── helpers ─────────────────────────────────────────────────────
def _get_or_create_unit(name):
    """Find or create a PlanningUnit by name. Returns the unit."""
    name = (name or "").strip()
    if not name:
        return None
    unit = org_scope_pu().filter_by(name=name).first()
    if not unit:
        unit = PlanningUnit(name=name)
        db.session.add(unit)
        db.session.flush()
    return unit


def _parse_date(val):
    """Parse a date string (YYYY-MM-DD). Returns date or None."""
    if not val:
        return None
    try:
        return datetime.strptime(str(val).strip()[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _parse_datetime(date_str, time_str):
    """Combine date + time strings into a datetime."""
    if not date_str:
        return None
    try:
        d = str(date_str).strip()[:10]
        t = str(time_str or "00:00").strip()[:5]
        return datetime.strptime(f"{d} {t}", "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return None


# ═══════════════════════════════════════════════════════════════
# EMPLOYEES — CRUD
# ═══════════════════════════════════════════════════════════════

@manual_entry_bp.route("/employees", methods=["GET"])
@supervisor_required
def list_employees():
    """Return all employees as JSON (for modal population)."""
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        from app.demo_data import DEMO_EMPLOYEES
        return jsonify({"employees": [{
            "id": i + 1, "employee_id": e["Employee ID"],
            "first_name": e["First Name"], "last_name": e["Last Name"],
            "status": e["Status"], "lob": e["Latest Skill Name"],
            "all_skills": e.get("All Skills", ""), "skill_start": e.get("Latest Skill Start", ""),
            "skill_end": e.get("Latest Skill End", ""), "end_date": e.get("End Date", ""),
            "languages": e.get("Languages", "English"),
            "contract_type": e.get("Contract Type", "Full-Time"),
            "weekly_hours": e.get("Weekly Hours", 40.0),
            "days_per_week": e.get("Days Per Week", 5),
            "hours_per_day": e.get("Hours Per Day", 8.0),
            "timezone": e.get("Timezone", DEFAULT_TIMEZONE),
            "schedule_excluded": bool(e.get("Schedule Excluded")),
        } for i, e in enumerate(DEMO_EMPLOYEES)]})
    emps = org_scope_emp().order_by(Employee.last_name, Employee.first_name).all()
    result = []
    for e in emps:
        pu = e.planning_unit
        result.append({
            "id": e.id,
            "employee_id": e.employee_id,
            "first_name": e.first_name,
            "last_name": e.last_name,
            "status": e.status,
            "lob": pu.name if pu else "",
            "all_skills": e.all_skills or "",
            "skill_start": e.skill_start.isoformat() if e.skill_start else "",
            "skill_end": e.skill_end.isoformat() if e.skill_end else "",
            "end_date": e.end_date.isoformat() if e.end_date else "",
            "languages": e.languages or "English",
            "contract_type": e.contract_type or "Full-Time",
            "weekly_hours": e.weekly_hours or 40.0,
            "days_per_week": e.days_per_week or 5,
            "hours_per_day": e.hours_per_day or 8.0,
            "timezone": e.timezone or DEFAULT_TIMEZONE,
            "schedule_excluded": e.schedule_excluded or False,
        })
    return jsonify({"employees": result})


@manual_entry_bp.route("/employees/get", methods=["POST"])
@supervisor_required
def get_employee():
    """Return fresh employee data by DB id."""
    data = request.get_json(silent=True) or {}
    pk = data.get("id")
    if not pk:
        return jsonify({"success": False, "error": "Missing id"})
    try:
        emp = org_get(Employee, int(pk), allow_none=True)
        if not emp:
            return jsonify({"success": False, "error": "Not found"})
        pu = emp.planning_unit
        return jsonify({"success": True, "employee": {
            "_db_id": emp.id,
            "employee_id": emp.employee_id,
            "external_id_1": emp.external_id_1 or "",
            "external_id_2": emp.external_id_2 or "",
            "first_name": emp.first_name,
            "last_name": emp.last_name,
            "status": emp.status,
            "lob": pu.name if pu else "",
            "team_lead": emp.team_lead or "",
            "email": emp.email or "",
            "all_skills": emp.all_skills or "",
            "languages": emp.languages or "English",
            "contract_id": emp.contract_id or "",
            "contract_type": emp.contract_type or "Full-Time",
            "weekly_hours": emp.weekly_hours or 42.5,
            "days_per_week": emp.days_per_week or 5,
            "hours_per_day": emp.hours_per_day or 8.5,
            "timezone": emp.timezone or DEFAULT_TIMEZONE,
            "schedule_excluded": emp.schedule_excluded or False,
            "start_date": emp.start_date.isoformat() if emp.start_date else "",
            "skill_start": emp.skill_start.isoformat() if emp.skill_start else "",
            "skill_end": emp.skill_end.isoformat() if emp.skill_end else "",
            "end_date": emp.end_date.isoformat() if emp.end_date else "",
        }})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


@manual_entry_bp.route("/employees/reset-sync", methods=["POST"])
@supervisor_required
def reset_employee_sync():
    """Clear manually_edited flag for one or all employees."""
    data = request.get_json(silent=True) or {}
    bulk = data.get("bulk", False)
    try:
        if bulk:
            # Reset ALL employees back to sheet sync
            from app.models import org_scope_emp
            count = org_scope_emp().filter_by(manually_edited=True).update(
                {"manually_edited": False}, synchronize_session=False)
            db.session.commit()
            log.info("Bulk reset %d employees to sheet sync", count)
        else:
            pk = data.get("id")
            if not pk:
                return jsonify({"success": False, "error": "Missing id"})
            emp = org_get(Employee, int(pk), allow_none=True)
            if not emp:
                return jsonify({"success": False, "error": "Not found"})
            emp.manually_edited = False
            db.session.commit()
            count = 1
        # Clear cache
        try:
            from app.people.manager import _emp_cache, _emp_cache_ts
            _emp_cache.clear()
            _emp_cache_ts.clear()
        except Exception:
            pass
        return jsonify({"success": True, "count": count})
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


@manual_entry_bp.route("/employees/save", methods=["POST"])
@supervisor_required
def save_employee():
    """Create or update an employee."""
    dg = _demo_guard()
    if dg:
        return dg
    try:
        data = request.get_json(silent=True) or {}

        # Validate required fields
        emp_id_str = (data.get("employee_id") or "").strip()
        first = (data.get("first_name") or "").strip()
        last = (data.get("last_name") or "").strip()
        if not emp_id_str or not first or not last:
            return jsonify({"success": False, "error": "Employee ID, First Name, and Last Name are required."})

        # Find existing or create new
        pk = data.get("id")
        if pk:
            emp = org_get(Employee, int(pk), allow_none=True)
            if not emp:
                return jsonify({"success": False, "error": "Employee not found."})
        else:
            # Check if employee_id already exists — if so, update it
            existing = org_scope_emp().filter_by(employee_id=emp_id_str).first()
            if existing:
                emp = existing  # update existing record
            else:
                emp = Employee(employee_id=emp_id_str)
                db.session.add(emp)

        # Always update required fields
        emp.employee_id = emp_id_str
        emp.first_name = first
        emp.last_name = last
        emp.manually_edited = True

        # For optional fields: only update if the key is present in the
        # request.  This allows partial saves — the roster Edit modal and
        # the profile Edit Basic Info modal each send different subsets of
        # fields, and neither should wipe out the other's data.
        def _set_if_present(field, key, transform=None, default=None):
            if key in data:
                val = data[key]
                if transform:
                    val = transform(val)
                elif default is not None and not val:
                    val = default
                setattr(emp, field, val)

        _set_if_present("external_id_1", "external_id_1",
                        lambda v: (v or "").strip() or None)
        _set_if_present("external_id_2", "external_id_2",
                        lambda v: (v or "").strip() or None)
        _set_if_present("status", "status",
                        lambda v: (v or "Active").strip())
        if "lob" in data:
            lob = (data["lob"] or "").strip()
            unit = _get_or_create_unit(lob) if lob else None
            emp.planning_unit_id = unit.id if unit else emp.planning_unit_id
        _set_if_present("all_skills", "all_skills",
                        lambda v: (v or "").strip())
        _set_if_present("start_date", "start_date", _parse_date)
        _set_if_present("skill_start", "skill_start", _parse_date)
        _set_if_present("skill_end", "skill_end", _parse_date)
        _set_if_present("end_date", "end_date", _parse_date)
        _set_if_present("languages", "languages",
                        lambda v: (v or "English").strip())
        _set_if_present("contract_type", "contract_type",
                        lambda v: (v or "Full-Time").strip())
        if "contract_id" in data:
            cid = data["contract_id"]
            emp.contract_id = int(cid) if cid else None
        _set_if_present("weekly_hours", "weekly_hours",
                        lambda v: float(v or emp.weekly_hours or 42.5))
        _set_if_present("days_per_week", "days_per_week",
                        lambda v: int(v or emp.days_per_week or 5))
        _set_if_present("hours_per_day", "hours_per_day",
                        lambda v: float(v or emp.hours_per_day or 8.5))
        _set_if_present("timezone", "timezone",
                        lambda v: (v or DEFAULT_TIMEZONE).strip())
        _set_if_present("email", "email",
                        lambda v: (v or "").strip() or None)
        _set_if_present("team_lead", "team_lead",
                        lambda v: (v or "").strip())
        if "schedule_excluded" in data:
            emp.schedule_excluded = bool(data["schedule_excluded"])

        # Clean up future schedules when employee goes Inactive
        if emp.status == "Inactive":
            from app.models import Schedule as _Sched, ShiftSegment as _Seg
            from datetime import date as _today_date
            _future = [s.id for s in _Sched.query.filter(
                _Sched.employee_id == emp.id,
                _Sched.schedule_date >= _today_date.today(),
            ).all()]
            if _future:
                _Seg.query.filter(_Seg.schedule_id.in_(_future)).delete(synchronize_session=False)
                _Sched.query.filter(_Sched.id.in_(_future)).delete(synchronize_session=False)
                log.info("Cleaned %d future schedules for inactive employee %s", len(_future), emp.employee_id)

        db.session.commit()

        # Invalidate employee list cache so the roster shows updated data immediately
        try:
            from app.people.manager import _emp_cache, _emp_cache_ts
            _emp_cache.clear()
            _emp_cache_ts.clear()
        except Exception:
            pass

        return jsonify({"success": True, "id": emp.id})

    except Exception as e:
        db.session.rollback()
        log.exception("save_employee error")
        return jsonify({"success": False, "error": str(e)})


@manual_entry_bp.route("/employees/delete", methods=["POST"])
@supervisor_required
def delete_employee():
    """Permanently delete an employee record (for duplicate cleanup etc.)."""
    dg = _demo_guard()
    if dg:
        return dg
    try:
        data = request.get_json(silent=True) or {}
        pk = data.get("id")
        if not pk:
            return jsonify({"success": False, "error": "Missing employee id."})
        emp = org_get(Employee, int(pk), allow_none=True)
        if not emp:
            return jsonify({"success": False, "error": "Employee not found."})
        # Unlink any user accounts referencing this employee
        User.query.filter_by(employee_id=emp.id).update({User.employee_id: None})
        db.session.flush()
        # Audit trail
        from app.utils.audit import log_audit
        log_audit("employee_deleted",
                  detail=f"{emp.first_name} {emp.last_name} (ID {emp.id})",
                  entity_type="employee", entity_id=emp.id)
        db.session.delete(emp)
        db.session.commit()
        # Invalidate employee list cache
        try:
            from app.people.manager import _emp_cache, _emp_cache_ts
            _emp_cache.clear()
            _emp_cache_ts.clear()
        except Exception:
            pass
        return jsonify({"success": True})
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


# ═══════════════════════════════════════════════════════════════
# PLANNING UNITS — list for dropdowns
# ═══════════════════════════════════════════════════════════════

@manual_entry_bp.route("/planning-units", methods=["GET"])
@supervisor_required
def list_planning_units():
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify({"units": [
            {"id": 1, "name": "Sales Support"}, {"id": 2, "name": "Billing"},
            {"id": 3, "name": "Tech Support"}, {"id": 4, "name": "Retention"},
        ]})
    units = PlanningUnit.get_all_active()
    return jsonify({"units": [{"id": u.id, "name": u.name} for u in units]})


@manual_entry_bp.route("/skill-groups", methods=["GET"])
@supervisor_required
def list_skill_groups():
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        from app.demo_data import get_demo_skill_groups
        return jsonify({"groups": get_demo_skill_groups()})
    from app.models import SkillGroup, org_scope
    groups = org_scope(SkillGroup.query, SkillGroup).filter_by(is_active=True).order_by(SkillGroup.name).all()
    return jsonify({"groups": [{"id": g.id, "name": g.name} for g in groups]})


# ═══════════════════════════════════════════════════════════════
# FORECAST INTERVALS — manual entry
# ═══════════════════════════════════════════════════════════════

@manual_entry_bp.route("/forecast/save", methods=["POST"])
@supervisor_required
def save_forecast_interval():
    """Create a single forecast interval or a batch."""
    dg = _demo_guard()
    if dg:
        return dg
    try:
        data = request.get_json(silent=True) or {}

        unit_name = (data.get("planning_unit") or "").strip()
        if not unit_name:
            return jsonify({"success": False, "error": "Planning unit is required."})
        unit = _get_or_create_unit(unit_name)

        # Support single or batch
        intervals = data.get("intervals")
        if intervals is None:
            # Single entry
            ts = _parse_datetime(data.get("date"), data.get("time"))
            if not ts:
                return jsonify({"success": False, "error": "Valid date and time are required."})
            offered = float(data.get("offered", 0) or 0)
            aht = float(data.get("aht", 0) or 0)
            fi = ForecastInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                offered=offered,
                aht=aht,
                source="manual",
            )
            db.session.add(fi)
            db.session.commit()
            return jsonify({"success": True, "count": 1})

        # Batch
        count = 0
        for row in intervals:
            ts = _parse_datetime(row.get("date"), row.get("time"))
            if not ts:
                continue
            fi = ForecastInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                offered=float(row.get("offered", 0) or 0),
                aht=float(row.get("aht", 0) or 0),
                source="manual",
            )
            db.session.add(fi)
            count += 1
        db.session.commit()
        return jsonify({"success": True, "count": count})

    except Exception as e:
        db.session.rollback()
        log.exception("save_forecast error")
        return jsonify({"success": False, "error": str(e)})


# ═══════════════════════════════════════════════════════════════
# REQUIREMENT INTERVALS — manual entry
# ═══════════════════════════════════════════════════════════════

@manual_entry_bp.route("/requirements/save", methods=["POST"])
@supervisor_required
def save_requirement_interval():
    """Create a single requirement interval or a batch."""
    dg = _demo_guard()
    if dg:
        return dg
    try:
        data = request.get_json(silent=True) or {}

        unit_name = (data.get("planning_unit") or "").strip()
        if not unit_name:
            return jsonify({"success": False, "error": "Planning unit is required."})
        unit = _get_or_create_unit(unit_name)

        intervals = data.get("intervals")
        if intervals is None:
            ts = _parse_datetime(data.get("date"), data.get("time"))
            if not ts:
                return jsonify({"success": False, "error": "Valid date and time are required."})
            agents = float(data.get("agents_required", 0) or 0)
            ri = RequirementInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                agents_required=agents,
                source="manual",
            )
            db.session.add(ri)
            db.session.commit()
            return jsonify({"success": True, "count": 1})

        count = 0
        for row in intervals:
            ts = _parse_datetime(row.get("date"), row.get("time"))
            if not ts:
                continue
            ri = RequirementInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                agents_required=float(row.get("agents_required", 0) or 0),
                source="manual",
            )
            db.session.add(ri)
            count += 1
        db.session.commit()
        return jsonify({"success": True, "count": count})

    except Exception as e:
        db.session.rollback()
        log.exception("save_requirement error")
        return jsonify({"success": False, "error": str(e)})


# ═══════════════════════════════════════════════════════════════
# EMPLOYEE AVAILABILITY
# ═══════════════════════════════════════════════════════════════

@manual_entry_bp.route("/availability/<int:emp_id>", methods=["GET"])
@supervisor_required
def get_availability(emp_id):
    """Return availability entries for an employee."""
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        DAY_NAMES = ["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"]
        avail = []
        idx = emp_id - 1  # 0-based index for varying start times
        for d in range(7):
            if d >= 5:
                avail.append({"id": emp_id*7+d, "employee_id": emp_id, "day_of_week": d,
                    "day_name": DAY_NAMES[d], "is_available": False,
                    "earliest_start": None, "latest_start": None, "latest_end": None, "notes": "Weekend"})
            else:
                es_h = 7 + (idx % 3)
                avail.append({"id": emp_id*7+d, "employee_id": emp_id, "day_of_week": d,
                    "day_name": DAY_NAMES[d], "is_available": True,
                    "earliest_start": f"{es_h:02d}:00", "latest_start": f"{es_h+1:02d}:00",
                    "latest_end": f"{es_h+9:02d}:00", "notes": ""})
        return jsonify({"availability": avail})
    entries = EmployeeAvailability.query.filter_by(employee_id=emp_id)\
        .order_by(EmployeeAvailability.day_of_week).all()
    return jsonify({"availability": [e.to_dict() for e in entries]})


@manual_entry_bp.route("/availability/save", methods=["POST"])
@supervisor_required
def save_availability():
    """Save all 7 days of availability for an employee (bulk upsert)."""
    dg = _demo_guard()
    if dg:
        return dg
    try:
        data = request.get_json(silent=True) or {}
        emp_id = data.get("employee_id")
        if not emp_id:
            return jsonify({"success": False, "error": "Employee ID is required."})

        emp = org_get(Employee, int(emp_id), allow_none=True)
        if not emp:
            return jsonify({"success": False, "error": "Employee not found."})

        days = data.get("days", [])
        for day_data in days:
            dow = int(day_data.get("day_of_week", -1))
            if dow < 0 or dow > 6:
                continue

            entry = EmployeeAvailability.query.filter_by(
                employee_id=emp.id, day_of_week=dow
            ).first()
            if not entry:
                entry = EmployeeAvailability(employee_id=emp.id, day_of_week=dow)
                db.session.add(entry)

            entry.is_available = bool(day_data.get("is_available", True))
            es = (day_data.get("earliest_start") or "").strip()
            ls = (day_data.get("latest_start") or "").strip()
            le = (day_data.get("latest_end") or "").strip()
            from datetime import time as dt_time
            entry.earliest_start = dt_time.fromisoformat(es) if es else None
            entry.latest_start = dt_time.fromisoformat(ls) if ls else None
            entry.latest_end = dt_time.fromisoformat(le) if le else None
            entry.notes = (day_data.get("notes") or "").strip()

        db.session.commit()
        return jsonify({"success": True})

    except Exception as e:
        db.session.rollback()
        log.exception("save_availability error")
        return jsonify({"success": False, "error": str(e)})


@manual_entry_bp.route("/availability/employees-with", methods=["GET"])
@supervisor_required
def employees_with_availability():
    """Return list of employee IDs that have availability entries."""
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        from app.demo_data import DEMO_EMPLOYEES
        return jsonify({"employee_ids": list(range(1, len(DEMO_EMPLOYEES) + 1))})
    rows = db.session.query(EmployeeAvailability.employee_id)\
        .distinct().all()
    return jsonify({"employee_ids": [r[0] for r in rows]})
