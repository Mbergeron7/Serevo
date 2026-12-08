"""
scheduling/engine.py — Schedule generation & coverage analysis
==============================================================
Generates shift assignments for employees based on interval-level
requirements from the Capacity module, cross-referenced with employee
availability from the People module (accommodations + PTO).

Also produces coverage gap analysis: required vs. scheduled headcount
per interval, per day, per week, per month, and per year.
"""

import logging
import datetime
import math
from collections import defaultdict

log = logging.getLogger("serevo.scheduling")

# Lazy import helpers for org-scoped queries
def _org_emp():
    from app.models import org_scope_emp
    return org_scope_emp()

def _org_pu():
    from app.models import org_scope_pu
    return org_scope_pu()

# ── Shift defaults ──────────────────────────────────────────
DEFAULT_SHIFT_LENGTH_HRS = 8.5
DEFAULT_INTERVAL_MINS = 30
DAYS_OF_WEEK = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# ── Segment / activity defaults ────────────────────────────────
# Hardcoded fallbacks — used only when no DB segment codes have placement rules
SEGMENT_RULES_FULL = [
    {"type": "break",  "offset_mins": 120, "duration_mins": 15,
     "is_flexible": True, "window_start_mins": 90, "window_end_mins": 150},
    {"type": "lunch",  "offset_mins": 240, "duration_mins": 30,
     "is_flexible": True, "window_start_mins": 210, "window_end_mins": 300},
    {"type": "break",  "offset_mins": 360, "duration_mins": 15,
     "is_flexible": True, "window_start_mins": 330, "window_end_mins": 390},
]
SEGMENT_RULES_HALF = [
    {"type": "break",  "offset_mins": 120, "duration_mins": 15,
     "is_flexible": True, "window_start_mins": 90, "window_end_mins": 150},
]

ACTIVITY_TYPES = ["on-call", "break", "lunch", "meeting", "training", "other"]


def _get_special_day_for_date(lob, date_obj):
    """Check if date_obj is a special day for this LOB.

    Returns dict with name, day_type, volume_factor if it is, else None.
    """
    try:
        from app.models import SpecialDay, PlanningUnit
        specials = SpecialDay.query.filter(SpecialDay.date == date_obj).all()
        if not specials:
            return None
        pu = _org_pu().filter_by(name=lob).first()
        for sd in specials:
            if sd.applies_to_all:
                return {"name": sd.name, "day_type": sd.day_type,
                        "volume_factor": sd.volume_factor if sd.volume_factor is not None else 0.0}
            elif pu and pu in sd.planning_units:
                return {"name": sd.name, "day_type": sd.day_type,
                        "volume_factor": sd.volume_factor if sd.volume_factor is not None else 0.0}
    except Exception as e:
        log.debug(f"_get_special_day_for_date error: {e}")
    return None


def _get_segment_rules(shift_type="full"):
    """
    Load segment placement rules from the SegmentCode DB table.
    Falls back to hardcoded rules if no DB codes have placement data.
    Returns list of rule dicts sorted by offset_mins.
    """
    try:
        from app.models import SegmentCode
        codes = SegmentCode.query.filter(
            SegmentCode.is_active == True,
            SegmentCode.offset_mins.isnot(None),
            SegmentCode.duration_mins.isnot(None),
        ).order_by(SegmentCode.sort_order, SegmentCode.offset_mins).all()

        if not codes:
            return list(SEGMENT_RULES_FULL if shift_type == "full" else SEGMENT_RULES_HALF)

        rules = []
        for c in codes:
            rules.append({
                "type": c.code,
                "offset_mins": c.offset_mins,
                "duration_mins": c.duration_mins,
                "is_flexible": bool(c.is_flexible),
                "window_start_mins": c.window_start_mins or c.offset_mins,
                "window_end_mins": c.window_end_mins or c.offset_mins,
            })

        # For half shifts, only include segments that fit in ~half a shift
        if shift_type == "half":
            half_cutoff = int(DEFAULT_SHIFT_LENGTH_HRS * 60 / 2)
            rules = [r for r in rules if r["offset_mins"] < half_cutoff]

        rules.sort(key=lambda r: r["offset_mins"])
        return rules
    except Exception as e:
        log.warning(f"Segment rules load error: {e}")
        return list(SEGMENT_RULES_FULL if shift_type == "full" else SEGMENT_RULES_HALF)


# ═════════════════════════════════════════════════════════════
# DATA LOADING
# ═════════════════════════════════════════════════════════════

def _get_requirements_for_date(lob, date_obj, sheet=None):
    """
    Pull interval-level requirements for a LOB on a specific date.
    Returns list of {time: "HH:MM", agents_required: float}.

    Tries three sources in order:
      1. Stored requirements (DB or Sheet, via get_source())
      2. Stored forecast data → Erlang C to compute requirements on the fly
      3. Empty list (caller falls back to default shifts)
    """
    # --- 1. Try stored requirements ---
    try:
        from app.data_source import get_source
        src = get_source()
        intervals, err = src.get_requirements(lob, date_obj)
        if not err and intervals:
            results = []
            for row in intervals:
                ts = row.get("time", "")
                agents = float(row.get("agents_required", 0) or 0)
                if len(ts) > 10:
                    time_str = ts[11:16]
                else:
                    time_str = ts
                results.append({
                    "time": time_str,
                    "agents_required": agents,
                })
            if results:
                return results
        if err:
            log.info(f"Requirements not available for {lob} {date_obj}: {err}")
    except Exception as e:
        log.info(f"Requirements lookup error for {lob}: {e}")

    # --- 2. Fall back to forecast data → Erlang C ---
    try:
        from app.data_source import get_source
        src = get_source()
        forecast, f_err = src.get_forecast(lob, date_obj)
        if not f_err and forecast:
            from app.forecasting.engine import erlang_c_staffing
            results = []
            for row in forecast:
                ts = row.get("time", "")
                offered = float(row.get("offered", 0) or 0)
                aht = float(row.get("aht", 0) or 0)
                if offered > 0 and aht > 0:
                    ec = erlang_c_staffing(offered, aht)
                    agents = ec["agents_with_shrinkage"]
                else:
                    agents = 0
                if len(ts) > 10:
                    time_str = ts[11:16]
                else:
                    time_str = ts
                results.append({
                    "time": time_str,
                    "agents_required": agents,
                })
            if results:
                log.info(f"Generated requirements from forecast for {lob} {date_obj} "
                         f"({len(results)} intervals)")
                return results
        if f_err:
            log.info(f"Forecast also not available for {lob} {date_obj}: {f_err}")
    except Exception as e:
        log.info(f"Forecast fallback error for {lob}: {e}")

    return []


def get_multi_skill_requirements(lob, date_obj, sheet=None):
    """
    Calculate per-skill-group staffing requirements for a LOB.

    If the LOB has multiple skill groups mapped, splits the total
    requirement proportionally based on how many employees hold each
    skill group (weighted by proficiency effectiveness).

    Returns:
      {
        skill_group_name: [{time: "HH:MM", agents_required: float}, ...],
        ...
      }
    If no multi-skill split applies, returns {lob: requirements}.
    """
    base_reqs = _get_requirements_for_date(lob, date_obj, sheet)
    if not base_reqs:
        return {lob: []}

    # Check if there are multiple skill groups with employees mapped to this LOB
    try:
        from app.models import SkillGroup, SkillMapping, Employee, PlanningUnit, EmployeePlanningUnit, db
        from app.data_source import normalize_lob

        lob_norm = normalize_lob(lob.strip()).lower()

        # Find the planning unit for this LOB
        pu = _org_pu().filter(
            db.func.lower(PlanningUnit.name) == lob_norm
        ).first()

        if not pu:
            return {lob: base_reqs}

        # Get all employees in this LOB (primary FK + EmployeePlanningUnit)
        emps = _org_emp().filter_by(planning_unit_id=pu.id).filter(
            db.func.lower(Employee.status).notin_(["inactive", "terminated", "deleted"])
        ).all()

        # Also include employees assigned via EmployeePlanningUnit
        seen_ids = {e.id for e in emps}
        try:
            import datetime as _dt
            today = _dt.date.today()
            epu_rows = EmployeePlanningUnit.query.filter_by(
                planning_unit_id=pu.id
            ).filter(
                EmployeePlanningUnit.valid_from <= today,
                db.or_(
                    EmployeePlanningUnit.valid_to.is_(None),
                    EmployeePlanningUnit.valid_to >= today,
                ),
            ).all()
            for epu in epu_rows:
                if epu.employee_id not in seen_ids:
                    emp = Employee.query.get(epu.employee_id)
                    if emp and str(emp.status or "").strip().lower() not in ("inactive", "terminated", "deleted"):
                        emps.append(emp)
                        seen_ids.add(emp.id)
        except Exception:
            pass

        if not emps:
            return {lob: base_reqs}

        # Calculate effective capacity per skill group
        skill_capacity = defaultdict(float)  # skill_group_name → total effectiveness
        total_capacity = 0.0

        for emp in emps:
            mappings = SkillMapping.query.filter_by(
                employee_id=emp.id, is_active=True
            ).join(SkillGroup).all()

            if mappings:
                for m in mappings:
                    eff = proficiency_to_effectiveness(m.proficiency)
                    skill_capacity[m.skill_group.name] += eff
                    total_capacity += eff
            else:
                # No explicit mapping — count under primary LOB
                skill_capacity[lob] += 1.0
                total_capacity += 1.0

        if len(skill_capacity) <= 1 or total_capacity == 0:
            return {lob: base_reqs}

        # Split requirements proportionally by skill capacity
        result = {}
        for sg_name, cap in skill_capacity.items():
            ratio = cap / total_capacity
            result[sg_name] = [
                {
                    "time": r["time"],
                    "agents_required": round(r["agents_required"] * ratio, 2),
                }
                for r in base_reqs
            ]

        log.info(f"Multi-skill split for {lob}: {len(skill_capacity)} groups, "
                 f"ratios: {', '.join(f'{k}={v/total_capacity:.1%}' for k, v in skill_capacity.items())}")
        return result

    except Exception as e:
        log.warning(f"Multi-skill requirements error: {e}")
        return {lob: base_reqs}


def get_skill_proficiency_map(lob=None):
    """
    Load skill proficiency mappings from the DB.
    Returns dict: employee_db_id → {skill_group_name: proficiency (1-5)}.
    If lob is given, also returns multi-skilled employees who have that
    skill group in their mappings (even if their primary LOB differs).
    """
    try:
        from app.models import SkillGroup, SkillMapping, Employee
        query = SkillMapping.query.filter_by(is_active=True).join(SkillGroup)
        if lob:
            from app.data_source import normalize_lob
            lob_norm = normalize_lob(lob.strip()).lower()
            # Get all skill groups, then filter mappings for employees
            # who have any mapping to a group matching this LOB
            all_groups = SkillGroup.query.filter_by(is_active=True).all()
            matching_group_ids = [
                g.id for g in all_groups
                if normalize_lob(g.name).lower() == lob_norm
            ]
            if not matching_group_ids:
                return {}
            # Get all employees mapped to these groups
            mappings = SkillMapping.query.filter(
                SkillMapping.skill_group_id.in_(matching_group_ids),
                SkillMapping.is_active == True
            ).all()
        else:
            mappings = query.all()

        result = {}
        for m in mappings:
            emp_id = m.employee_id
            if emp_id not in result:
                result[emp_id] = {}
            sg = m.skill_group
            if sg:
                result[emp_id][sg.name] = m.proficiency
        return result
    except Exception as e:
        log.debug(f"get_skill_proficiency_map: {e}")
        return {}


def proficiency_to_effectiveness(proficiency):
    """
    Convert a 1-5 proficiency rating to an effectiveness multiplier.
    5 = 1.0 (full effectiveness), 1 = 0.4 (minimal effectiveness).
    """
    # Linear scale: 1→0.4, 2→0.55, 3→0.7, 4→0.85, 5→1.0
    return round(0.25 + (proficiency * 0.15), 2)


def score_schedule(days_data, lob=None):
    """
    Score a generated schedule across multiple dimensions.

    Input: list of day dicts from generate_schedule_range output.
    Returns: {
        overall_score: 0-100,
        coverage_score: 0-100,
        cost_score: 0-100,
        balance_score: 0-100,
        details: {...}
    }
    """
    if not days_data:
        return {"overall_score": 0, "coverage_score": 0, "cost_score": 0,
                "balance_score": 0, "details": {}}

    # ── Coverage score ──
    total_intervals = 0
    understaffed_intervals = 0
    overstaffed_intervals = 0
    total_coverage_pct_sum = 0
    worst_gap = 0

    for day in days_data:
        for c in day.get("coverage", []):
            total_intervals += 1
            if c["required"] > 0:
                total_coverage_pct_sum += min(c["coverage_pct"], 100)
                if c["gap"] < 0:
                    understaffed_intervals += 1
                    worst_gap = min(worst_gap, c["gap"])
                elif c["gap"] > 2:  # overstaffed by more than 2
                    overstaffed_intervals += 1

    avg_coverage = (total_coverage_pct_sum / total_intervals
                    if total_intervals > 0 else 0)
    understaffed_pct = (understaffed_intervals / total_intervals * 100
                        if total_intervals > 0 else 0)
    # Coverage score: penalize understaffing heavily
    coverage_score = min(100, max(0, avg_coverage - understaffed_pct * 0.5))

    # ── Cost score (overtime & efficiency) ──
    total_hours = 0
    total_required_hours = 0
    overtime_hours = 0
    employee_hours = defaultdict(float)

    for day in days_data:
        for s in day.get("shifts", []):
            h = s.get("hours", 0)
            total_hours += h
            employee_hours[s.get("employee", "")] += h
        for c in day.get("coverage", []):
            total_required_hours += c.get("required", 0) * (DEFAULT_INTERVAL_MINS / 60)

    # Overtime: employees over 40 hrs across the range
    for emp, hrs in employee_hours.items():
        if hrs > 40:
            overtime_hours += hrs - 40

    # Efficiency: ratio of required to scheduled (closer to 1 is better)
    efficiency = (total_required_hours / total_hours
                  if total_hours > 0 else 0)
    efficiency = min(efficiency, 1.0)  # cap at 1

    overtime_penalty = min(30, overtime_hours * 2)
    cost_score = max(0, min(100, efficiency * 100 - overtime_penalty))

    # ── Balance score (workload distribution) ──
    if employee_hours:
        hrs_values = list(employee_hours.values())
        avg_hrs = sum(hrs_values) / len(hrs_values)
        if avg_hrs > 0:
            variance = sum((h - avg_hrs) ** 2 for h in hrs_values) / len(hrs_values)
            std_dev = variance ** 0.5
            cv = std_dev / avg_hrs  # coefficient of variation
            # Lower CV = more balanced; CV of 0 = perfect, CV > 0.5 = poor
            balance_score = max(0, min(100, 100 - cv * 200))
        else:
            balance_score = 50
    else:
        balance_score = 0

    # ── Overall score ──
    overall_score = round(
        coverage_score * 0.50 +  # coverage is most important
        cost_score * 0.25 +
        balance_score * 0.25, 1
    )

    return {
        "overall_score": round(overall_score, 1),
        "coverage_score": round(coverage_score, 1),
        "cost_score": round(cost_score, 1),
        "balance_score": round(balance_score, 1),
        "details": {
            "avg_coverage_pct": round(avg_coverage, 1),
            "understaffed_intervals": understaffed_intervals,
            "overstaffed_intervals": overstaffed_intervals,
            "total_intervals": total_intervals,
            "worst_gap": round(worst_gap, 1),
            "total_hours": round(total_hours, 1),
            "total_required_hours": round(total_required_hours, 1),
            "overtime_hours": round(overtime_hours, 1),
            "num_employees": len(employee_hours),
            "efficiency_pct": round(efficiency * 100, 1),
        },
    }


def _get_employees_for_lob(lob, sheet=None):
    """
    Return active employees assigned to a given LOB/skill.
    Each employee dict has: name, employee_id, lob.

    Strategy (stop at first that returns results):
    1. get_employees() → to_legacy_dict() → match "Latest Skill Name"
    2. DB join: PlanningUnit by name → Employee by planning_unit_id
    3. Google Sheet direct read → match "Latest Skill Name" column
    4. DB all employees + sheet LOB mapping (handles NULL planning_unit_id)
    """
    from app.data_source import normalize_lob
    if not lob:
        return [], [], ["No LOB specified"]
    lob_normalized = normalize_lob(lob.strip()).lower()

    def _is_active(status_val):
        return str(status_val).strip().lower() not in ("inactive", "terminated", "deleted")

    try:
        # ── Path 1: get_employees (legacy dict format) ──
        from app.people.manager import get_employees
        employees, err = get_employees(sheet)
        if err:
            employees = []
        results = []
        for emp in employees:
            if not _is_active(emp.get("Status", "")):
                continue
            skill = (emp.get("Latest Skill Name") or "").strip()
            if normalize_lob(skill).lower() != lob_normalized:
                continue
            first = str(emp.get("First Name", "")).strip()
            last = str(emp.get("Last Name", "")).strip()
            results.append({
                "name": f"{first} {last}".strip(),
                "employee_id": emp.get("Employee ID", ""),
                "lob": skill,
                "team_lead": emp.get("Team Lead", ""),
            })
        if results:
            return results

        # ── Path 2: DB join via PlanningUnit + EmployeePlanningUnit ──
        try:
            from app.models import db, Employee, PlanningUnit, EmployeePlanningUnit
            pu = _org_pu().filter(
                db.func.lower(PlanningUnit.name) == lob_normalized
            ).first()
            if pu:
                seen_ids = set()
                # Primary: employees with planning_unit_id FK
                db_emps = org_scope_emp().filter_by(
                    planning_unit_id=pu.id
                ).filter(
                    db.func.lower(Employee.status).notin_(
                        ["inactive", "terminated", "deleted"]
                    )
                ).all()
                for e in db_emps:
                    seen_ids.add(e.id)
                    results.append({
                        "name": e.full_name,
                        "employee_id": e.employee_id,
                        "lob": pu.name,
                        "team_lead": e.team_lead or "",
                    })
                # Secondary: employees assigned via EmployeePlanningUnit
                import datetime as _dt
                today = _dt.date.today()
                epu_rows = EmployeePlanningUnit.query.filter_by(
                    planning_unit_id=pu.id
                ).filter(
                    EmployeePlanningUnit.valid_from <= today,
                    db.or_(
                        EmployeePlanningUnit.valid_to.is_(None),
                        EmployeePlanningUnit.valid_to >= today,
                    ),
                ).all()
                for epu in epu_rows:
                    if epu.employee_id in seen_ids:
                        continue
                    emp = Employee.query.get(epu.employee_id)
                    if not emp or str(emp.status or "").strip().lower() in ("inactive", "terminated", "deleted"):
                        continue
                    seen_ids.add(emp.id)
                    results.append({
                        "name": emp.full_name,
                        "employee_id": emp.employee_id,
                        "lob": pu.name,
                        "team_lead": emp.team_lead or "",
                        "_priority": epu.priority,
                    })
                if results:
                    log.info(f"LOB '{lob}': found {len(results)} via DB join ({len(epu_rows)} from multi-PU)")
                    return results
        except Exception as fb_err:
            log.warning(f"DB join fallback error: {fb_err}")

        # ── Path 3: Google Sheet direct read ──
        sheet_records = None
        try:
            from app.people.manager import _open_sheet
            sh, sh_err = _open_sheet()
            if sh and not sh_err:
                ws = sh.worksheet("EMPLOYEES")
                sheet_records = ws.get_all_records()
                for rec in sheet_records:
                    if not _is_active(rec.get("Status", "")):
                        continue
                    skill = (rec.get("Latest Skill Name") or "").strip()
                    if normalize_lob(skill).lower() != lob_normalized:
                        continue
                    first = str(rec.get("First Name", "")).strip()
                    last = str(rec.get("Last Name", "")).strip()
                    results.append({
                        "name": f"{first} {last}".strip(),
                        "employee_id": rec.get("Employee ID", ""),
                        "lob": skill,
                        "team_lead": rec.get("Team Lead", ""),
                    })
                if results:
                    log.info(f"LOB '{lob}': found {len(results)} via sheet direct read")
                    # Also repair planning_unit_id while we have the data
                    _try_repair_pu(sheet_records)
                    return results
        except Exception as sh_err:
            log.warning(f"Sheet fallback error: {sh_err}")

        # ── Path 4: DB employees + sheet LOB mapping ──
        # Handles the case where DB employees have NULL planning_unit_id
        # but the sheet knows which LOB they belong to
        if sheet_records is None:
            try:
                from app.people.manager import _open_sheet
                sh, sh_err = _open_sheet()
                if sh and not sh_err:
                    ws = sh.worksheet("EMPLOYEES")
                    sheet_records = ws.get_all_records()
            except Exception:
                pass

        if sheet_records:
            # Build employee_id → LOB from sheet
            sheet_lob_map = {}
            for rec in sheet_records:
                eid = str(rec.get("Employee ID", "")).strip()
                skill = (rec.get("Latest Skill Name") or "").strip()
                if eid and skill:
                    sheet_lob_map[eid] = skill

            if sheet_lob_map:
                try:
                    from app.models import Employee
                    all_emps = _org_emp().filter(
                        db.func.lower(Employee.status).notin_(
                            ["inactive", "terminated", "deleted"]
                        )
                    ).all()
                    for e in all_emps:
                        mapped_lob = sheet_lob_map.get(str(e.employee_id).strip(), "")
                        if normalize_lob(mapped_lob).lower() == lob_normalized:
                            results.append({
                                "name": e.full_name,
                                "employee_id": e.employee_id,
                                "lob": mapped_lob,
                                "team_lead": e.team_lead or "",
                            })
                    if results:
                        log.info(f"LOB '{lob}': found {len(results)} via DB+sheet mapping")
                        _try_repair_pu(sheet_records)
                        return results
                except Exception as e4:
                    log.warning(f"DB+sheet mapping error: {e4}")

        log.warning(f"LOB '{lob}': no employees found via any path")
        return results
    except Exception as e:
        log.warning(f"Employee load error: {e}")
        return []


def _try_repair_pu(sheet_records):
    """Best-effort: set planning_unit_id on employees missing it."""
    try:
        from app.models import db, Employee, PlanningUnit
        missing = _org_emp().filter(Employee.planning_unit_id.is_(None)).all()
        if not missing:
            return
        lob_map = {}
        for rec in sheet_records:
            eid = str(rec.get("Employee ID", "")).strip()
            skill = (rec.get("Latest Skill Name") or "").strip()
            if eid and skill:
                lob_map[eid] = skill
        pu_cache = {}
        updated = 0
        for emp in missing:
            lob_name = lob_map.get(str(emp.employee_id).strip())
            if not lob_name:
                continue
            if lob_name not in pu_cache:
                pu = _org_pu().filter(
                    db.func.lower(PlanningUnit.name) == lob_name.lower()
                ).first()
                if not pu:
                    pu = PlanningUnit(name=lob_name)
                    db.session.add(pu)
                    db.session.flush()
                pu_cache[lob_name] = pu
            emp.planning_unit_id = pu_cache[lob_name].id
            updated += 1
        if updated:
            db.session.commit()
            log.info(f"Repaired planning_unit_id for {updated} employees")
    except Exception as e:
        log.warning(f"PU repair error: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass


def _get_db_availability(employee_db_id, day_of_week):
    """
    Check the EmployeeAvailability DB table for per-day constraints.
    Returns dict or None if no record exists.
    """
    try:
        from app.models import EmployeeAvailability
        row = EmployeeAvailability.query.filter_by(
            employee_id=employee_db_id, day_of_week=day_of_week
        ).first()
        if not row:
            return None
        return {
            "is_available": row.is_available,
            "earliest_start": row.earliest_start.strftime("%H:%M") if row.earliest_start else None,
            "latest_start": row.latest_start.strftime("%H:%M") if row.latest_start else None,
            "latest_end": row.latest_end.strftime("%H:%M") if row.latest_end else None,
        }
    except Exception:
        return None


def _get_shift_sequence_shift(employee_db_id, date_obj):
    """
    Check if an employee has a shift sequence assignment and return the
    day model shift for the given date based on their cycle position.
    Returns shift dict (same format as _get_rotation_shift) or None.

    Pattern keys are 'w{week}_d{day_index}' where week is 1-based and
    day_index is 0 (Mon) through 6 (Sun). Values are day-model IDs.
    """
    try:
        import json as _json
        from app.models import EmployeeShiftSequence, DayModel

        assignment = EmployeeShiftSequence.query.filter_by(
            employee_id=employee_db_id
        ).first()
        if not assignment:
            return None

        # Check validity period
        if assignment.valid_from and date_obj < assignment.valid_from:
            return None
        if assignment.valid_to and date_obj > assignment.valid_to:
            return None

        seq = assignment.shift_sequence
        if not seq or not seq.is_active:
            return None

        # Get the assigned row
        row = assignment.row
        if not row:
            return None

        pattern = _json.loads(row.pattern_json) if row.pattern_json else {}
        if not pattern:
            return None

        cycle_weeks = seq.cycle_weeks or 1

        # Calculate which week in the cycle this date falls on
        ref_date = assignment.reference_date or (seq.created_at.date() if seq.created_at else date_obj)
        days_elapsed = (date_obj - ref_date).days
        if days_elapsed < 0:
            days_elapsed = 0
        weeks_elapsed = days_elapsed // 7
        current_week = (weeks_elapsed % cycle_weeks) + 1  # 1-based to match w1, w2, ...

        day_index = date_obj.weekday()  # 0=Mon, 6=Sun
        key = f"w{current_week}_d{day_index}"

        dm_id = pattern.get(key)
        if dm_id in (None, "", "off", "0", 0):
            # Day off in this rotation
            return {"off": True, "name": seq.name}

        try:
            dm = DayModel.query.get(int(dm_id))
        except (TypeError, ValueError):
            dm = None
        if not dm:
            return None

        return {
            "start": dm.start_time,
            "end": dm.end_time,
            "hours": dm.total_hours or dm.paid_hours or 8.0,
            "type": "full" if (dm.total_hours or 8) > 5 else "half",
            "name": dm.name,
        }
    except Exception as e:
        log.warning(f"Shift sequence lookup error for employee {employee_db_id}: {e}")
        return None


def _get_lob_shift_sequence_shift(shift_sequence_id, date_obj):
    """
    Look up a day model from a LOB-level shift sequence for the given date.
    Used as a fallback when the LOB has no forecast requirements and the
    employee has no individual shift sequence / quartile assignment.

    Uses the FIRST row of the shift sequence (row position 0) as the default
    pattern for all employees.

    Returns shift dict or None.
    """
    try:
        import json as _json
        from app.models import ShiftSequence, ShiftSequenceRow, DayModel

        seq = ShiftSequence.query.get(int(shift_sequence_id))
        if not seq or not seq.is_active:
            return None

        # Use the first row as the default pattern
        row = ShiftSequenceRow.query.filter_by(
            shift_sequence_id=seq.id
        ).order_by(ShiftSequenceRow.position).first()
        if not row:
            return None

        pattern = _json.loads(row.pattern_json) if row.pattern_json else {}
        if not pattern:
            return None

        cycle_weeks = seq.cycle_weeks or 1

        # Calculate which week in the cycle this date falls on
        ref_date = seq.created_at.date() if seq.created_at else date_obj
        days_elapsed = (date_obj - ref_date).days
        if days_elapsed < 0:
            days_elapsed = 0
        weeks_elapsed = days_elapsed // 7
        current_week = (weeks_elapsed % cycle_weeks) + 1

        day_index = date_obj.weekday()
        key = f"w{current_week}_d{day_index}"

        dm_id = pattern.get(key)
        if dm_id in (None, "", "off", "0", 0):
            return {"off": True, "name": seq.name}

        try:
            dm = DayModel.query.get(int(dm_id))
        except (TypeError, ValueError):
            dm = None
        if not dm:
            return None

        return {
            "start": dm.start_time,
            "end": dm.end_time,
            "hours": dm.total_hours or dm.paid_hours or 8.0,
            "type": "full" if (dm.total_hours or 8) > 5 else "half",
            "name": dm.name,
        }
    except Exception as e:
        log.warning(f"LOB shift sequence lookup error for seq {shift_sequence_id}: {e}")
        return None


def _resolve_employee_db_id(employee_ext_id):
    """Look up the DB primary key for an employee by their external employee_id."""
    try:
        from app.models import Employee
        emp = _org_emp().filter_by(employee_id=employee_ext_id).first()
        return emp.id if emp else None
    except Exception:
        return None


def _get_wtpm_eligible_shifts(employee_db_id, date_obj):
    """
    Resolve the Work Time Pattern Model chain for an employee on a given date.

    Chain: Employee → EmployeeWorkTimePattern → WorkTimePatternModel
           → (cycle to current week's) WeekTimePattern → eligible DayModels

    The WTPM may contain multiple WeekTimePatterns that cycle. The reference_date
    on the EmployeeWorkTimePattern determines which week in the cycle we're on.

    Returns:
        list of DayModel dicts [{name, start_time, end_time, paid_hours, total_hours,
                                  model_type, color, activities_json, day_model_id}]
        or empty list if no WTPM assigned or no eligible day models for this date.
    """
    try:
        import json as _json
        from app.models import (EmployeeWorkTimePattern, WorkTimePatternModel,
                                WorkTimePatternModelPattern, WeekTimePattern,
                                WeekTimePatternDayModel, DayModel)

        # Find the employee's active WTPM assignment
        assignment = EmployeeWorkTimePattern.query.filter_by(
            employee_id=employee_db_id
        ).first()
        if not assignment:
            return []

        # Check validity period
        if assignment.valid_from and date_obj < assignment.valid_from:
            return []
        if assignment.valid_to and date_obj > assignment.valid_to:
            return []

        wtpm = assignment.work_time_pattern_model
        if not wtpm or not wtpm.is_active:
            return []

        # Get the ordered week time patterns for this WTPM
        pattern_links = WorkTimePatternModelPattern.query.filter_by(
            work_time_pattern_model_id=wtpm.id
        ).order_by(WorkTimePatternModelPattern.position).all()

        if not pattern_links:
            return []

        # Determine which week pattern to use based on cycle position
        ref_date = assignment.reference_date or date_obj
        days_elapsed = (date_obj - ref_date).days
        if days_elapsed < 0:
            days_elapsed = 0
        weeks_elapsed = days_elapsed // 7
        cycle_length = len(pattern_links)
        current_week_idx = weeks_elapsed % cycle_length

        wtp_link = pattern_links[current_week_idx]
        wtp = wtp_link.week_time_pattern
        if not wtp or not wtp.is_active:
            return []

        # Get eligible day models from this week time pattern
        dm_links = WeekTimePatternDayModel.query.filter_by(
            week_time_pattern_id=wtp.id
        ).order_by(WeekTimePatternDayModel.position).all()

        if not dm_links:
            return []

        # Filter day models by day_type matching today
        day_of_week = date_obj.weekday()  # 0=Mon ... 6=Sun
        if day_of_week < 5:
            today_type = "weekday"
        elif day_of_week == 5:
            today_type = "saturday"
        else:
            today_type = "sunday"

        eligible = []
        for link in dm_links:
            dm = link.day_model
            if not dm or not dm.is_active:
                continue
            # day_type filter: "any" matches everything, otherwise must match
            if dm.day_type and dm.day_type != "any" and dm.day_type != today_type:
                continue
            eligible.append({
                "day_model_id": dm.id,
                "name": dm.name,
                "abbreviation": dm.abbreviation or "",
                "start_time": dm.start_time,
                "end_time": dm.end_time,
                "paid_hours": dm.paid_hours or 8.0,
                "total_hours": dm.total_hours or 8.5,
                "model_type": dm.model_type or "Fixed",
                "color": dm.color or "#4472C4",
                "activities_json": dm.activities_json or "[]",
            })

        return eligible

    except Exception as e:
        log.warning(f"WTPM resolution error for employee {employee_db_id}: {e}")
        return []


def _get_quartile_eligible_shifts(employee_db_id, date_obj):
    """
    Resolve eligible day models from an employee's quartile entity assignment.

    Chain: Employee → EmployeeQuartile.schedule_quartile_id → WeekTimePattern → DayModels

    This is the direct quartile path (as opposed to the WTPM rotation path).
    Returns list of DayModel dicts or empty list if no quartile assigned.
    """
    try:
        from app.models import (EmployeeQuartile, WeekTimePattern,
                                WeekTimePatternDayModel)

        eq = EmployeeQuartile.query.filter_by(
            employee_id=employee_db_id
        ).filter(EmployeeQuartile.end_date.is_(None)).first()

        if not eq or not eq.schedule_quartile_id:
            return []

        wtp = WeekTimePattern.query.get(eq.schedule_quartile_id)
        if not wtp or not wtp.is_active:
            return []

        dm_links = WeekTimePatternDayModel.query.filter_by(
            week_time_pattern_id=wtp.id
        ).order_by(WeekTimePatternDayModel.position).all()

        if not dm_links:
            return []

        day_of_week = date_obj.weekday()
        if day_of_week < 5:
            today_type = "weekday"
        elif day_of_week == 5:
            today_type = "saturday"
        else:
            today_type = "sunday"

        eligible = []
        for link in dm_links:
            dm = link.day_model
            if not dm or not dm.is_active:
                continue
            if dm.day_type and dm.day_type != "any" and dm.day_type != today_type:
                continue
            eligible.append({
                "day_model_id": dm.id,
                "name": dm.name,
                "abbreviation": dm.abbreviation or "",
                "start_time": dm.start_time,
                "end_time": dm.end_time,
                "paid_hours": dm.paid_hours or 8.0,
                "total_hours": dm.total_hours or 8.5,
                "model_type": dm.model_type or "Fixed",
                "color": dm.color or "#4472C4",
                "activities_json": dm.activities_json or "[]",
            })
        return eligible
    except Exception as e:
        log.warning(f"Quartile shift resolution error for employee {employee_db_id}: {e}")
        return []


def _get_contract_eligible_shifts(employee_db_id, date_obj):
    """
    Resolve eligible day models from an employee's Contract.allowed_shift_templates.
    Fallback when no EmployeeQuartile override exists.
    Returns list of DayModel dicts or empty list.
    """
    try:
        import json as _json
        from app.models import Employee, DayModel

        emp = Employee.query.get(employee_db_id)
        if not emp or not emp.contract_id:
            return []

        contract = emp.contract
        if not contract or not contract.allowed_shift_templates:
            return []

        dm_ids = _json.loads(contract.allowed_shift_templates)
        if not dm_ids:
            return []

        day_of_week = date_obj.weekday()
        if day_of_week < 5:
            today_type = "weekday"
        elif day_of_week == 5:
            today_type = "saturday"
        else:
            today_type = "sunday"

        eligible = []
        for dm_id in dm_ids:
            dm = DayModel.query.get(int(dm_id))
            if not dm or not dm.is_active:
                continue
            if dm.day_type and dm.day_type != "any" and dm.day_type != today_type:
                continue
            eligible.append({
                "day_model_id": dm.id,
                "name": dm.name,
                "abbreviation": dm.abbreviation or "",
                "start_time": dm.start_time,
                "end_time": dm.end_time,
                "paid_hours": dm.paid_hours or 8.0,
                "total_hours": dm.total_hours or 8.5,
                "model_type": dm.model_type or "Fixed",
                "color": dm.color or "#4472C4",
                "activities_json": dm.activities_json or "[]",
            })
        return eligible
    except Exception as e:
        log.warning(f"Contract shift resolution error for employee {employee_db_id}: {e}")
        return []


def _get_employee_quartile(employee_db_id, planning_unit_id=None):
    """
    Get an employee's scheduling priority (1-4, lower = higher priority).
    Checks EmployeeQuartile first, then falls back to Contract.scheduling_priority.
    Returns the priority number or None if not assigned.
    """
    try:
        from app.models import EmployeeQuartile, Employee
        q = EmployeeQuartile.query.filter_by(employee_id=employee_db_id)
        if planning_unit_id:
            q = q.filter(
                (EmployeeQuartile.planning_unit_id == planning_unit_id) |
                (EmployeeQuartile.planning_unit_id.is_(None))
            )
        row = q.first()
        if row:
            return row.quartile

        # Fallback to Contract.scheduling_priority
        emp = Employee.query.get(employee_db_id)
        if emp and emp.contract and emp.contract.scheduling_priority:
            return emp.contract.scheduling_priority
        return None
    except Exception:
        return None


def _has_quartile_assignments(planning_unit_id):
    """Check if any employees in this planning unit have quartile assignments."""
    try:
        from app.models import EmployeeQuartile
        count = EmployeeQuartile.query.filter(
            (EmployeeQuartile.planning_unit_id == planning_unit_id) |
            (EmployeeQuartile.planning_unit_id.is_(None))
        ).count()
        return count > 0
    except Exception:
        return False


def _get_availability(employee_name, date_obj, availability_map=None, employee_ext_id=None, _db_id_cache=None):
    """
    Check if an employee is available on a given date and what
    restrictions they have. Merges:
      1. PTO (highest priority — employee is off)
      2. Accommodations from people manager (day-level off/half/fill, shift times)
      3. EmployeeAvailability DB table (per-day windows: earliest/latest start, latest end)

    Returns dict:
      {available: bool, day_type: "fill"|"off"|"half",
       shift_start: str|None, shift_end: str|None,
       earliest_start: str|None, latest_start: str|None, latest_end: str|None}
    """
    if availability_map is None:
        try:
            from app.people.manager import get_availability_map
            availability_map = get_availability_map()
        except Exception:
            return {"available": True, "day_type": "fill",
                    "shift_start": None, "shift_end": None,
                    "earliest_start": None, "latest_start": None, "latest_end": None}

    info = availability_map.get(employee_name, {})

    # Check PTO first
    pto_dates = info.get("pto_dates", set())
    if date_obj in pto_dates:
        return {"available": False, "day_type": "off",
                "shift_start": None, "shift_end": None,
                "earliest_start": None, "latest_start": None, "latest_end": None}

    # Start with defaults
    result = {
        "available": True, "day_type": "fill",
        "shift_start": None, "shift_end": None,
        "earliest_start": None, "latest_start": None, "latest_end": None,
    }

    # Check accommodations
    accom = info.get("accommodations", {})
    if accom:
        day_name = DAYS_OF_WEEK[date_obj.weekday()]
        day_val = str(accom.get(day_name, "fill")).strip().lower()
        if day_val == "off":
            log.info(f"  → {employee_name} marked off by accommodation ({day_name}={day_val})")
            return {"available": False, "day_type": "off",
                    "shift_start": None, "shift_end": None,
                    "earliest_start": None, "latest_start": None, "latest_end": None}
        result["day_type"] = day_val if day_val in ("fill", "half") else "fill"
        result["shift_start"] = accom.get("Shift Start") or None
        result["shift_end"] = accom.get("Shift End") or None

    # Check EmployeeAvailability DB table (overrides/supplements accommodations)
    if employee_ext_id:
        db_id = (_db_id_cache or {}).get(employee_ext_id) if _db_id_cache else None
        if db_id is None:
            db_id = _resolve_employee_db_id(employee_ext_id)
        if db_id:
            day_of_week = date_obj.weekday()  # 0=Mon ... 6=Sun
            db_avail = _get_db_availability(db_id, day_of_week)
            if db_avail:
                if not db_avail["is_available"]:
                    log.info(f"  → {employee_name} marked unavailable by EmployeeAvailability "
                             f"(day_of_week={day_of_week})")
                    return {"available": False, "day_type": "off",
                            "shift_start": None, "shift_end": None,
                            "earliest_start": None, "latest_start": None, "latest_end": None}
                result["earliest_start"] = db_avail.get("earliest_start")
                result["latest_start"] = db_avail.get("latest_start")
                result["latest_end"] = db_avail.get("latest_end")

    return result


def _explain_unavailability(employee_name, date_obj, availability_map, employee_ext_id=None):
    """Return a human-readable reason why an employee is unavailable on a date."""
    info = availability_map.get(employee_name, {})

    # Check PTO
    pto_dates = info.get("pto_dates", set())
    if date_obj in pto_dates:
        return "PTO"

    # Check accommodations
    accom = info.get("accommodations", {})
    if accom:
        day_name = DAYS_OF_WEEK[date_obj.weekday()]
        day_val = str(accom.get(day_name, "fill")).strip().lower()
        if day_val == "off":
            return f"accommodation ({day_name}=off)"

    # Check DB availability
    if employee_ext_id:
        db_id = _resolve_employee_db_id(employee_ext_id)
        if db_id:
            day_of_week = date_obj.weekday()
            db_avail = _get_db_availability(db_id, day_of_week)
            if db_avail and not db_avail["is_available"]:
                return f"EmployeeAvailability (day {day_of_week}=unavailable)"

    return "unknown reason"


# ═════════════════════════════════════════════════════════════
# SHIFT GENERATION
# ═════════════════════════════════════════════════════════════

def _time_to_minutes(time_str):
    """Convert 'HH:MM' to minutes from midnight."""
    try:
        parts = time_str.split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return 0


def _minutes_to_time(mins):
    """Convert minutes from midnight to 'HH:MM'."""
    h = mins // 60
    m = mins % 60
    return f"{h:02d}:{m:02d}"


def _get_day_model_rules(start_time, end_time, planning_unit_id=None):
    """Look up activity placement rules from DayModel.activities_json.
    Returns list of rule dicts if a matching day model is found, else None."""
    try:
        from app.models import DayModel, SegmentCode
        import json as _json

        # Build SegmentCode lookup (code for matching, label for display)
        _code_by_id = {}
        _label_by_code = {}
        for sc in SegmentCode.query.all():
            _code_by_id[str(sc.id)] = sc.code
            _code_by_id[sc.code] = sc.code
            _label_by_code[sc.code] = getattr(sc, 'label', None) or sc.code

        # Try matching with PU first, then without
        for pu_id in ([planning_unit_id, None] if planning_unit_id else [None]):
            for dm in DayModel.query.filter_by(is_active=True, start_time=start_time, end_time=end_time).all():
                if dm.planning_unit_id == pu_id:
                    acts = _json.loads(dm.activities_json) if dm.activities_json else []
                    if acts:
                        rules = []
                        for act in acts:
                            act_id = str(act.get("activity_id", ""))
                            act_type = _code_by_id.get(act_id, act_id)
                            rules.append({
                                "type": act_type,
                                "label": _label_by_code.get(act_type, act_type),
                                "offset_mins": act.get("offset_mins") or act.get("window_start_mins", 0),
                                "duration_mins": act.get("duration_mins", 15),
                                "is_flexible": True,
                                "window_start_mins": act.get("window_start_mins", 0),
                                "window_end_mins": act.get("window_end_mins") or (act.get("offset_mins") or act.get("window_start_mins", 0)) + act.get("duration_mins", 15),
                                "interval_mins": act.get("interval_mins"),
                                "relative": act.get("relative", True),
                            })
                        rules.sort(key=lambda r: r["offset_mins"])
                        return rules
        return None
    except Exception as e:
        log.warning(f"Day model rules lookup error: {e}")
        return None


def _generate_segments(start_time, end_time, shift_type, stagger_index=0, total_employees=1,
                       planning_unit_id=None):
    """
    Build the segments list for a shift, inserting break and lunch
    windows into on-call blocks.

    For flexible segments (breaks/lunch with windows), the stagger_index
    distributes placement across the window so not everyone takes break
    at the same time. Employee 0 gets the earliest slot, employee N gets
    a later slot, evenly spread across the window.

    Args:
        start_time: "HH:MM" shift start
        end_time: "HH:MM" shift end
        shift_type: "full" or "half"
        stagger_index: this employee's index (0-based) for staggering
        total_employees: total number of employees being scheduled (for stagger spread)
        planning_unit_id: optional PU id for day model matching

    Returns list of:
      {type: "on-call"|"break"|"lunch", start: "HH:MM", end: "HH:MM",
       duration_mins: int}
    """
    s_min = _time_to_minutes(start_time)
    e_min = _time_to_minutes(end_time)

    # Prefer day model activity windows, fall back to segment code rules.
    # When falling back, use shift duration (not label) to pick full vs half
    # rules — labels like "Closer"/"Opener" aren't "full"/"half".
    rules = _get_day_model_rules(start_time, end_time, planning_unit_id)
    if rules is None:
        shift_dur = e_min - s_min
        if shift_dur < 0:
            shift_dur += 1440  # overnight
        effective_type = "full" if shift_dur >= 360 else "half"  # 6+ hrs = full
        rules = _get_segment_rules(effective_type)

    # Collect break/lunch windows that fit within the shift
    pauses = []
    for rule in rules:
        is_flex = rule.get("is_flexible", False)
        duration = rule["duration_mins"]
        relative = rule.get("relative", True)
        default_offset = rule.get("offset_mins") or rule.get("window_start_mins", 0)

        if is_flex and total_employees > 1:
            # Stagger within the window
            win_start = rule.get("window_start_mins", default_offset)
            win_end = rule.get("window_end_mins", default_offset)
            # Available window for start times (must leave room for duration)
            window_range = max(0, win_end - win_start)
            if total_employees > 1 and window_range > 0:
                step = window_range / total_employees
                offset = win_start + int(step * stagger_index)
            else:
                offset = default_offset
        else:
            offset = default_offset

        if relative:
            p_start = s_min + offset
        else:
            # Absolute clock minutes
            p_start = offset
        p_end = p_start + duration
        if p_end <= e_min:
            pauses.append({
                "type": rule["type"],
                "label": rule.get("label", rule["type"]),
                "start_min": p_start,
                "end_min": p_end,
                "duration_mins": duration,
            })

    # Build segments: fill gaps between pauses with on-call
    segments = []
    cursor = s_min
    for p in sorted(pauses, key=lambda x: x["start_min"]):
        # Resolve overlaps — if this pause starts before cursor, push it forward
        if p["start_min"] < cursor:
            p["start_min"] = cursor
            p["end_min"] = cursor + p["duration_mins"]
            if p["end_min"] > e_min:
                continue  # doesn't fit, skip

        if cursor < p["start_min"]:
            segments.append({
                "type": "on-call",
                "start": _minutes_to_time(cursor),
                "end": _minutes_to_time(p["start_min"]),
                "duration_mins": p["start_min"] - cursor,
            })
        segments.append({
            "type": p["type"],
            "start": _minutes_to_time(p["start_min"]),
            "end": _minutes_to_time(p["end_min"]),
            "duration_mins": p["duration_mins"],
        })
        cursor = p["end_min"]

    # Trailing on-call block
    if cursor < e_min:
        segments.append({
            "type": "on-call",
            "start": _minutes_to_time(cursor),
            "end": _minutes_to_time(e_min),
            "duration_mins": e_min - cursor,
        })

    return segments


def generate_shifts(lob, date_obj, shift_length_hrs=None, sheet=None, employee_ids=None,
                    use_proficiency=True, shift_sequence_id=None):
    """
    Generate shift assignments for a LOB on a given date.
    Results are cached per (lob, date) within the same Flask request
    so multiple realtime endpoints don't repeat the work.

    Algorithm:
    1. Load interval requirements for the date
    2. Load available employees for the LOB
    3. Find the peak requirement to determine how many shifts needed
    4. Assign employees to shifts that best cover the requirement curve
    5. Respect accommodations (restricted hours, half days)
    6. Respect PTO (skip unavailable employees)
    7. Weight effective headcount by skill proficiency (if enabled)

    Returns:
        shifts: list of {employee, start, end, hours, type}
        unassigned: list of employee names with no shift
        warnings: list of strings
    """
    # ── Request-scoped cache (avoids 3× generate_shifts per page load) ──
    if not employee_ids:  # Only cache default (unfiltered) calls
        try:
            from flask import g
            cache_key = f"shifts_{lob}_{date_obj}"
            if hasattr(g, '_shift_cache') and cache_key in g._shift_cache:
                return g._shift_cache[cache_key]
        except RuntimeError:
            pass  # Outside Flask request context

    if shift_length_hrs is None:
        shift_length_hrs = DEFAULT_SHIFT_LENGTH_HRS

    shift_length_mins = int(shift_length_hrs * 60)
    requirements = _get_requirements_for_date(lob, date_obj, sheet)
    all_employees = _get_employees_for_lob(lob, sheet)
    employees = list(all_employees)
    warnings = []

    # ── Holiday / special day check ──
    special_day_info = _get_special_day_for_date(lob, date_obj)
    if special_day_info:
        sd_name = special_day_info["name"]
        sd_factor = special_day_info["volume_factor"]
        warnings.append(f"📅 {sd_name} — volume factor {sd_factor}")
        if sd_factor == 0.0:
            # Closed day — no shifts needed
            log.info(f"generate_shifts: {lob} on {date_obj}: CLOSED ({sd_name})")
            return [], [e["name"] for e in employees], warnings
        elif sd_factor < 1.0 and requirements:
            # Reduced volume — scale down requirements
            for req in requirements:
                req["required"] = max(1, round(req["required"] * sd_factor))

    log.info(f"generate_shifts: {lob} on {date_obj}: {len(employees)} employees found, "
             f"{len(requirements)} requirement intervals")

    # Load proficiency map for effectiveness weighting
    prof_map = {}
    if use_proficiency:
        prof_map = get_skill_proficiency_map(lob)

    def _emp_effectiveness(emp_dict):
        """Get effectiveness multiplier for an employee based on proficiency."""
        if not prof_map:
            return 1.0
        db_id = _resolve_employee_db_id(emp_dict.get("employee_id"))
        if db_id and db_id in prof_map:
            # Use the max proficiency across matching skill groups
            profs = list(prof_map[db_id].values())
            if profs:
                return proficiency_to_effectiveness(max(profs))
        return 1.0

    # Filter by selected employee IDs if provided
    if employee_ids:
        id_set = set(str(eid) for eid in employee_ids)
        employees = [e for e in employees if str(e.get("employee_id", "")) in id_set]
        log.info(f"  Filtered to {len(employees)} by employee_ids selection")

    if not employees:
        warnings.append(f"No active employees found for {lob}")
        return [], [], warnings

    # Build availability map once
    try:
        from app.people.manager import get_availability_map
        avail_map = get_availability_map(sheet)
    except Exception:
        avail_map = {}

    # If no requirements data, create a basic schedule using business hours
    if not requirements:
        # Look up operating hours from LOBSetting
        default_start, default_end = "08:00", "16:00"
        try:
            from app.models import PlanningUnit, LOBSetting
            from app.data_source import normalize_lob
            lob_norm = normalize_lob(str(lob).strip())
            pu = PlanningUnit.query.filter_by(name=lob_norm).first()
            if pu and pu.lob_setting:
                dow = date_obj.weekday()
                s, e = pu.lob_setting.get_hours_for_day(dow)
                if s and e:
                    default_start = s
                    # Use shift length to cap end time rather than full operating window
                    start_mins = int(s.split(":")[0]) * 60 + int(s.split(":")[1])
                    end_mins = start_mins + shift_length_mins
                    end_from_bh = int(e.split(":")[0]) * 60 + int(e.split(":")[1])
                    if end_mins > end_from_bh:
                        end_mins = end_from_bh
                    default_end = f"{end_mins // 60:02d}:{end_mins % 60:02d}"
        except Exception as exc:
            log.warning("Could not load business hours for scheduling fallback: %s", exc)

        warnings.append(f"No requirements data for {lob} on {date_obj}. "
                        f"Generating default {default_start}–{default_end} shifts for available staff.")
        shifts = []
        unassigned = []
        skip_reasons = []
        for emp in employees:
            avail = _get_availability(emp["name"], date_obj, avail_map,
                                      employee_ext_id=emp.get("employee_id"))
            if not avail["available"]:
                reason = _explain_unavailability(emp["name"], date_obj, avail_map,
                                                 emp.get("employee_id"))
                skip_reasons.append(f"{emp['name']}: {reason}")
                unassigned.append(emp["name"])
                continue

            # Check for rotation-assigned or shift-sequence-assigned shift
            db_id = _resolve_employee_db_id(emp.get("employee_id"))
            rot_shift = _get_shift_sequence_shift(db_id, date_obj) if db_id else None
            shift_reason = ""
            if rot_shift and rot_shift.get("off"):
                skip_reasons.append(f"{emp['name']}: rotation '{rot_shift.get('name')}' day off")
                unassigned.append(emp["name"])
                continue

            if rot_shift:
                start = rot_shift["start"].strftime("%H:%M") if hasattr(rot_shift["start"], "strftime") else str(rot_shift["start"])[:5]
                end = rot_shift["end"].strftime("%H:%M") if hasattr(rot_shift["end"], "strftime") else str(rot_shift["end"])[:5]
                hours = rot_shift.get("hours", shift_length_hrs)
                stype = rot_shift.get("type", "full")
                shift_reason = f"Shift sequence: {rot_shift.get('name', '')} ({start}-{end})"
            else:
                # Check WTPM eligible shifts → quartile entity → contract allowed shifts
                wtpm_shifts = _get_wtpm_eligible_shifts(db_id, date_obj) if db_id else []
                if not wtpm_shifts and db_id:
                    wtpm_shifts = _get_quartile_eligible_shifts(db_id, date_obj)
                if not wtpm_shifts and db_id:
                    wtpm_shifts = _get_contract_eligible_shifts(db_id, date_obj)
                if wtpm_shifts:
                    # Filter by availability, pick first eligible
                    chosen_dm = None
                    for dm in wtpm_shifts:
                        dm_start_min = _time_to_minutes(dm["start_time"])
                        dm_end_min = _time_to_minutes(dm["end_time"])
                        if avail.get("earliest_start") and dm_start_min < _time_to_minutes(avail["earliest_start"]):
                            continue
                        if avail.get("latest_end") and dm_end_min > _time_to_minutes(avail["latest_end"]):
                            continue
                        chosen_dm = dm
                        break
                    if chosen_dm:
                        start = chosen_dm["start_time"]
                        end = chosen_dm["end_time"]
                        hours = chosen_dm.get("total_hours", shift_length_hrs)
                        stype = "full"
                        shift_reason = f"Day model: {chosen_dm.get('name', '')} ({start}-{end})"
                    else:
                        wtpm_shifts = []  # fall through to standard

                # LOB-level shift sequence fallback
                if not wtpm_shifts and shift_sequence_id:
                    lob_ss = _get_lob_shift_sequence_shift(shift_sequence_id, date_obj)
                    if lob_ss and lob_ss.get("off"):
                        skip_reasons.append(f"{emp['name']}: shift sequence '{lob_ss.get('name')}' day off")
                        unassigned.append(emp["name"])
                        continue
                    if lob_ss:
                        start = lob_ss["start"].strftime("%H:%M") if hasattr(lob_ss["start"], "strftime") else str(lob_ss["start"])[:5]
                        end = lob_ss["end"].strftime("%H:%M") if hasattr(lob_ss["end"], "strftime") else str(lob_ss["end"])[:5]
                        hours = lob_ss.get("hours", shift_length_hrs)
                        stype = lob_ss.get("type", "full")
                        wtpm_shifts = [lob_ss]  # mark as resolved
                        shift_reason = f"LOB shift sequence: {lob_ss.get('name', '')} ({start}-{end})"

                if not wtpm_shifts:
                    start = avail.get("shift_start") or default_start
                    # Apply earliest_start constraint
                    if avail.get("earliest_start"):
                        es_min = _time_to_minutes(avail["earliest_start"])
                        if _time_to_minutes(start) < es_min:
                            start = avail["earliest_start"]
                    if avail["day_type"] == "half":
                        end_mins = _time_to_minutes(start) + (shift_length_mins // 2)
                        end = _minutes_to_time(end_mins)
                        hours = shift_length_hrs / 2
                        stype = "half"
                        shift_reason = f"Accommodation: half day ({start}-{end})"
                    else:
                        end_mins = _time_to_minutes(start) + shift_length_mins
                        end = avail.get("shift_end") or _minutes_to_time(end_mins)
                        hours = shift_length_hrs
                        stype = "full"
                        if avail.get("shift_start") or avail.get("shift_end"):
                            shift_reason = f"Accommodation: restricted to {start}-{end}"
                        else:
                            shift_reason = f"Default: LOB hours {default_start}-{default_end}"
                # Cap end time at latest_end
                if avail.get("latest_end"):
                    le_min = _time_to_minutes(avail["latest_end"])
                    if _time_to_minutes(end) > le_min:
                        end = avail["latest_end"]
                        hours = round((_time_to_minutes(end) - _time_to_minutes(start)) / 60, 1)
                        if "Accommodation" not in shift_reason:
                            shift_reason = f"Accommodation: capped at {end} latest end"
            eff = _emp_effectiveness(emp)
            shifts.append({
                "employee": emp["name"],
                "employee_id": emp["employee_id"],
                "start": start,
                "end": end,
                "hours": hours,
                "type": stype,
                "status": "scheduled",
                "team_lead": emp.get("team_lead", ""),
                "effectiveness": eff,
                "reason": shift_reason,
                "segments": [],  # filled below with stagger
            })

        # Apply staggered segments across all scheduled employees
        total_scheduled = len(shifts)
        for idx, shift in enumerate(shifts):
            shift["segments"] = _generate_segments(
                shift["start"], shift["end"], shift["type"],
                stagger_index=idx, total_employees=total_scheduled,
                planning_unit_id=shift.get("planning_unit_id"))

        warnings.extend(_apply_fill_in_rules(lob, date_obj, shifts, employees, avail_map))
        if skip_reasons:
            warnings.append(f"Skipped {len(skip_reasons)} employee(s): " +
                            "; ".join(skip_reasons))
        result = (shifts, unassigned, warnings)
        _cache_shifts(lob, date_obj, employee_ids, result)
        return result

    # Sort requirements by time
    requirements.sort(key=lambda r: r["time"])

    # Determine the operational window from requirements
    req_times = [r["time"] for r in requirements if r["agents_required"] > 0]
    if not req_times:
        warnings.append("All requirements are zero for this date.")
        return [], [e["name"] for e in employees], warnings

    ops_start = req_times[0]
    ops_end_mins = _time_to_minutes(req_times[-1]) + DEFAULT_INTERVAL_MINS
    ops_end = _minutes_to_time(ops_end_mins)

    # Build a minute-level requirement map
    req_by_minute = {}
    for r in requirements:
        t = _time_to_minutes(r["time"])
        for m in range(t, t + DEFAULT_INTERVAL_MINS):
            req_by_minute[m] = r["agents_required"]

    # Determine possible shift start times (every 30 min within ops window)
    ops_start_mins = _time_to_minutes(ops_start)
    possible_starts = list(range(ops_start_mins,
                                  ops_end_mins - shift_length_mins + 1,
                                  DEFAULT_INTERVAL_MINS))
    if not possible_starts:
        possible_starts = [ops_start_mins]

    # Score each possible start time by how much requirement it covers
    def score_start(start_min, length_mins):
        """Sum of requirements covered by a shift starting at start_min."""
        total = 0
        for m in range(start_min, start_min + length_mins, DEFAULT_INTERVAL_MINS):
            total += req_by_minute.get(m, 0)
        return total

    # Track effective headcount per interval (weighted by proficiency)
    scheduled_per_interval = defaultdict(float)

    # Sort employees: those with accommodation restrictions first (they have
    # fewer placement options), then unrestricted employees

    # Pre-load all employee DB IDs in one query to avoid N+1
    _ext_ids = [emp.get("employee_id") for emp in employees if emp.get("employee_id")]
    _db_id_cache = {}
    if _ext_ids:
        try:
            from app.models import Employee as _Emp
            _rows = _Emp.query.filter(_Emp.employee_id.in_(_ext_ids)).all()
            _db_id_cache = {r.employee_id: r.id for r in _rows}
        except Exception:
            pass

    emp_avails = []
    unassigned = []
    log.info(f"Scheduling {len(employees)} employees for {lob} on {date_obj}")
    skip_reasons = []
    for emp in employees:
        avail = _get_availability(emp["name"], date_obj, avail_map,
                                  employee_ext_id=emp.get("employee_id"),
                                  _db_id_cache=_db_id_cache)
        if not avail["available"]:
            reason = _explain_unavailability(emp["name"], date_obj, avail_map,
                                             emp.get("employee_id"))
            log.info(f"  SKIP {emp['name']} ({reason})")
            skip_reasons.append(f"{emp['name']}: {reason}")
            unassigned.append(emp["name"])
            continue
        # Resolve DB id from cache (or fallback to single query)
        ext_id = emp.get("employee_id")
        db_id = _db_id_cache.get(ext_id) if ext_id else None
        if db_id is None and ext_id:
            db_id = _resolve_employee_db_id(ext_id)
        rot_shift = _get_shift_sequence_shift(db_id, date_obj) if db_id else None
        if rot_shift and rot_shift.get("off"):
            log.info(f"  SKIP {emp['name']} (rotation day off)")
            skip_reasons.append(f"{emp['name']}: rotation '{rot_shift.get('name')}' day off")
            unassigned.append(emp["name"])
            continue
        emp_avails.append((emp, avail, rot_shift))

    # ── Resolve WTPM eligible shifts and quartile for each employee ──
    # Enrich emp_avails with WTPM day models and quartile
    pu_id = None
    try:
        from app.models import PlanningUnit, db as _db
        from app.data_source import normalize_lob
        _lob_norm = normalize_lob(lob.strip()).lower()
        _pu = _org_pu().filter(
            _db.func.lower(PlanningUnit.name) == _lob_norm
        ).first()
        pu_id = _pu.id if _pu else None
    except Exception:
        pass

    use_quartiles = _has_quartile_assignments(pu_id) if pu_id else False

    enriched = []  # (emp, avail, rot_shift, wtpm_shifts, quartile)
    for emp, avail, rot_shift in emp_avails:
        ext_id = emp.get("employee_id")
        db_id = _db_id_cache.get(ext_id) if ext_id else None
        if db_id is None and ext_id:
            db_id = _resolve_employee_db_id(ext_id)

        # WTPM eligible day models (only used if no rotation/shift sequence)
        # Chain: WTPM → quartile entity → contract allowed shifts
        wtpm_shifts = []
        if not rot_shift and db_id:
            wtpm_shifts = _get_wtpm_eligible_shifts(db_id, date_obj)
            if not wtpm_shifts:
                wtpm_shifts = _get_quartile_eligible_shifts(db_id, date_obj)
            if not wtpm_shifts:
                wtpm_shifts = _get_contract_eligible_shifts(db_id, date_obj)

        quartile = None
        if use_quartiles and db_id:
            quartile = _get_employee_quartile(db_id, pu_id)

        enriched.append((emp, avail, rot_shift, wtpm_shifts, quartile))

    # Sort employees for optimal placement:
    # 1. Rotation/shift sequence employees first (static, fewest options)
    # 2. WTPM-assigned employees next (constrained to eligible day models)
    # 3. Unrestricted employees last
    # Within each group: if quartiles enabled, Q1 first (lower = better)
    # Then by highest proficiency
    enriched.sort(key=lambda x: (
        0 if x[2] else (1 if x[3] else 2),              # rot > wtpm > unrestricted
        0 if x[1].get("shift_start") or x[1]["day_type"] == "half" else 1,
        (x[4] or 5) if use_quartiles else 0,             # Q1=1 first, unassigned=5 last
        -_emp_effectiveness(x[0]),                        # highest effectiveness first
    ))

    shifts = []
    for emp, avail, rot_shift, wtpm_shifts, quartile in enriched:
        shift_reason = ""
        # ── Priority 1: Rotation/shift sequence — static override ──
        if rot_shift:
            rs = rot_shift["start"]
            re = rot_shift["end"]
            start_min = _time_to_minutes(rs.strftime("%H:%M") if hasattr(rs, "strftime") else str(rs)[:5])
            end_min = _time_to_minutes(re.strftime("%H:%M") if hasattr(re, "strftime") else str(re)[:5])
            length = end_min - start_min
            if length <= 0:
                length = shift_length_mins
                end_min = start_min + length
            shift_reason = f"Shift sequence: {rot_shift.get('name', '')} ({_minutes_to_time(start_min)}-{_minutes_to_time(end_min)})"

        # ── Priority 2: WTPM day models — pick best-fitting eligible shift ──
        elif wtpm_shifts:
            # Filter eligible day models by availability constraints
            candidates = []
            for dm in wtpm_shifts:
                dm_start = _time_to_minutes(dm["start_time"])
                dm_end = _time_to_minutes(dm["end_time"])
                dm_length = dm_end - dm_start
                if dm_length <= 0:
                    continue

                # Apply availability constraints as filters
                if avail.get("earliest_start"):
                    es_min = _time_to_minutes(avail["earliest_start"])
                    if dm_start < es_min:
                        continue  # shift starts too early for this employee
                if avail.get("latest_start"):
                    ls_min = _time_to_minutes(avail["latest_start"])
                    if dm_start > ls_min:
                        continue  # shift starts too late
                if avail.get("latest_end"):
                    le_min = _time_to_minutes(avail["latest_end"])
                    if dm_end > le_min:
                        continue  # shift ends too late

                # Score by how much unmet demand this day model covers
                score = 0
                for m in range(dm_start, dm_end, DEFAULT_INTERVAL_MINS):
                    req = req_by_minute.get(m, 0)
                    already = scheduled_per_interval.get(m, 0)
                    gap = req - already
                    if gap > 0:
                        score += gap
                candidates.append((dm, dm_start, dm_end, dm_length, score))

            if candidates:
                # Pick the day model that covers the most unmet demand
                candidates.sort(key=lambda c: -c[4])
                best_dm, start_min, end_min, length, _ = candidates[0]
                log.info(f"  WTPM: {emp['name']} → {best_dm['name']} "
                         f"({best_dm['start_time']}-{best_dm['end_time']})")
                shift_reason = f"Day model: {best_dm['name']} ({best_dm['start_time']}-{best_dm['end_time']})"
            else:
                # No WTPM day model fits availability — fall back to standard logic
                log.info(f"  WTPM: {emp['name']} — no eligible day model fits availability, "
                         "falling back to standard placement")
                wtpm_shifts = []  # clear so we fall into standard logic below

        # ── Priority 3: Standard placement (no rotation, no WTPM) ──
        if not rot_shift and not wtpm_shifts:
            if avail["day_type"] == "half":
                length = shift_length_mins // 2
            else:
                length = shift_length_mins

            # Build constrained possible_starts based on availability windows
            emp_possible_starts = list(possible_starts)  # copy
            if avail.get("earliest_start"):
                es_min = _time_to_minutes(avail["earliest_start"])
                emp_possible_starts = [s for s in emp_possible_starts if s >= es_min]
            if avail.get("latest_start"):
                ls_min = _time_to_minutes(avail["latest_start"])
                emp_possible_starts = [s for s in emp_possible_starts if s <= ls_min]
            if not emp_possible_starts:
                # Fall back to original list if constraints eliminated everything
                emp_possible_starts = list(possible_starts) if possible_starts else [ops_start_mins]

            # If employee has a fixed shift start from accommodations, use it
            if avail.get("shift_start"):
                start_min = _time_to_minutes(avail["shift_start"])
                # Still respect earliest_start
                if avail.get("earliest_start"):
                    es_min = _time_to_minutes(avail["earliest_start"])
                    start_min = max(start_min, es_min)
                end_min = start_min + length
                if avail.get("shift_end"):
                    end_min = min(end_min, _time_to_minutes(avail["shift_end"]))
                    length = end_min - start_min
                shift_reason = f"Accommodation: restricted to {_minutes_to_time(start_min)}-{_minutes_to_time(end_min)}"
            else:
                # Find the best start time: maximize coverage of unmet demand
                best_start = emp_possible_starts[0] if emp_possible_starts else ops_start_mins
                best_score = -1
                for s in emp_possible_starts:
                    score = 0
                    for m in range(s, s + length, DEFAULT_INTERVAL_MINS):
                        req = req_by_minute.get(m, 0)
                        already = scheduled_per_interval.get(m, 0)
                        gap = req - already
                        if gap > 0:
                            score += gap
                    if score > best_score:
                        best_score = score
                        best_start = s

                start_min = best_start
                end_min = start_min + length
                shift_reason = f"Optimized: best coverage at {_minutes_to_time(start_min)}-{_minutes_to_time(end_min)}"

            if avail["day_type"] == "half":
                shift_reason = f"Accommodation: half day ({_minutes_to_time(start_min)}-{_minutes_to_time(end_min)})"

            # Cap end time at latest_end from availability
            if avail.get("latest_end"):
                le_min = _time_to_minutes(avail["latest_end"])
                if end_min > le_min:
                    end_min = le_min
                    length = end_min - start_min
                    if "Accommodation" not in shift_reason:
                        shift_reason = f"Accommodation: capped at {_minutes_to_time(end_min)} latest end"

        # Record the shift — track effective headcount per interval
        eff = _emp_effectiveness(emp)
        for m in range(start_min, end_min, DEFAULT_INTERVAL_MINS):
            scheduled_per_interval[m] += eff

        stype = "half" if avail["day_type"] == "half" else "full"
        s_time = _minutes_to_time(start_min)
        e_time = _minutes_to_time(end_min)
        shift_dict = {
            "employee": emp["name"],
            "employee_id": emp["employee_id"],
            "start": s_time,
            "end": e_time,
            "hours": round(length / 60, 1),
            "type": stype,
            "status": "scheduled",
            "team_lead": emp.get("team_lead", ""),
            "effectiveness": eff,
            "reason": shift_reason,
            "segments": [],  # filled below with stagger
        }
        if quartile:
            shift_dict["quartile"] = quartile
        if wtpm_shifts and not rot_shift:
            # Record which day model was selected
            best_dm_name = candidates[0][0]["name"] if candidates else None
            if best_dm_name:
                shift_dict["day_model"] = best_dm_name
        shifts.append(shift_dict)

    # Apply staggered segments across all scheduled employees
    total_scheduled = len(shifts)
    for idx, shift in enumerate(shifts):
        shift["segments"] = _generate_segments(
            shift["start"], shift["end"], shift["type"],
            stagger_index=idx, total_employees=total_scheduled,
            planning_unit_id=shift.get("planning_unit_id"))

    # Fill-in / backup rules: cover shift categories nobody landed on
    fill_warnings = _apply_fill_in_rules(lob, date_obj, shifts, employees, avail_map)
    warnings.extend(fill_warnings)

    # Sort shifts by start time, then employee name
    shifts.sort(key=lambda s: (s["start"], s["employee"]))

    if skip_reasons:
        warnings.append(f"Skipped {len(skip_reasons)} employee(s): " +
                        "; ".join(skip_reasons))

    result = (shifts, unassigned, warnings)
    _cache_shifts(lob, date_obj, employee_ids, result)
    return result


def _cache_shifts(lob, date_obj, employee_ids, result):
    """Store result in Flask g for same-request reuse."""
    if employee_ids:
        return
    try:
        from flask import g
        if not hasattr(g, '_shift_cache'):
            g._shift_cache = {}
        g._shift_cache[f"shifts_{lob}_{date_obj}"] = result
    except RuntimeError:
        pass


def _apply_fill_in_rules(lob, date_obj, shifts, employees, avail_map):
    """
    After the main assignment pass, check each shift category that has
    FillInRule entries (e.g. "closing"). If no scheduled shift matches a
    template in that category for this day, schedule the highest-priority
    available fill-in employee on that template. Mutates `shifts`.
    Returns a list of warning strings describing fill-ins made.
    """
    notes = []
    try:
        from app.models import FillInRule, ShiftTemplate, PlanningUnit, db
    except Exception:
        return notes

    try:
        rules = FillInRule.query.filter_by(is_active=True).order_by(FillInRule.priority).all()
        if not rules:
            return notes

        pu = _org_pu().filter(db.func.lower(PlanningUnit.name) == lob.lower()).first()
        pu_id = pu.id if pu else None
        templates = ShiftTemplate.query.filter_by(is_active=True).all()
        day_name = ["weekday"] * 5 + ["saturday", "sunday"]
        day_name = day_name[date_obj.weekday()]

        rules_by_cat = {}
        for r in rules:
            # LOB-specific rules only apply to their LOB
            if r.planning_unit_id and pu_id and r.planning_unit_id != pu_id:
                continue
            rules_by_cat.setdefault(r.shift_category, []).append(r)

        scheduled_ids = {str(s["employee_id"]) for s in shifts}
        lob_emp_ids = {str(e.get("employee_id", "")) for e in employees}

        for cat, cat_rules in rules_by_cat.items():
            cat_templates = [t for t in templates
                             if (t.shift_category or "any") == cat
                             and (t.day_type or "any") in ("any", day_name)
                             and (not t.planning_unit_id or t.planning_unit_id == pu_id)]
            if not cat_templates:
                continue  # category doesn't operate today

            covered = any(
                s["start"] == t.start_time and s["end"] == t.end_time
                for s in shifts for t in cat_templates
            )
            if covered:
                continue

            for rule in cat_rules:
                emp = rule.employee
                if not emp or str(emp.status or "Active").lower() not in ("active", ""):
                    continue
                ext_id = str(emp.employee_id)
                if ext_id in scheduled_ids or ext_id not in lob_emp_ids:
                    continue
                avail = _get_availability(emp.full_name, date_obj, avail_map, employee_ext_id=ext_id)
                if not avail["available"]:
                    continue

                tmpl = rule.fallback_template if rule.fallback_template else cat_templates[0]
                s_min = _time_to_minutes(tmpl.start_time)
                e_min = _time_to_minutes(tmpl.end_time)
                if avail.get("shift_start"):
                    s_min = _time_to_minutes(avail["shift_start"])
                if avail.get("shift_end"):
                    e_min = _time_to_minutes(avail["shift_end"])
                if avail.get("latest_end"):
                    e_min = min(e_min, _time_to_minutes(avail["latest_end"]))
                if e_min <= s_min:
                    continue
                stype = "half" if avail["day_type"] == "half" else (tmpl.shift_type or "full")
                shifts.append({
                    "employee": emp.full_name,
                    "employee_id": ext_id,
                    "start": _minutes_to_time(s_min),
                    "end": _minutes_to_time(e_min),
                    "hours": round((e_min - s_min) / 60, 1),
                    "type": stype,
                    "status": "scheduled",
                    "team_lead": emp.team_lead or "",
                    "segments": _generate_segments(_minutes_to_time(s_min), _minutes_to_time(e_min),
                                                   stype, stagger_index=len(shifts),
                                                   total_employees=len(shifts) + 1,
                                                   planning_unit_id=getattr(emp, 'planning_unit_id', None)),
                    "fill_in": True,
                })
                scheduled_ids.add(ext_id)
                notes.append(f"Fill-in: {emp.full_name} covers {cat} ({tmpl.name})")
                break
    except Exception as e:
        log.warning(f"Fill-in rules error: {e}")
    return notes


# ═════════════════════════════════════════════════════════════
# COVERAGE ANALYSIS
# ═════════════════════════════════════════════════════════════

def analyze_coverage(lob, date_obj, shifts, sheet=None):
    """
    Compare scheduled headcount vs. requirements per interval.

    Returns list of:
      {time, required, scheduled, gap, coverage_pct}
    where gap = scheduled - required (negative = understaffed).
    """
    requirements = _get_requirements_for_date(lob, date_obj, sheet)

    # Build scheduled count per interval (with optional proficiency weighting)
    # Non-productive segments (break, lunch, coaching, etc.) reduce the
    # available headcount during those intervals.
    # Attendance events (absence, late, early leave) also affect coverage.
    scheduled_map = defaultdict(float)

    # Load attendance events and actual clock times for this date
    _attendance_map = {}  # employee_id → list of events
    _clock_map = {}       # employee_id → {clock_in_min, clock_out_min}
    try:
        from app.models import AttendanceEvent, AdherenceException, TimeClock
        events = AttendanceEvent.query.filter_by(event_date=date_obj).all()
        for ev in events:
            eid = ev.employee_id
            exc = ev.adherence_exception
            if exc:
                _attendance_map.setdefault(eid, []).append({
                    "category": exc.category,
                    "code": exc.code,
                })
        # Load actual clock-in/out times for precise interval calculation
        from app.models import org_scope_by_employee
        punches = org_scope_by_employee(TimeClock.query, TimeClock).filter_by(date=date_obj).all()
        for p in punches:
            if p.clock_in:
                from app.constants import to_local
                ci_local = to_local(p.clock_in)
                ci_min = ci_local.hour * 60 + ci_local.minute
                co_min = None
                if p.clock_out:
                    co_local = to_local(p.clock_out)
                    co_min = co_local.hour * 60 + co_local.minute
                _clock_map[p.employee_id] = {"clock_in_min": ci_min, "clock_out_min": co_min}
    except Exception as e:
        log.debug(f"Attendance/clock lookup for coverage: {e}")

    # Cache which segment types are non-productive
    _nonprod_cache = {}
    def _is_nonproductive(seg_type):
        if seg_type not in _nonprod_cache:
            try:
                from app.models import SegmentCode
                sc = SegmentCode.query.filter_by(code=seg_type).first()
                _nonprod_cache[seg_type] = (sc and not sc.is_productive) if sc else (
                    seg_type in ("break", "lunch", "ooq_break", "ooq_lunch",
                                 "ooq_coaching", "ooq_training", "ooq_meeting",
                                 "ooq_project", "ooq_one_on_one"))
            except Exception:
                _nonprod_cache[seg_type] = seg_type.startswith("ooq_") or seg_type in ("break", "lunch")
        return _nonprod_cache[seg_type]

    for shift in shifts:
        s_min = _time_to_minutes(shift["start"])
        e_min = _time_to_minutes(shift["end"])
        weight = shift.get("effectiveness", 1.0)

        # Check attendance events for this employee
        emp_id = shift.get("employee_id")
        if emp_id and (_attendance_map or _clock_map):
            # Resolve DB id if we have an external employee_id
            db_id = _resolve_employee_db_id(emp_id) if not isinstance(emp_id, int) else emp_id
            emp_events = _attendance_map.get(db_id, [])
            clock = _clock_map.get(db_id)
            # Absence = skip this shift entirely (employee is not here)
            if any(ev["category"] == "absence" for ev in emp_events):
                continue
            # Late = use actual clock-in time if available, otherwise
            # fall back to the interval the attendance was coded for
            if any(ev["category"] == "late" for ev in emp_events):
                if clock and clock["clock_in_min"] > s_min:
                    # Actual clock-in is after shift start — only the
                    # missed intervals are uncovered (precise to interval)
                    s_min = clock["clock_in_min"]
                else:
                    # No clock data — fall back to one interval (30 min)
                    s_min = min(s_min + DEFAULT_INTERVAL_MINS, e_min)
            # Early out = use actual clock-out time if available
            if any(ev["category"] == "early_out" for ev in emp_events):
                if clock and clock["clock_out_min"] is not None and clock["clock_out_min"] < e_min:
                    e_min = clock["clock_out_min"]
                else:
                    e_min = max(e_min - DEFAULT_INTERVAL_MINS, s_min)

        # Build set of intervals where this employee is in a non-productive segment
        nonprod_intervals = set()
        for seg in shift.get("segments", []):
            if _is_nonproductive(seg.get("type", "")):
                seg_start = _time_to_minutes(seg.get("start", ""))
                seg_end = _time_to_minutes(seg.get("end", ""))
                if seg_start is not None and seg_end is not None and seg_end > seg_start:
                    for m in range(seg_start, seg_end, DEFAULT_INTERVAL_MINS):
                        nonprod_intervals.add(m)

        if e_min <= s_min:
            # Overnight shift
            for m in range(s_min, 1440, DEFAULT_INTERVAL_MINS):
                if m not in nonprod_intervals:
                    scheduled_map[_minutes_to_time(m)] += weight
            for m in range(0, e_min, DEFAULT_INTERVAL_MINS):
                if m not in nonprod_intervals:
                    scheduled_map[_minutes_to_time(m)] += weight
        else:
            for m in range(s_min, e_min, DEFAULT_INTERVAL_MINS):
                if m not in nonprod_intervals:
                    scheduled_map[_minutes_to_time(m)] += weight

    coverage = []
    if requirements:
        # Compare scheduled vs required
        for r in requirements:
            t_raw = r["time"]
            # Normalize to HH:MM — requirements may return "YYYY-MM-DD HH:MM"
            t = t_raw[11:16] if len(t_raw) > 5 else t_raw
            req = r["agents_required"]
            sched = scheduled_map.get(t, 0)
            gap = sched - req
            pct = round((sched / req) * 100, 1) if req > 0 else (100.0 if sched > 0 else 0)
            coverage.append({
                "time": t,
                "required": round(req, 1),
                "scheduled": sched,
                "gap": round(gap, 1),
                "coverage_pct": pct,
            })
    elif scheduled_map:
        # No requirements data — show scheduled headcount only
        for t in sorted(scheduled_map.keys()):
            sched = scheduled_map[t]
            coverage.append({
                "time": t,
                "required": 0,
                "scheduled": sched,
                "gap": sched,
                "coverage_pct": 100.0,
            })

    return coverage


def coverage_summary(coverage_intervals):
    """
    Summarize a day's coverage into headline stats.
    Returns dict with: avg_coverage_pct, peak_required, peak_gap,
                        understaffed_intervals, total_intervals
    """
    if not coverage_intervals:
        return {
            "avg_coverage_pct": 0,
            "peak_required": 0,
            "peak_gap": 0,
            "understaffed_intervals": 0,
            "total_intervals": 0,
        }

    total = len(coverage_intervals)
    understaffed = sum(1 for c in coverage_intervals if c["gap"] < 0)
    peak_req = max(c["required"] for c in coverage_intervals)
    peak_gap = min(c["gap"] for c in coverage_intervals)  # most negative
    avg_pct = sum(c["coverage_pct"] for c in coverage_intervals) / total

    return {
        "avg_coverage_pct": round(avg_pct, 1),
        "peak_required": round(peak_req, 1),
        "peak_gap": round(peak_gap, 1),
        "understaffed_intervals": understaffed,
        "total_intervals": total,
    }


# ═════════════════════════════════════════════════════════════
# MULTI-DAY AGGREGATION
# ═════════════════════════════════════════════════════════════

def generate_schedule_range(lob, start_date, end_date, shift_length_hrs=None, sheet=None, employee_ids=None, shift_sequence_id=None):
    """
    Generate shifts and coverage for a date range.
    Returns {
        days: [{date, shifts, unassigned, coverage, summary, warnings}],
        totals: {total_shifts, total_hours, avg_coverage, ...}
    }
    """
    if shift_length_hrs is None:
        shift_length_hrs = DEFAULT_SHIFT_LENGTH_HRS

    days = []
    d = start_date
    total_shifts = 0
    total_hours = 0.0
    total_coverage_sum = 0.0
    total_days_with_coverage = 0
    all_employees_seen = set()
    all_scheduled = set()

    _temp_id_counter = 0
    while d <= end_date:
        shifts, unassigned, warnings = generate_shifts(
            lob, d, shift_length_hrs, sheet, employee_ids,
            shift_sequence_id=shift_sequence_id)
        # Assign temporary IDs so the UI can reference unsaved shifts
        for s in shifts:
            if "id" not in s:
                _temp_id_counter += 1
                s["id"] = f"tmp_{_temp_id_counter}"
        for s in shifts:
            all_scheduled.add(s["employee"])
        for u in unassigned:
            all_employees_seen.add(u)
        for s in shifts:
            all_employees_seen.add(s["employee"])
        coverage = analyze_coverage(lob, d, shifts, sheet)
        summary = coverage_summary(coverage)

        total_shifts += len(shifts)
        total_hours += sum(s["hours"] for s in shifts)
        if summary["total_intervals"] > 0:
            total_coverage_sum += summary["avg_coverage_pct"]
            total_days_with_coverage += 1

        # Check if this date is a special day (holiday, half-day, etc.)
        special_info = _get_special_day_for_date(lob, d)
        is_holiday = special_info is not None and special_info["day_type"] in ("holiday", "half_day")

        days.append({
            "date": d.strftime("%Y-%m-%d"),
            "date_label": d.strftime("%a %b %d"),
            "day_of_week": DAYS_OF_WEEK[d.weekday()],
            "is_holiday": is_holiday,
            "special_day": special_info["name"] if special_info else None,
            "volume_factor": special_info["volume_factor"] if special_info else 1.0,
            "shifts": shifts,
            "unassigned": unassigned,
            "coverage": coverage,
            "summary": summary,
            "warnings": warnings,
        })
        d += datetime.timedelta(days=1)

    avg_coverage = (round(total_coverage_sum / total_days_with_coverage, 1)
                    if total_days_with_coverage > 0 else 0)

    never_scheduled = all_employees_seen - all_scheduled
    global_warnings = []
    if never_scheduled:
        global_warnings.append(
            f"{len(never_scheduled)} employee(s) were never scheduled across "
            f"the entire range: {', '.join(sorted(never_scheduled))}. "
            "Check their PTO, accommodations, and availability settings."
        )

    result = {
        "lob": lob,
        "start_date": start_date.strftime("%Y-%m-%d"),
        "end_date": end_date.strftime("%Y-%m-%d"),
        "days": days,
        "totals": {
            "total_shifts": total_shifts,
            "total_hours": round(total_hours, 1),
            "total_days": len(days),
            "avg_coverage_pct": avg_coverage,
        },
        "warnings": global_warnings,
    }

    # Add schedule scoring
    result["score"] = score_schedule(days, lob)

    # Add multi-skill demand breakdown if applicable
    try:
        skill_reqs = get_multi_skill_requirements(lob, start_date, sheet)
        if len(skill_reqs) > 1:  # Only include if there's an actual multi-skill split
            result["skill_demand"] = {
                sg: [{"time": r["time"], "required": r["agents_required"]} for r in intervals]
                for sg, intervals in skill_reqs.items()
            }
    except Exception as e:
        log.warning(f"Multi-skill demand summary error: {e}")

    return result


def get_available_lobs(sheet=None):
    """Return sorted list of distinct LOB names.

    Delegates to PlanningUnit.get_available_lob_names() — the single
    canonical source.  The *sheet* parameter is kept for API compat
    but is no longer used.
    """
    try:
        from app.models import PlanningUnit
        return PlanningUnit.get_available_lob_names()
    except Exception:
        return []
