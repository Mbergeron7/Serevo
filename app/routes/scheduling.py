"""
routes/scheduling.py — Scheduling blueprint
=============================================
Schedule generation, shift assignments, coverage analysis,
and full CRUD for persistent schedules with shift segments.
"""

import io
import csv
import logging
import datetime
import threading
import uuid

from collections import defaultdict
from flask import (Blueprint, render_template, request, jsonify,
                   Response)
from app.auth import login_required, admin_required, supervisor_required, get_current_user
from app.models import db, Schedule, ShiftSegment, Employee, SegmentCode, PlanningUnit, org_scope_emp, org_scope_pu, org_scope_schedule, org_scope, org_get
from app.constants import LOB_ALL_LABEL

log = logging.getLogger("serevo.scheduling")

scheduling_bp = Blueprint("scheduling", __name__, url_prefix="/scheduling")

# ── In-memory job store for async schedule generation ──────
_schedule_jobs = {}  # job_id -> {status, result, error, started_at}
_jobs_lock = threading.Lock()



from app.routes._utils import get_sheet as _get_sheet


def _parse_time(t):
    """Parse 'HH:MM' string to a datetime.time object."""
    if not t:
        return None
    parts = t.strip().split(":")
    return datetime.time(int(parts[0]), int(parts[1]))


def _time_diff_hours(start, end):
    """Calculate hours between two time objects (handles overnight shifts)."""
    s = start.hour * 60 + start.minute
    e = end.hour * 60 + end.minute
    diff = e - s
    if diff <= 0:
        diff += 24 * 60  # overnight shift
    return round(diff / 60, 1)


def _query_schedules_for_lob(lob, start_date, end_date):
    """Shared helper: query schedules for a LOB (or All LOBs) over a date range.
    Includes null-PU schedules for employees belonging to the PU."""
    from app.models import PlanningUnit, EmployeePlanningUnit
    from app.constants import LOB_ALL_LABEL

    lob_list = []
    if lob and lob != LOB_ALL_LABEL and lob.lower() != 'all':
        lob_list = [l.strip() for l in lob.split(",") if l.strip() and l.strip() != LOB_ALL_LABEL]

    if lob_list:
        pu_ids = []
        for lname in lob_list:
            pu = org_scope_pu().filter(
                db.func.lower(PlanningUnit.name) == lname.lower()
            ).first()
            if pu:
                pu_ids.append(pu.id)
        if not pu_ids:
            return []
        direct_emp_ids = {e.id for e in org_scope_emp().filter(
            Employee.planning_unit_id.in_(pu_ids), Employee.status == "Active"
        ).all()}
        assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
            EmployeePlanningUnit.planning_unit_id.in_(pu_ids),
        ).all()}
        emp_ids_in_pu = list(direct_emp_ids | assigned_emp_ids)
        return Schedule.query.filter(
            db.or_(
                Schedule.planning_unit_id.in_(pu_ids),
                db.and_(
                    Schedule.planning_unit_id.is_(None),
                    Schedule.employee_id.in_(emp_ids_in_pu) if emp_ids_in_pu else db.false(),
                ),
            ),
            Schedule.schedule_date >= start_date,
            Schedule.schedule_date <= end_date,
        ).order_by(Schedule.schedule_date, Schedule.shift_start).all()
    else:
        # All LOBs
        return org_scope_schedule().filter(
            Schedule.schedule_date >= start_date,
            Schedule.schedule_date <= end_date,
        ).order_by(Schedule.schedule_date, Schedule.shift_start).all()


# ── Main view ───────────────────────────────────────────────
@scheduling_bp.route("/")
@supervisor_required
def index():
    user = get_current_user()

    if user and user.get("is_demo"):
        from app.demo_data import DEMO_LOBS, get_demo_selections, get_demo_skills_config, get_demo_shift_sequences, get_demo_customization
        lobs = list(DEMO_LOBS)
        selections = get_demo_selections()
        skills = get_demo_skills_config()
        shift_sequences = get_demo_shift_sequences().get("items", [])
        segment_codes = get_demo_customization().get("segments", [])
    else:
        from app.scheduling.engine import get_available_lobs
        from app.models import Selection, SkillGroup, ShiftSequence, SegmentCode
        # Auto-sync planning unit assignments → schedule records
        try:
            from app.routes.people import _sync_planning_units
            n = _sync_planning_units()
            if n:
                db.session.commit()
        except Exception:
            log.debug("planning-unit sync skipped", exc_info=True)
        sheet = _get_sheet()
        lobs = get_available_lobs(sheet)
        try:
            selections = [{"id": s.id, "name": s.name} for s in org_scope(Selection.query, Selection).filter_by(is_active=True).order_by(Selection.name).all()]
        except Exception:
            log.warning("Failed to load selections", exc_info=True)
            selections = []
        try:
            skills = [{"id": s.id, "name": s.name} for s in org_scope(SkillGroup.query, SkillGroup).filter_by(is_active=True).order_by(SkillGroup.name).all()]
        except Exception:
            log.warning("Failed to load skills", exc_info=True)
            skills = []
        try:
            shift_sequences = [{"id": s.id, "name": s.name} for s in org_scope(ShiftSequence.query, ShiftSequence).filter_by(is_active=True).order_by(ShiftSequence.name).all()]
        except Exception:
            log.warning("Failed to load shift sequences", exc_info=True)
            shift_sequences = []
        try:
            segment_codes = [s.to_dict() for s in org_scope(SegmentCode.query, SegmentCode).filter_by(is_active=True).order_by(SegmentCode.sort_order, SegmentCode.label).all()]
        except Exception:
            log.warning("Failed to load segment codes", exc_info=True)
            segment_codes = []

    archived_lobs = []
    if not (user and user.get("is_demo")):
        try:
            from app.models import PlanningUnit
            archived_lobs = PlanningUnit.get_archived_lob_names()
        except Exception:
            pass

    return render_template("scheduling/index.html",
        user=user,
        lobs=lobs,
        archived_lobs=archived_lobs,
        selections=selections,
        skills=skills,
        shift_sequences=shift_sequences,
        segment_codes=segment_codes,
    )



# ── Cascading filter options (API) ─────────────────────────
@scheduling_bp.route("/filter-options", methods=["POST"])
@supervisor_required
def filter_options():
    """Return selections, skills, and shift sequences filtered by LOB.
    When a LOB is selected, only return items linked to employees in that LOB.
    When no LOB is selected, return all active items."""
    try:
        payload = request.get_json(silent=True) or {}
        lob = (payload.get("lob") or "").strip()
        if lob == LOB_ALL_LABEL:
            lob = ""

        user = get_current_user()
        if user and user.get("is_demo"):
            # Demo mode: return everything (no filtering)
            from app.demo_data import get_demo_selections, get_demo_skills_config, get_demo_shift_sequences
            return jsonify({
                "success": True,
                "selections": get_demo_selections(),
                "skills": get_demo_skills_config(),
                "shift_sequences": get_demo_shift_sequences().get("items", []),
            })

        from app.models import (PlanningUnit, Employee, Selection, SelectionMember,
                                SkillGroup, SkillMapping, ShiftSequence, EmployeeShiftSequence)

        # Support comma-separated multi-LOB
        lob_list = [l.strip() for l in lob.split(",") if l.strip()] if lob else []
        if not lob_list:
            # No LOB filter — return all active items
            selections = [{"id": s.id, "name": s.name} for s in org_scope(Selection.query, Selection).filter_by(is_active=True).order_by(Selection.name).all()]
            skills = [{"id": s.id, "name": s.name} for s in org_scope(SkillGroup.query, SkillGroup).filter_by(is_active=True).order_by(SkillGroup.name).all()]
            shift_sequences = [{"id": s.id, "name": s.name} for s in org_scope(ShiftSequence.query, ShiftSequence).filter_by(is_active=True).order_by(ShiftSequence.name).all()]
        else:
            # Find PUs for selected LOBs
            pu_ids = []
            for lname in lob_list:
                pu = org_scope_pu().filter(db.func.lower(PlanningUnit.name) == lname.lower()).first()
                if pu:
                    pu_ids.append(pu.id)
                    if pu.is_multi_activity:
                        pu_ids += [c.id for c in (pu.children or [])]
            if not pu_ids:
                return jsonify({"success": True, "selections": [], "skills": [], "shift_sequences": []})

            # Get employee IDs in these LOBs
            emp_ids = [e.id for e in org_scope_emp().filter(
                Employee.planning_unit_id.in_(pu_ids),
                Employee.status.notin_(["Inactive", "Terminated", "Deleted"]),
            ).all()]

            # All active items (fallback when no employee relationships exist)
            all_selections = [{"id": s.id, "name": s.name} for s in org_scope(Selection.query, Selection).filter_by(is_active=True).order_by(Selection.name).all()]
            all_skills = [{"id": s.id, "name": s.name} for s in org_scope(SkillGroup.query, SkillGroup).filter_by(is_active=True).order_by(SkillGroup.name).all()]
            all_shift_seqs = [{"id": s.id, "name": s.name} for s in org_scope(ShiftSequence.query, ShiftSequence).filter_by(is_active=True).order_by(ShiftSequence.name).all()]

            if not emp_ids:
                return jsonify({"success": True, "selections": all_selections, "skills": all_skills, "shift_sequences": all_shift_seqs})

            # Selections: filter by LOB employees, fall back to all if no memberships exist
            sel_ids = db.session.query(SelectionMember.selection_id).filter(
                SelectionMember.employee_id.in_(emp_ids)
            ).distinct().all()
            sel_ids = [r[0] for r in sel_ids]
            if sel_ids:
                selections = [{"id": s.id, "name": s.name} for s in
                              Selection.query.filter(Selection.id.in_(sel_ids), Selection.is_active == True).order_by(Selection.name).all()]
            else:
                # No membership records — check if ANY memberships exist at all
                any_members = db.session.query(SelectionMember.id).limit(1).first()
                selections = all_selections if not any_members else []

            # Skills: filter by LOB employees, fall back to all if no mappings exist
            sk_ids = db.session.query(SkillMapping.skill_group_id).filter(
                SkillMapping.employee_id.in_(emp_ids), SkillMapping.is_active == True
            ).distinct().all()
            sk_ids = [r[0] for r in sk_ids]
            if sk_ids:
                skills = [{"id": s.id, "name": s.name} for s in
                          org_scope(SkillGroup.query, SkillGroup).filter(SkillGroup.id.in_(sk_ids), SkillGroup.is_active == True).order_by(SkillGroup.name).all()]
            else:
                any_mappings = db.session.query(SkillMapping.id).limit(1).first()
                skills = all_skills if not any_mappings else []

            # Shift sequences: filter by LOB employees, fall back to all if no assignments exist
            ss_ids = db.session.query(EmployeeShiftSequence.shift_sequence_id).filter(
                EmployeeShiftSequence.employee_id.in_(emp_ids)
            ).distinct().all()
            ss_ids = [r[0] for r in ss_ids]
            if ss_ids:
                shift_sequences = [{"id": s.id, "name": s.name} for s in
                                   org_scope(ShiftSequence.query, ShiftSequence).filter(ShiftSequence.id.in_(ss_ids), ShiftSequence.is_active == True).order_by(ShiftSequence.name).all()]
            else:
                any_ss = db.session.query(EmployeeShiftSequence.id).limit(1).first()
                shift_sequences = all_shift_seqs if not any_ss else []

        return jsonify({
            "success": True,
            "selections": selections,
            "skills": skills,
            "shift_sequences": shift_sequences,
        })
    except Exception as e:
        log.exception("filter-options error")
        return jsonify({"success": False, "error": str(e)})


# ── Generate schedule (API) ─────────────────────────────────
@scheduling_bp.route("/generate", methods=["POST"])
@supervisor_required
def generate():
    """
    Generate shifts + coverage for a LOB and date range.
    POST JSON: {lob, start_date, end_date, shift_length_hrs?}
    Returns JSON with days[], each containing shifts, coverage, summary.
    """
    from app.scheduling.engine import generate_schedule_range

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        if lob == LOB_ALL_LABEL:
            lob = ""
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")
        shift_hrs = float(payload.get("shift_length_hrs", 8))

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})
        if not start_str or not end_str:
            return jsonify({"success": False, "error": "Start and end dates are required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        if end_date < start_date:
            return jsonify({"success": False, "error": "End date must be after start date"})
        if (end_date - start_date).days > 366:
            return jsonify({"success": False, "error": "Date range cannot exceed one year"})

        user = get_current_user()
        emp_ids = payload.get("employee_ids") or None  # list or None
        ss_id = payload.get("shift_sequence_id") or None
        if ss_id:
            try:
                ss_id = int(ss_id)
            except (TypeError, ValueError):
                ss_id = None

        # Demo mode runs synchronously (fast, no DB)
        if user and user.get("is_demo"):
            result = _generate_demo_schedule(lob, start_date, end_date, emp_ids)
            result["success"] = True
            return jsonify(result)

        # Live mode: run in background thread to avoid Render worker timeout
        mode = (payload.get("mode") or "overwrite").strip().lower()
        job_id = str(uuid.uuid4())[:12]

        with _jobs_lock:
            # Clean up old jobs (keep last 20)
            if len(_schedule_jobs) > 20:
                oldest = sorted(_schedule_jobs.keys(),
                                key=lambda k: _schedule_jobs[k].get("started_at", ""))
                for old_key in oldest[:len(oldest) - 10]:
                    _schedule_jobs.pop(old_key, None)
            _schedule_jobs[job_id] = {
                "status": "running",
                "result": None,
                "error": None,
                "started_at": datetime.datetime.utcnow().isoformat(),
            }

        from flask import current_app
        app = current_app._get_current_object()

        def _bg_generate():
            with app.app_context():
                try:
                    result = _do_generate(lob, start_date, end_date,
                                          shift_hrs, emp_ids, mode,
                                          shift_sequence_id=ss_id)
                    result["success"] = True
                    with _jobs_lock:
                        _schedule_jobs[job_id]["status"] = "done"
                        _schedule_jobs[job_id]["result"] = result
                except Exception as e:
                    log.exception("Background schedule generation failed")
                    with _jobs_lock:
                        _schedule_jobs[job_id]["status"] = "error"
                        _schedule_jobs[job_id]["error"] = str(e)

        t = threading.Thread(target=_bg_generate, daemon=True)
        t.start()

        return jsonify({"success": True, "poll": True, "job_id": job_id,
                        "message": "Schedule generation started…"})

    except Exception as e:
        log.error(f"Schedule generation error: {e}")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/generate/status", methods=["GET"])
@supervisor_required
def generate_status():
    """Poll for async schedule generation results."""
    job_id = request.args.get("job_id", "")
    if not job_id:
        return jsonify({"success": False, "error": "Missing job_id"})

    with _jobs_lock:
        job = _schedule_jobs.get(job_id)

    if not job:
        return jsonify({"success": False, "error": "Job not found"})

    if job["status"] == "running":
        return jsonify({"success": True, "status": "running"})
    elif job["status"] == "error":
        # Clean up
        with _jobs_lock:
            _schedule_jobs.pop(job_id, None)
        return jsonify({"success": False, "error": job["error"]})
    else:
        # Done — return the full result and clean up
        result = job["result"]
        with _jobs_lock:
            _schedule_jobs.pop(job_id, None)
        return jsonify(result)


def _generate_demo_schedule(lob, start_date, end_date, emp_ids):
    """Generate schedule for demo users (synchronous, fast)."""
    from app.demo_data import plan_demo_day, get_demo_requirements
    days = []
    d = start_date
    total_shifts = 0
    total_hours = 0.0
    cov_sum, cov_days = 0.0, 0
    never = {}
    demo_emp_filter = set(str(e) for e in emp_ids) if emp_ids else None
    while d <= end_date:
        all_scheds, warnings = plan_demo_day(d, lob)
        if demo_emp_filter:
            all_scheds = [s for s in all_scheds
                          if str(s.get("employee_id", "")) in demo_emp_filter]
        shifts_out = [s for s in all_scheds if s["status"] == "scheduled"]
        unassigned = [s["employee"] for s in all_scheds if s["status"] != "scheduled"]
        for s in all_scheds:
            never.setdefault(s["employee"], True)
            if s["status"] == "scheduled":
                never[s["employee"]] = False
        reqs, _ = get_demo_requirements(lob, d)
        coverage = []
        for r in reqs:
            t = r["time"][11:16]
            tm = int(t[:2]) * 60 + int(t[3:])
            sched = sum(1 for s in shifts_out
                        if (int(s["start"][:2]) * 60 + int(s["start"][3:])) <= tm <
                           (int(s["end"][:2]) * 60 + int(s["end"][3:])))
            req = r["agents_required"]
            coverage.append({"time": t, "required": req, "scheduled": sched,
                             "gap": sched - req,
                             "coverage_pct": round(sched / req * 100, 1) if req else (100.0 if sched else 0)})
        understaffed = sum(1 for c in coverage if c["gap"] < 0)
        avg_pct = round(sum(c["coverage_pct"] for c in coverage) / len(coverage), 1) if coverage else 0
        summary = {"avg_coverage_pct": avg_pct,
                   "peak_required": max((c["required"] for c in coverage), default=0),
                   "peak_gap": min((c["gap"] for c in coverage), default=0),
                   "understaffed_intervals": understaffed, "total_intervals": len(coverage)}
        day_hours = sum(s.get("hours", 0) for s in shifts_out)
        total_shifts += len(shifts_out)
        total_hours += day_hours
        if coverage:
            cov_sum += avg_pct; cov_days += 1
        days.append({
            "date": d.isoformat(),
            "date_label": d.strftime("%a %b %d"),
            "day_of_week": d.strftime("%a"),
            "shifts": shifts_out, "unassigned": unassigned,
            "coverage": coverage, "summary": summary, "warnings": warnings,
        })
        d += datetime.timedelta(days=1)
    global_warnings = []
    never_names = sorted(n for n, v in never.items() if v)
    if never_names:
        global_warnings.append(
            f"{len(never_names)} employee(s) were never scheduled across the entire range: "
            + ", ".join(never_names) + ". Check their PTO, accommodations, and availability settings.")
    return {
        "lob": lob, "start_date": start_date.isoformat(), "end_date": end_date.isoformat(),
        "days": days,
        "totals": {"total_shifts": total_shifts, "total_hours": round(total_hours, 1),
                   "total_days": len(days),
                   "avg_coverage_pct": round(cov_sum / cov_days, 1) if cov_days else 0},
        "warnings": global_warnings,
    }


def _do_generate(lob, start_date, end_date, shift_hrs, emp_ids, mode, shift_sequence_id=None):
    """Run schedule generation (called from background thread)."""
    from app.scheduling.engine import generate_schedule_range

    sheet = _get_sheet()

    existing_by_day = {}
    if mode == "fill":
        from app.models import PlanningUnit, EmployeePlanningUnit
        pu = org_scope_pu().filter(
            db.func.lower(PlanningUnit.name) == lob.lower()
        ).first()
        if pu:
            direct_emp_ids = {e.id for e in org_scope_emp().filter(
                Employee.planning_unit_id == pu.id, Employee.status == "Active"
            ).all()}
            assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
                EmployeePlanningUnit.planning_unit_id == pu.id,
            ).all()}
            emp_ids_in_pu = list(direct_emp_ids | assigned_emp_ids)
            saved = Schedule.query.filter(
                db.or_(
                    Schedule.planning_unit_id == pu.id,
                    db.and_(
                        Schedule.planning_unit_id.is_(None),
                        Schedule.employee_id.in_(emp_ids_in_pu) if emp_ids_in_pu else db.false(),
                    ),
                ),
                Schedule.schedule_date >= start_date,
                Schedule.schedule_date <= end_date,
            ).all()
            for s in saved:
                existing_by_day.setdefault(s.schedule_date, []).append(s.to_dict())

    if not existing_by_day:
        return generate_schedule_range(lob, start_date, end_date, shift_hrs, sheet, emp_ids, shift_sequence_id=shift_sequence_id)

    # Generate day by day, excluding employees who already have a saved shift
    from app.scheduling.engine import generate_shifts, analyze_coverage, coverage_summary, DAYS_OF_WEEK
    from app.people.manager import get_employees
    all_emps, _ = get_employees(sheet)
    lob_ids = [str(e.get("Employee ID", "")) for e in all_emps
               if (e.get("Latest Skill Name") or "").strip().lower() == lob.lower()]
    if emp_ids:
        lob_ids = [i for i in lob_ids if i in {str(x) for x in emp_ids}]

    days, total_shifts, total_hours, cov_sum, cov_days = [], 0, 0.0, 0.0, 0
    d = start_date
    while d <= end_date:
        kept = existing_by_day.get(d, [])
        kept_ids = {str(k["employee_id"]) for k in kept}
        todo = [i for i in lob_ids if i not in kept_ids]
        new_shifts, unassigned, warnings = ([], [], [])
        if todo:
            new_shifts, unassigned, warnings = generate_shifts(lob, d, shift_hrs, sheet, todo, shift_sequence_id=shift_sequence_id)
        for k in kept:
            k["saved"] = True
        shifts = kept + new_shifts
        shifts.sort(key=lambda s: (s["start"], s["employee"]))
        coverage = analyze_coverage(lob, d, shifts, sheet)
        summary = coverage_summary(coverage)
        total_shifts += len(shifts)
        total_hours += sum(float(s.get("hours") or 0) for s in shifts)
        if summary["total_intervals"] > 0:
            cov_sum += summary["avg_coverage_pct"]; cov_days += 1
        if kept:
            warnings.insert(0, f"Kept {len(kept)} saved shift(s)")
        days.append({
            "date": d.strftime("%Y-%m-%d"),
            "date_label": d.strftime("%a %b %d"),
            "day_of_week": DAYS_OF_WEEK[d.weekday()],
            "shifts": shifts, "unassigned": unassigned,
            "coverage": coverage, "summary": summary, "warnings": warnings,
        })
        d += datetime.timedelta(days=1)
    return {
        "lob": lob, "start_date": start_date.isoformat(), "end_date": end_date.isoformat(),
        "days": days,
        "totals": {"total_shifts": total_shifts, "total_hours": round(total_hours, 1),
                   "total_days": len(days),
                   "avg_coverage_pct": round(cov_sum / cov_days, 1) if cov_days else 0},
        "warnings": [],
    }



# ── Coverage data (API) ────────────────────────────────────
@scheduling_bp.route("/coverage", methods=["POST"])
@supervisor_required
def coverage():
    """
    Get coverage analysis for a single date.
    POST JSON: {lob, date, shifts: [{start, end}, ...]}
    """
    from app.scheduling.engine import analyze_coverage, coverage_summary

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        date_str = payload.get("date", "")
        shifts = payload.get("shifts", [])

        if not lob or not date_str:
            return jsonify({"success": False, "error": "LOB and date are required"})

        date_obj = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            from app.demo_data import get_demo_requirements
            reqs, _ = get_demo_requirements(lob, date_obj)
            cov = []
            for r in reqs:
                t = r["time"][11:16] if len(r["time"]) > 5 else r["time"]  # "YYYY-MM-DD HH:MM" → "HH:MM"
                t_min = int(t[:2]) * 60 + int(t[3:])
                scheduled = 0
                for s in shifts:
                    s_start = s.get("start", "")
                    s_end = s.get("end", "")
                    if s_start and s_end:
                        s_min = int(s_start[:2]) * 60 + int(s_start[3:])
                        e_min = int(s_end[:2]) * 60 + int(s_end[3:])
                        if s_min <= t_min < e_min:
                            # Check if employee is in a non-productive segment
                            in_nonprod = False
                            for seg in s.get("segments", []):
                                seg_type = seg.get("type", "")
                                if seg_type.startswith("ooq_") or seg_type in ("break", "lunch"):
                                    seg_s = seg.get("start", "")
                                    seg_e = seg.get("end", "")
                                    if seg_s and seg_e:
                                        seg_s_min = int(seg_s[:2]) * 60 + int(seg_s[3:])
                                        seg_e_min = int(seg_e[:2]) * 60 + int(seg_e[3:])
                                        if seg_s_min <= t_min < seg_e_min:
                                            in_nonprod = True
                                            break
                            if not in_nonprod:
                                scheduled += 1
                req = r["agents_required"]
                gap = scheduled - req
                pct = round(scheduled / req * 100, 1) if req > 0 else (100.0 if scheduled > 0 else 0)
                cov.append({
                    "time": t,
                    "required": req,
                    "scheduled": scheduled,
                    "gap": gap,
                    "coverage_pct": pct,
                })
            total_req = sum(c["required"] for c in cov)
            total_sched = sum(c["scheduled"] for c in cov)
            avg_pct = round(sum(c["coverage_pct"] for c in cov) / max(1, len(cov)), 1)
            summary = {
                "avg_coverage_pct": avg_pct,
                "peak_required": max((c["required"] for c in cov), default=0),
                "peak_gap": min((c["gap"] for c in cov), default=0),
                "understaffed_intervals": sum(1 for c in cov if c["gap"] < 0),
                "total_intervals": len(cov),
            }
        else:
            sheet = _get_sheet()
            cov = analyze_coverage(lob, date_obj, shifts, sheet)
            summary = coverage_summary(cov)

        # Include coverage target from LOB settings
        coverage_target = None
        try:
            from app.models import PlanningUnit, LOBSetting
            from app.data_source import normalize_lob
            lob_norm = normalize_lob(str(lob).strip())
            pu = org_scope_pu().filter_by(name=lob_norm).first()
            if pu and pu.lob_setting and pu.lob_setting.service_level_target:
                coverage_target = round(pu.lob_setting.service_level_target * 100, 1)
        except Exception:
            pass

        return jsonify({
            "success": True,
            "coverage": cov,
            "summary": summary,
            "coverage_target": coverage_target,
        })

    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


def _demo_forecast_demand(lob, start_date, end_date):
    """Generate realistic demo forecast-demand data with parent + child PUs."""
    import datetime as _dt, math, random
    random.seed(42)

    # Map LOB to child PU names — dynamically generate from LOB name
    children = [f"{lob} Combined", f"{lob} FR", f"{lob} EN"]

    def _make_intervals(date_obj, base_peak, split_ratio):
        """Generate 15-min intervals 8:00-20:00 with realistic call curve."""
        intervals = []
        for h in range(8, 20):
            for m in (0, 15, 30, 45):
                t_frac = (h - 8) / 12.0
                # Bell curve peaking at 10:30 and 14:00
                curve = (math.exp(-((t_frac - 0.21) ** 2) / 0.03) +
                         0.7 * math.exp(-((t_frac - 0.5) ** 2) / 0.04))
                # Day-of-week factor (Mon heavy, Fri/Sat light)
                dow = date_obj.weekday()
                dow_factor = [1.15, 1.05, 1.0, 0.95, 0.85, 0.5, 0.3][dow]
                agents = max(1, round(base_peak * curve * dow_factor * split_ratio *
                                      (1 + random.uniform(-0.08, 0.08))))
                intervals.append({
                    "time": f"{h:02d}:{m:02d}",
                    "offered": round(agents * 4.2 + random.uniform(-2, 2), 1),
                    "aht": round(280 + random.uniform(-20, 20), 1),
                    "agents_required": agents,
                    "scheduled": max(0, agents + random.randint(-2, 3)),
                })
        return intervals

    units = []
    current = start_date
    # Pre-build days for each unit
    combined_days, fr_days, en_days = [], [], []
    while current <= end_date:
        combined_days.append({"date": current.strftime("%Y-%m-%d"),
                              "intervals": _make_intervals(current, 18, 1.0)})
        fr_days.append({"date": current.strftime("%Y-%m-%d"),
                        "intervals": _make_intervals(current, 18, 0.35)})
        en_days.append({"date": current.strftime("%Y-%m-%d"),
                        "intervals": _make_intervals(current, 18, 0.65)})
        current += _dt.timedelta(days=1)

    units.append({"name": lob, "is_parent": True, "days": combined_days})
    if len(children) >= 1:
        units.append({"name": children[0], "is_parent": False, "days": combined_days})
    if len(children) >= 2:
        units.append({"name": children[1], "is_parent": False, "days": fr_days})
    if len(children) >= 3:
        units.append({"name": children[2], "is_parent": False, "days": en_days})

    return jsonify({"success": True, "units": units})


# ── Forecast demand heat map (API) ────────────────────────────
@scheduling_bp.route("/forecast-demand", methods=["POST"])
@supervisor_required
def forecast_demand():
    """Return interval-level forecast demand for a PU and its children over a date range.

    POST JSON: {lob, start_date, end_date}
    Returns: {success, units: [{name, days: [{date, intervals: [{time, offered, aht, agents_required}]}]}]}
    """
    from app.models import PlanningUnit, ForecastInterval, RequirementInterval, CallRoute, IntervalActual
    from app.data_source import normalize_lob
    from sqlalchemy import func as sa_func
    import datetime as _dt

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")

        if not lob or not start_str or not end_str:
            return jsonify({"success": False, "error": "lob, start_date, and end_date are required"})

        start_date = datetime.datetime.strptime(start_str[:10], "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str[:10], "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            return _demo_forecast_demand(lob, start_date, end_date)

        # Find the planning unit
        unit = org_scope_pu().filter(
            sa_func.lower(PlanningUnit.name) == lob.lower()
        ).first()
        if not unit:
            lob_normalized = normalize_lob(lob)
            unit = org_scope_pu().filter_by(name=lob_normalized).first()
        if not unit:
            return jsonify({"success": False, "error": f"No planning unit found for '{lob}'"})

        # Build list of units to display: the selected PU + children if it's a parent
        units_to_fetch = [unit]
        if unit.children:
            units_to_fetch.extend([c for c in unit.children if c.is_active])

        today = datetime.date.today() if hasattr(datetime, 'date') else _dt.date.today()
        results = []

        for pu in units_to_fetch:
            # Determine where actuals/forecasts live
            actuals_pu_id = pu.id
            route_id_filter = None
            fc_pu_id = pu.id

            if pu.parent_id:
                actuals_pu_id = pu.parent_id
                route_ids = [
                    cr.route_id for cr in
                    CallRoute.query.filter_by(planning_unit_id=pu.id, is_active=True).all()
                ]
                if route_ids:
                    route_id_filter = route_ids

            unit_days = []
            current = start_date
            while current <= end_date:
                day_start = _dt.datetime.combine(current, _dt.time.min)
                day_end = _dt.datetime.combine(current, _dt.time.max)

                # Get requirements
                reqs = RequirementInterval.query.filter(
                    RequirementInterval.planning_unit_id == pu.id,
                    RequirementInterval.timestamp >= day_start,
                    RequirementInterval.timestamp <= day_end,
                ).all()
                req_map = {}
                for r in reqs:
                    t = r.timestamp.strftime("%H:%M")
                    req_map[t] = r.agents_required

                # Get actuals + forecast (for today: actuals for past, forecast for rest)
                intervals = []
                # Always load forecasts for this PU
                fc_map = {}
                fcs = ForecastInterval.query.filter(
                    ForecastInterval.planning_unit_id == pu.id,
                    ForecastInterval.timestamp >= day_start,
                    ForecastInterval.timestamp <= day_end,
                ).all()
                for fc in fcs:
                    t = fc.timestamp.strftime("%H:%M")
                    fc_map[t] = {"offered": round(fc.offered or 0, 1), "aht": round(fc.aht or 0, 1)}

                # Load actuals for today and past days
                slot_data = {}
                if current <= today:
                    q = IntervalActual.query.filter(
                        IntervalActual.planning_unit_id == actuals_pu_id,
                        IntervalActual.timestamp >= day_start,
                        IntervalActual.timestamp <= day_end,
                    )
                    if route_id_filter:
                        q = q.filter(IntervalActual.route_id.in_(route_id_filter))
                    for row in q.all():
                        t = row.timestamp.strftime("%H:%M")
                        if t not in slot_data:
                            slot_data[t] = {"offered": 0, "aht_sum": 0, "aht_cnt": 0}
                        slot_data[t]["offered"] += row.offered or 0
                        aht_val = getattr(row, 'aht_secs', None) or 0
                        if aht_val > 0:
                            slot_data[t]["aht_sum"] += aht_val * (row.offered or 1)
                            slot_data[t]["aht_cnt"] += row.offered or 1

                # Merge: actuals where available, forecast for the rest
                all_times = sorted(set(list(fc_map.keys()) + list(slot_data.keys()) + list(req_map.keys())))
                for t in all_times:
                    if t in slot_data:
                        d = slot_data[t]
                        aht = round(d["aht_sum"] / d["aht_cnt"], 1) if d["aht_cnt"] > 0 else 0
                        intervals.append({
                            "time": t, "offered": round(d["offered"], 1),
                            "aht": aht, "agents_required": req_map.get(t, 0),
                        })
                    elif t in fc_map:
                        intervals.append({
                            "time": t, "offered": fc_map[t]["offered"],
                            "aht": fc_map[t]["aht"], "agents_required": req_map.get(t, 0),
                        })
                    elif t in req_map:
                        intervals.append({
                            "time": t, "offered": 0, "aht": 0,
                            "agents_required": req_map[t],
                        })

                # Count scheduled agents per interval (include null-PU schedules)
                if intervals:
                    from app.models import EmployeePlanningUnit as _EPU
                    _d_eids = {e.id for e in org_scope_emp().filter(
                        Employee.planning_unit_id == pu.id, Employee.status == "Active").all()}
                    _a_eids = {ep.employee_id for ep in _EPU.query.filter(
                        _EPU.planning_unit_id == pu.id).all()}
                    _pu_eids = list(_d_eids | _a_eids)
                    day_scheds = Schedule.query.filter(
                        db.or_(
                            Schedule.planning_unit_id == pu.id,
                            db.and_(
                                Schedule.planning_unit_id.is_(None),
                                Schedule.employee_id.in_(_pu_eids) if _pu_eids else db.false(),
                            ),
                        ),
                        Schedule.schedule_date == current,
                        Schedule.status == "scheduled",
                    ).all()
                    for iv in intervals:
                        iv_mins = int(iv["time"][:2]) * 60 + int(iv["time"][3:5])
                        count = 0
                        for s in day_scheds:
                            if s.shift_start and s.shift_end:
                                s_mins = s.shift_start.hour * 60 + s.shift_start.minute
                                e_mins = s.shift_end.hour * 60 + s.shift_end.minute
                                if e_mins <= s_mins:
                                    e_mins += 24 * 60
                                if s_mins <= iv_mins < e_mins:
                                    count += 1
                        iv["scheduled"] = count
                    unit_days.append({"date": current.strftime("%Y-%m-%d"), "intervals": intervals})
                current += _dt.timedelta(days=1)

            results.append({
                "name": pu.name,
                "is_parent": pu.parent_id is None and len(list(pu.children)) > 0,
                "days": unit_days,
            })

        return jsonify({"success": True, "units": results})

    except Exception as e:
        log.exception("forecast-demand error")
        return jsonify({"success": False, "error": str(e)})


# ═════════════════════════════════════════════════════════════
# SCHEDULE CRUD — Persistent DB operations
# ═════════════════════════════════════════════════════════════

@scheduling_bp.route("/save", methods=["POST"])
@supervisor_required
def save_schedule():
    """
    Save a generated schedule to the database.
    POST JSON: {lob, date, shifts: [{employee_id, start, end, hours, type, segments}]}
    Replaces any existing schedule for that LOB+date.
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        date_str = payload.get("date", "")
        shifts = payload.get("shifts", [])

        if not date_str:
            return jsonify({"success": False, "error": "Date required"})

        sched_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            return jsonify({"success": True, "saved": len(shifts), "demo": True,
                            "message": "Saved (demo mode — changes are not persisted)"})

        # Find planning unit and clear existing schedules for this LOB+date
        from app.models import PlanningUnit, EmployeePlanningUnit
        from app.constants import LOB_ALL_LABEL
        pu_id = None
        lob_list = []
        if lob and lob != LOB_ALL_LABEL and lob.lower() != 'all':
            lob_list = [l.strip() for l in lob.split(",") if l.strip() and l.strip() != LOB_ALL_LABEL]

        if lob_list:
            # Specific LOB — find PU and clear its schedules + null-PU schedules
            pu_ids = []
            for lname in lob_list:
                pu = org_scope_pu().filter(
                    db.func.lower(PlanningUnit.name) == lname.lower()
                ).first()
                if pu:
                    pu_ids.append(pu.id)
            pu_id = pu_ids[0] if len(pu_ids) == 1 else None

            if pu_ids:
                direct_emp_ids = {e.id for e in org_scope_emp().filter(
                    Employee.planning_unit_id.in_(pu_ids), Employee.status == "Active"
                ).all()}
                assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
                    EmployeePlanningUnit.planning_unit_id.in_(pu_ids),
                ).all()}
                emp_ids_in_pu = list(direct_emp_ids | assigned_emp_ids)
                old_ids = [s.id for s in Schedule.query.filter(
                    db.or_(
                        Schedule.planning_unit_id.in_(pu_ids),
                        db.and_(
                            Schedule.planning_unit_id.is_(None),
                            Schedule.employee_id.in_(emp_ids_in_pu) if emp_ids_in_pu else db.false(),
                        ),
                    ),
                    Schedule.schedule_date == sched_date,
                ).all()]
            else:
                old_ids = []
        else:
            # All LOBs — delete all schedules for this date (org-scoped)
            old_ids = [s.id for s in org_scope_schedule().filter_by(schedule_date=sched_date).all()]

        if old_ids:
            ShiftSegment.query.filter(ShiftSegment.schedule_id.in_(old_ids)).delete(synchronize_session=False)
            Schedule.query.filter(Schedule.id.in_(old_ids)).delete(synchronize_session=False)
            db.session.flush()

        # Prefetch all employees by external ID for this batch
        ext_ids = [str(s.get("employee_id", "")).strip() for s in shifts if s.get("employee_id")]
        emp_lookup = {}
        if ext_ids:
            for emp in org_scope_emp().filter(Employee.employee_id.in_(ext_ids)).all():
                emp_lookup[emp.employee_id] = emp

        saved = 0
        for shift in shifts:
            emp_ext_id = str(shift.get("employee_id", "")).strip()
            if not emp_ext_id:
                continue

            emp = emp_lookup.get(emp_ext_id)
            if not emp:
                continue

            start_t = _parse_time(shift.get("start", "08:00"))
            end_t = _parse_time(shift.get("end", "16:00"))
            hours = float(shift.get("hours", 0))
            if not hours and start_t and end_t:
                hours = _time_diff_hours(start_t, end_t)

            # Use employee's own planning_unit_id when saving All LOBs
            shift_pu_id = pu_id if pu_id else emp.planning_unit_id

            sched = Schedule(
                employee_id=emp.id,
                planning_unit_id=shift_pu_id,
                schedule_date=sched_date,
                shift_start=start_t,
                shift_end=end_t,
                shift_type=shift.get("type", "full"),
                hours=hours,
                status="scheduled",
            )
            db.session.add(sched)
            db.session.flush()  # get sched.id

            # Save segments
            for idx, seg in enumerate(shift.get("segments", [])):
                segment = ShiftSegment(
                    schedule_id=sched.id,
                    activity_type=seg.get("type", "on-call"),
                    start_time=_parse_time(seg.get("start", "")),
                    end_time=_parse_time(seg.get("end", "")),
                    duration_mins=int(seg.get("duration_mins", 0)),
                    sort_order=idx,
                    notes=seg.get("notes", ""),
                )
                db.session.add(segment)
            saved += 1

        db.session.commit()

        # Notify admins about saved schedule
        try:
            from app.routes.notifications import notify_all_admins
            notify_all_admins(
                f"Schedule saved: {lob or 'All LOBs'}",
                f"{saved} shift(s) saved for {date_str}.",
                category="schedule",
                link="/scheduling/",
            )
        except Exception:
            pass  # notifications are best-effort

        return jsonify({"success": True, "saved": saved})

    except Exception as e:
        db.session.rollback()
        log.exception("Schedule save error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/load", methods=["POST"])
@supervisor_required
def load_schedule():
    """
    Load saved schedule from DB.
    POST JSON: {lob, start_date, end_date}
    Returns {shifts: [{id, employee, date, start, end, ...}]}
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")

        include_bidding = payload.get("include_bidding", False)

        if not start_str or not end_str:
            return jsonify({"success": False, "error": "Date range required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            from app.demo_data import get_demo_schedules, DEMO_EMPLOYEES
            from app.constants import LOB_ALL_LABEL
            if lob and lob != LOB_ALL_LABEL and lob.lower() != 'all':
                lob_list_demo = [l.strip() for l in lob.split(",") if l.strip() and l.strip() != LOB_ALL_LABEL]
                lob_emp_ids = {e["Employee ID"] for e in DEMO_EMPLOYEES if e["Latest Skill Name"] in lob_list_demo}
            else:
                lob_emp_ids = {e["Employee ID"] for e in DEMO_EMPLOYEES}
            shifts = []
            d = start_date
            while d <= end_date:
                day_scheds = get_demo_schedules(d)
                shifts.extend([s for s in day_scheds
                               if s["employee_id"] in lob_emp_ids and s.get("status") == "scheduled"])
                d += datetime.timedelta(days=1)
            return jsonify({"success": True, "shifts": shifts})

        from app.models import PlanningUnit
        from app.constants import LOB_ALL_LABEL
        # Parse comma-separated LOBs; treat "All" or empty as all LOBs
        lob_list = []
        if lob and lob != LOB_ALL_LABEL:
            lob_list = [l.strip() for l in lob.split(",") if l.strip() and l.strip() != LOB_ALL_LABEL]
        if lob_list:
            pu_ids = []
            for lname in lob_list:
                pu = org_scope_pu().filter(
                    db.func.lower(PlanningUnit.name) == lname.lower()
                ).first()
                if pu:
                    pu_ids.append(pu.id)
            if not pu_ids:
                return jsonify({"success": True, "shifts": [], "message": "No planning unit found"})
            # Include schedules assigned to the PU OR belonging to employees in the PU
            # Check both Employee.planning_unit_id AND EmployeePlanningUnit assignments
            from app.models import EmployeePlanningUnit
            direct_emp_ids = {e.id for e in org_scope_emp().filter(
                Employee.planning_unit_id.in_(pu_ids), Employee.status == "Active"
            ).all()}
            assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
                EmployeePlanningUnit.planning_unit_id.in_(pu_ids),
                db.or_(EmployeePlanningUnit.valid_to.is_(None),
                       EmployeePlanningUnit.valid_to >= start_date),
            ).all()}
            emp_ids_in_pu = list(direct_emp_ids | assigned_emp_ids)
            # Show schedules assigned to this PU, plus schedules with no PU
            # for employees who belong to the PU (avoids pulling in their
            # schedules from other PUs like QA when filtering by Admin)
            q = Schedule.query.filter(
                db.or_(
                    Schedule.planning_unit_id.in_(pu_ids),
                    db.and_(
                        Schedule.planning_unit_id.is_(None),
                        Schedule.employee_id.in_(emp_ids_in_pu) if emp_ids_in_pu else db.false(),
                    ),
                ),
                Schedule.schedule_date >= start_date,
                Schedule.schedule_date <= end_date,
            )
            if not include_bidding:
                q = q.filter(db.not_(db.and_(
                    Schedule.source == "bidding",
                    Schedule.employee_id.is_(None),
                )))
            schedules = q.order_by(Schedule.schedule_date, Schedule.shift_start).all()
        else:
            # All LOBs
            q = Schedule.query.filter(
                Schedule.schedule_date >= start_date,
                Schedule.schedule_date <= end_date,
            )
            if not include_bidding:
                q = q.filter(db.not_(db.and_(
                    Schedule.source == "bidding",
                    Schedule.employee_id.is_(None),
                )))
            schedules = q.order_by(Schedule.schedule_date, Schedule.shift_start).all()

        shifts = [s.to_dict() for s in schedules]
        log.info(f"Schedule load: lob={lob}, {start_date} to {end_date}, include_bidding={include_bidding}, found {len(schedules)} schedules")

        # ── Enrich today's shifts with attendance status ──────
        try:
            from zoneinfo import ZoneInfo
            from app.utils.timezone import get_app_timezone
            tz = get_app_timezone()
            now_est = datetime.datetime.now(tz).replace(tzinfo=None)
            today = now_est.date()

            if start_date <= today <= end_date:
                from app.routes.realtime import _get_live_agents_from_sheet
                agent_now, _ = _get_live_agents_from_sheet()

                # Build ext-id → agent_now lookup
                active_emps = org_scope_emp().filter_by(status="Active").all()
                ext_to_emp_id = {}
                emp_id_to_ext = {}
                for emp in active_emps:
                    for eid in [emp.external_id_1, getattr(emp, "external_id_2", None), str(emp.employee_id) if emp.employee_id else None]:
                        if eid and eid.strip():
                            ext_to_emp_id[eid.strip()] = emp.id
                            emp_id_to_ext.setdefault(emp.id, []).append(eid.strip())

                # Determine which employee_ids are logged in
                logged_in = {}  # emp.id → agent data
                for uid, ag in agent_now.items():
                    eid = ext_to_emp_id.get(uid)
                    if eid:
                        logged_in[eid] = ag

                LATE_GRACE_MINS = 2
                now_time = now_est.time()

                for shift in shifts:
                    if shift["date"] != today.isoformat():
                        continue
                    # Find the schedule object for this shift to get internal employee id
                    sched_obj = next((s for s in schedules if s.id == shift["id"]), None)
                    if not sched_obj:
                        continue
                    emp_id = sched_obj.employee_id
                    ag = logged_in.get(emp_id)

                    if not sched_obj.shift_start or not sched_obj.shift_end:
                        continue

                    _overnight = sched_obj.shift_end < sched_obj.shift_start
                    if _overnight:
                        is_pre_shift = sched_obj.shift_end <= now_time < sched_obj.shift_start
                        is_shift_done = now_time >= sched_obj.shift_end and now_time < sched_obj.shift_start
                    else:
                        is_pre_shift = now_time < sched_obj.shift_start
                        is_shift_done = now_time > sched_obj.shift_end

                    if ag:
                        # Agent has activity today
                        from app.realtime.actuals import _get_status_sets
                        _, _, _off = _get_status_sets()
                        is_offline = ag["status"].strip().lower() in _off
                        if is_offline and not is_shift_done and not is_pre_shift:
                            shift["attendance"] = "left_early"
                        elif not is_pre_shift:
                            first_seen = ag.get("first_seen")
                            if first_seen:
                                grace_start = (datetime.datetime.combine(today, sched_obj.shift_start)
                                               + datetime.timedelta(minutes=LATE_GRACE_MINS)).time()
                                if first_seen.time() > grace_start:
                                    shift["attendance"] = "was_late"
                    else:
                        # No dialer activity — check if absent
                        if not is_pre_shift and not is_shift_done:
                            grace_dt = datetime.datetime.combine(today, sched_obj.shift_start) + datetime.timedelta(minutes=LATE_GRACE_MINS)
                            if now_est > grace_dt:
                                shift["attendance"] = "absent"
        except Exception:
            log.exception("Attendance enrichment failed — returning shifts without attendance")

        # ── Enrich bidding shifts with per-shift bid counts ──
        try:
            from app.models import ShiftPreference
            sched_ids = [s["id"] for s in shifts]
            if sched_ids:
                bid_rows = db.session.query(
                    ShiftPreference.schedule_id,
                    db.func.count(ShiftPreference.id)
                ).filter(ShiftPreference.schedule_id.in_(sched_ids)).group_by(
                    ShiftPreference.schedule_id
                ).all()
                bid_map = {row[0]: row[1] for row in bid_rows}
                for s in shifts:
                    s["bids"] = bid_map.get(s["id"], 0)
        except Exception:
            log.exception("Bid count enrichment failed")

        return jsonify({"success": True, "shifts": shifts})

    except Exception as e:
        log.exception("Schedule load error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/shift/<int:shift_id>", methods=["PUT"])
@supervisor_required
def update_shift(shift_id):
    """
    Update a single shift's times, type, or status.
    PUT JSON: {start?, end?, type?, status?}
    """
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "id": 0, "message": "Demo mode — change kept on screen only"})
    try:
        sched = org_get(Schedule, shift_id, allow_none=True)
        if not sched:
            return jsonify({"success": False, "error": "Shift not found"})

        payload = request.get_json(silent=True) or {}

        if "start" in payload:
            sched.shift_start = _parse_time(payload["start"])
        if "end" in payload:
            sched.shift_end = _parse_time(payload["end"])
        if "type" in payload:
            sched.shift_type = payload["type"]
        if "status" in payload:
            sched.status = payload["status"]

        # Recalculate hours
        if sched.shift_start and sched.shift_end:
            sched.hours = _time_diff_hours(sched.shift_start, sched.shift_end)

        db.session.commit()
        return jsonify({"success": True, "shift": sched.to_dict()})

    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/shift", methods=["POST"])
@supervisor_required
def create_shift():
    """Create a single shift and save it to the DB immediately.
    POST JSON: {employee_id, date, start, end, type, segments?}
    """
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "id": 0})
    try:
        payload = request.get_json(silent=True) or {}
        emp_ext_id = str(payload.get("employee_id", "")).strip()
        date_str = payload.get("date", "")
        start = payload.get("start", "")
        end = payload.get("end", "")
        shift_type = payload.get("type", "full")

        if not emp_ext_id or not date_str or not start or not end:
            return jsonify({"success": False, "error": "employee_id, date, start, end required"})

        sched_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
        emp = org_scope_emp().filter_by(employee_id=emp_ext_id).first()
        if not emp:
            return jsonify({"success": False, "error": f"Employee {emp_ext_id} not found"})

        start_t = _parse_time(start)
        end_t = _parse_time(end)
        hours = _time_diff_hours(start_t, end_t) if start_t and end_t else 0

        sched = Schedule(
            employee_id=emp.id,
            planning_unit_id=emp.planning_unit_id,
            schedule_date=sched_date,
            shift_start=start_t,
            shift_end=end_t,
            shift_type=shift_type,
            hours=hours,
            status="scheduled",
            source="manual",
        )
        db.session.add(sched)
        db.session.flush()

        for idx, seg in enumerate(payload.get("segments", [])):
            db.session.add(ShiftSegment(
                schedule_id=sched.id,
                activity_type=seg.get("type", "on-call"),
                start_time=_parse_time(seg.get("start", "")),
                end_time=_parse_time(seg.get("end", "")),
                duration_mins=int(seg.get("duration_mins", 0)),
                sort_order=idx,
                notes=seg.get("notes", ""),
            ))
        db.session.commit()
        log.info(f"Created manual shift: emp={emp.full_name}, date={sched_date}, {start}-{end}")
        return jsonify({"success": True, "shift": sched.to_dict()})

    except Exception as e:
        db.session.rollback()
        log.exception("Create shift error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/shift/<int:shift_id>", methods=["DELETE"])
@supervisor_required
def delete_shift(shift_id):
    """Delete a shift and its segments."""
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "id": 0, "message": "Demo mode — change kept on screen only"})
    try:
        sched = org_get(Schedule, shift_id, allow_none=True)
        if not sched:
            return jsonify({"success": False, "error": "Shift not found"})

        db.session.delete(sched)
        db.session.commit()
        return jsonify({"success": True})

    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/shift/<int:shift_id>/segment", methods=["POST"])
@supervisor_required
def add_segment(shift_id):
    """
    Add a segment to a shift.
    POST JSON: {type, start, end, notes?}
    """
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "id": 0, "message": "Demo mode — change kept on screen only"})
    try:
        sched = org_get(Schedule, shift_id, allow_none=True)
        if not sched:
            return jsonify({"success": False, "error": "Shift not found"})

        payload = request.get_json(silent=True) or {}
        start_t = _parse_time(payload.get("start", ""))
        end_t = _parse_time(payload.get("end", ""))
        if not start_t or not end_t:
            return jsonify({"success": False, "error": "Start and end times required"})

        # Validate activity type against SegmentCode table
        act_type = payload.get("type", "on-call")
        valid_code = org_scope(SegmentCode.query, SegmentCode).filter_by(code=act_type).first()
        # Accept legacy bare types (break, lunch, meeting, training) from older segments
        LEGACY_TYPES = {"break", "lunch", "meeting", "training", "on-call", "other"}
        if not valid_code and act_type not in LEGACY_TYPES:
            return jsonify({"success": False, "error": f"Unknown activity type '{act_type}'"})

        dur = (end_t.hour * 60 + end_t.minute) - (start_t.hour * 60 + start_t.minute)

        # Get next sort order
        max_order = db.session.query(db.func.max(ShiftSegment.sort_order)).filter_by(
            schedule_id=shift_id).scalar() or 0

        seg = ShiftSegment(
            schedule_id=shift_id,
            activity_type=act_type,
            start_time=start_t,
            end_time=end_t,
            duration_mins=dur,
            sort_order=max_order + 1,
            notes=payload.get("notes", ""),
        )
        db.session.add(seg)
        db.session.commit()
        return jsonify({"success": True, "segment": seg.to_dict()})

    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/segment/<int:seg_id>", methods=["PUT"])
@supervisor_required
def update_segment(seg_id):
    """
    Update a segment.
    PUT JSON: {type?, start?, end?, notes?}
    """
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "id": 0, "message": "Demo mode — change kept on screen only"})
    try:
        seg = org_get(ShiftSegment, seg_id, allow_none=True)
        if not seg:
            return jsonify({"success": False, "error": "Segment not found"})

        payload = request.get_json(silent=True) or {}
        if "type" in payload:
            valid_code = org_scope(SegmentCode.query, SegmentCode).filter_by(code=payload["type"]).first()
            LEGACY_TYPES = {"break", "lunch", "meeting", "training", "on-call", "other"}
            if not valid_code and payload["type"] not in LEGACY_TYPES:
                return jsonify({"success": False, "error": f"Unknown activity type '{payload['type']}'"})
            seg.activity_type = payload["type"]
        if "start" in payload:
            seg.start_time = _parse_time(payload["start"])
        if "end" in payload:
            seg.end_time = _parse_time(payload["end"])
        if "notes" in payload:
            seg.notes = payload["notes"]

        if seg.start_time and seg.end_time:
            seg.duration_mins = (seg.end_time.hour * 60 + seg.end_time.minute) - \
                                (seg.start_time.hour * 60 + seg.start_time.minute)

        db.session.commit()
        return jsonify({"success": True, "segment": seg.to_dict()})

    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/shift/<int:shift_id>/recalc-oncall", methods=["POST"])
@supervisor_required
def recalc_oncall(shift_id):
    """Recalculate on-call segments for a shift.

    Deletes all existing on-call segments, then fills the gaps between
    non-on-call segments (breaks, lunches, meetings, etc.) with new
    on-call segments that span the full shift.
    """
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "segments": []})
    try:
        sched = org_get(Schedule, shift_id, allow_none=True)
        if not sched:
            return jsonify({"success": False, "error": "Shift not found"})

        shift_start = sched.shift_start.hour * 60 + sched.shift_start.minute
        shift_end = sched.shift_end.hour * 60 + sched.shift_end.minute

        # Get all segments for this shift
        all_segs = ShiftSegment.query.filter_by(schedule_id=shift_id).order_by(
            ShiftSegment.start_time).all()

        # Separate on-call from non-on-call
        non_oncall = [s for s in all_segs if s.activity_type != "on-call"]
        oncall_ids = [s.id for s in all_segs if s.activity_type == "on-call"]

        # Delete existing on-call segments
        if oncall_ids:
            ShiftSegment.query.filter(ShiftSegment.id.in_(oncall_ids)).delete(
                synchronize_session="fetch")

        # Build list of occupied intervals (non-on-call)
        occupied = sorted(
            [(s.start_time.hour * 60 + s.start_time.minute,
              s.end_time.hour * 60 + s.end_time.minute) for s in non_oncall],
            key=lambda x: x[0]
        )

        # Fill gaps with on-call segments
        new_segs = []
        cursor = shift_start
        order = 0
        for occ_start, occ_end in occupied:
            if cursor < occ_start:
                sh, sm = divmod(cursor, 60)
                eh, em = divmod(occ_start, 60)
                seg = ShiftSegment(
                    schedule_id=shift_id,
                    activity_type="on-call",
                    start_time=_parse_time(f"{sh:02d}:{sm:02d}"),
                    end_time=_parse_time(f"{eh:02d}:{em:02d}"),
                    duration_mins=occ_start - cursor,
                    sort_order=order,
                )
                db.session.add(seg)
                new_segs.append(seg)
                order += 1
            cursor = max(cursor, occ_end)

        # Fill from last occupied to shift end
        if cursor < shift_end:
            sh, sm = divmod(cursor, 60)
            eh, em = divmod(shift_end, 60)
            seg = ShiftSegment(
                schedule_id=shift_id,
                activity_type="on-call",
                start_time=_parse_time(f"{sh:02d}:{sm:02d}"),
                end_time=_parse_time(f"{eh:02d}:{em:02d}"),
                duration_mins=shift_end - cursor,
                sort_order=order,
            )
            db.session.add(seg)
            new_segs.append(seg)

        # Re-sort all segments
        all_remaining = ShiftSegment.query.filter_by(schedule_id=shift_id).order_by(
            ShiftSegment.start_time).all()
        for i, s in enumerate(all_remaining):
            s.sort_order = i

        db.session.commit()

        return jsonify({
            "success": True,
            "segments": [s.to_dict() for s in
                         ShiftSegment.query.filter_by(schedule_id=shift_id).order_by(
                             ShiftSegment.start_time).all()]
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/segment/<int:seg_id>", methods=["DELETE"])
@supervisor_required
def delete_segment(seg_id):
    """Delete a segment."""
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "id": 0, "message": "Demo mode — change kept on screen only"})
    try:
        seg = org_get(ShiftSegment, seg_id, allow_none=True)
        if not seg:
            return jsonify({"success": False, "error": "Segment not found"})

        db.session.delete(seg)
        db.session.commit()
        return jsonify({"success": True})

    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)})


# ═════════════════════════════════════════════════════════════
# EXPORT
# ═════════════════════════════════════════════════════════════

@scheduling_bp.route("/export", methods=["POST"])
@supervisor_required
def export_csv():
    """
    Export schedule to CSV.
    POST JSON: {lob, start_date, end_date}
    Returns CSV file download.
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")

        if not start_str or not end_str:
            return jsonify({"success": False, "error": "Date range required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        schedules = _query_schedules_for_lob(lob, start_date, end_date)

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Date", "Employee", "Employee ID", "Shift Start", "Shift End",
            "Hours", "Type", "Status", "Segment Type", "Seg Start",
            "Seg End", "Seg Duration", "Seg Notes"
        ])

        for s in schedules:
            d = s.to_dict()
            if d["segments"]:
                for seg in d["segments"]:
                    writer.writerow([
                        d["date"], d["employee"], d["employee_id"],
                        d["start"], d["end"], d["hours"], d["type"],
                        d["status"], seg["type"], seg["start"],
                        seg["end"], seg["duration_mins"], seg["notes"],
                    ])
            else:
                writer.writerow([
                    d["date"], d["employee"], d["employee_id"],
                    d["start"], d["end"], d["hours"], d["type"],
                    d["status"], "", "", "", "", "",
                ])

        output.seek(0)
        filename = f"schedule_{lob}_{start_str}_to_{end_str}.csv"
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    except Exception as e:
        log.exception("Export error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/export-xlsx", methods=["POST"])
@supervisor_required
def export_xlsx():
    """Export schedule to Excel (.xlsx) with formatting."""
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")

        if not start_str or not end_str:
            return jsonify({"success": False, "error": "Date range required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        schedules = _query_schedules_for_lob(lob, start_date, end_date)

        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Schedule"

        # Header styling
        hdr_font = Font(name="Arial", bold=True, size=10, color="FFFFFF")
        hdr_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        hdr_align = Alignment(horizontal="center", vertical="center")
        thin = Side(style="thin", color="D9D9D9")
        cell_border = Border(bottom=thin)

        headers = ["Date", "Day", "Employee", "Employee ID", "Shift Start",
                    "Shift End", "Hours", "Type", "Status"]
        for col, h in enumerate(headers, 1):
            c = ws.cell(row=1, column=col, value=h)
            c.font = hdr_font
            c.fill = hdr_fill
            c.alignment = hdr_align

        row = 2
        for s in schedules:
            d = s.to_dict()
            sched_date = s.schedule_date
            ws.cell(row=row, column=1, value=sched_date.strftime("%Y-%m-%d"))
            ws.cell(row=row, column=2, value=sched_date.strftime("%a"))
            ws.cell(row=row, column=3, value=d["employee"])
            ws.cell(row=row, column=4, value=d["employee_id"])
            ws.cell(row=row, column=5, value=d["start"])
            ws.cell(row=row, column=6, value=d["end"])
            ws.cell(row=row, column=7, value=d["hours"])
            ws.cell(row=row, column=8, value=d["type"])
            ws.cell(row=row, column=9, value=d["status"])
            for col in range(1, 10):
                ws.cell(row=row, column=col).border = cell_border
                ws.cell(row=row, column=col).font = Font(name="Arial", size=10)
            row += 1

        # Auto-width
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 25)

        # Freeze header
        ws.freeze_panes = "A2"

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        filename = f"schedule_{lob}_{start_str}_to_{end_str}.xlsx"
        return Response(
            output.getvalue(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    except Exception as e:
        log.exception("Excel export error")
        return jsonify({"success": False, "error": str(e)})


# ── Clear saved schedules ────────────────────────────────────
@scheduling_bp.route("/clear", methods=["POST"])
@supervisor_required
def clear_schedule():
    """
    Delete all saved schedules for a LOB + date range.
    POST JSON: {lob, start_date, end_date}
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")

        log.info(f"Clear schedule request: lob='{lob}', start='{start_str}', end='{end_str}'")

        if not start_str or not end_str:
            return jsonify({"success": False, "error": "Date range required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            return jsonify({"success": True, "deleted": 0, "demo": True,
                            "message": "Schedules cleared (demo mode)."})

        from app.models import PlanningUnit, EmployeePlanningUnit, ShiftSegment
        from app.constants import LOB_ALL_LABEL

        # Parse comma-separated LOBs; treat "All" or empty as all LOBs
        lob_list = []
        if lob and lob != LOB_ALL_LABEL and lob.lower() != 'all':
            lob_list = [l.strip() for l in lob.split(",") if l.strip() and l.strip() != LOB_ALL_LABEL]

        if lob_list:
            # Specific LOB(s) selected — find their PU ids
            pu_ids = []
            for lname in lob_list:
                pu = org_scope_pu().filter(
                    db.func.lower(PlanningUnit.name) == lname.lower()
                ).first()
                if pu:
                    pu_ids.append(pu.id)
            if not pu_ids:
                log.warning(f"Clear schedule: no PUs found for {lob_list}")
                return jsonify({"success": True, "deleted": 0})

            # Find all employees in these PUs (direct + assigned)
            direct_emp_ids = {e.id for e in org_scope_emp().filter(
                Employee.planning_unit_id.in_(pu_ids), Employee.status == "Active"
            ).all()}
            assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
                EmployeePlanningUnit.planning_unit_id.in_(pu_ids),
            ).all()}
            emp_ids_in_pu = list(direct_emp_ids | assigned_emp_ids)

            # Delete schedules assigned to these PUs AND null-PU schedules
            # for employees in these PUs (matches load query exactly)
            filter_cond = db.and_(
                db.or_(
                    Schedule.planning_unit_id.in_(pu_ids),
                    db.and_(
                        Schedule.planning_unit_id.is_(None),
                        Schedule.employee_id.in_(emp_ids_in_pu) if emp_ids_in_pu else db.false(),
                    ),
                ),
                Schedule.schedule_date >= start_date,
                Schedule.schedule_date <= end_date,
            )
        else:
            # "All" LOBs — delete ALL schedules in the date range
            filter_cond = db.and_(
                Schedule.schedule_date >= start_date,
                Schedule.schedule_date <= end_date,
            )

        # Collect IDs first, then delete segments, then delete schedules
        sched_ids = [s.id for s in Schedule.query.filter(filter_cond).all()]
        if sched_ids:
            ShiftSegment.query.filter(ShiftSegment.schedule_id.in_(sched_ids)).delete(synchronize_session=False)
            Schedule.query.filter(Schedule.id.in_(sched_ids)).delete(synchronize_session=False)
        db.session.commit()

        log.info(f"Clear schedule: LOB={lob}, {start_date}→{end_date}, deleted {len(sched_ids)} schedules")
        return jsonify({"success": True, "deleted": len(sched_ids)})

    except Exception as e:
        log.exception("Clear schedule error")
        return jsonify({"success": False, "error": str(e)})


# ── Copy Week ─────────────────────────────────────────────
@scheduling_bp.route("/copy-week", methods=["POST"])
@supervisor_required
def copy_week():
    """
    Copy an entire week's schedule to a target week.
    POST JSON: {lob, source_start, target_start}
    Both dates should be Mondays (start of week). Copies 7 days.
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        source_start_str = payload.get("source_start", "")
        target_start_str = payload.get("target_start", "")

        if not lob or not source_start_str or not target_start_str:
            return jsonify({"success": False, "error": "LOB, source_start, and target_start required"})

        source_start = datetime.datetime.strptime(source_start_str, "%Y-%m-%d").date()
        target_start = datetime.datetime.strptime(target_start_str, "%Y-%m-%d").date()
        source_end = source_start + datetime.timedelta(days=6)
        target_end = target_start + datetime.timedelta(days=6)
        day_offset = (target_start - source_start).days

        user = get_current_user()
        if user and user.get("is_demo"):
            return jsonify({"success": True, "copied": 0, "demo": True,
                            "message": "Week copied (demo mode)."})

        from app.models import PlanningUnit, EmployeePlanningUnit, ShiftSegment
        pu = org_scope_pu().filter(
            db.func.lower(PlanningUnit.name) == lob.lower()
        ).first()
        if not pu:
            return jsonify({"success": False, "error": "Planning unit not found"})

        # Build employee set for this PU (includes multi-PU employees)
        direct_emp_ids = {e.id for e in org_scope_emp().filter(
            Employee.planning_unit_id == pu.id, Employee.status == "Active"
        ).all()}
        assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
            EmployeePlanningUnit.planning_unit_id == pu.id,
        ).all()}
        emp_ids_in_pu = list(direct_emp_ids | assigned_emp_ids)

        pu_or_null = db.or_(
            Schedule.planning_unit_id == pu.id,
            db.and_(
                Schedule.planning_unit_id.is_(None),
                Schedule.employee_id.in_(emp_ids_in_pu) if emp_ids_in_pu else db.false(),
            ),
        )

        # Delete existing schedules in target range (segments first, then schedules)
        target_ids = [s.id for s in Schedule.query.filter(
            pu_or_null,
            Schedule.schedule_date >= target_start,
            Schedule.schedule_date <= target_end,
        ).all()]
        if target_ids:
            ShiftSegment.query.filter(ShiftSegment.schedule_id.in_(target_ids)).delete(synchronize_session=False)
            Schedule.query.filter(Schedule.id.in_(target_ids)).delete(synchronize_session=False)

        # Load source schedules with segments
        source_schedules = Schedule.query.filter(
            pu_or_null,
            Schedule.schedule_date >= source_start,
            Schedule.schedule_date <= source_end,
        ).all()

        copied = 0
        for sched in source_schedules:
            new_date = sched.schedule_date + datetime.timedelta(days=day_offset)
            new_sched = Schedule(
                employee_id=sched.employee_id,
                planning_unit_id=sched.planning_unit_id,
                schedule_date=new_date,
                shift_start=sched.shift_start,
                shift_end=sched.shift_end,
                shift_type=sched.shift_type,
                hours=sched.hours,
                status=sched.status,
            )
            db.session.add(new_sched)
            db.session.flush()  # get new_sched.id

            for seg in sched.segments:
                new_seg = ShiftSegment(
                    schedule_id=new_sched.id,
                    activity_type=seg.activity_type,
                    start_time=seg.start_time,
                    end_time=seg.end_time,
                    duration_mins=seg.duration_mins,
                    sort_order=seg.sort_order,
                    notes=seg.notes,
                )
                db.session.add(new_seg)
            copied += 1

        db.session.commit()
        return jsonify({"success": True, "copied": copied,
                        "message": f"Copied {copied} schedule(s) to target week."})

    except Exception as e:
        db.session.rollback()
        log.exception("Copy week error")
        return jsonify({"success": False, "error": str(e)})


# ── Employees for LOB (API) ───────────────────────────────
@scheduling_bp.route("/employees", methods=["POST"])
@supervisor_required
def employees_for_lob():
    """Return employees filtered by LOB for the employee picker."""
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        if lob == LOB_ALL_LABEL:
            lob = ""

        selection_id = payload.get("selection_id", "")
        skill_id = payload.get("skill_id", "")
        shift_sequence_id = payload.get("shift_sequence_id", "")

        user = get_current_user()
        if user and user.get("is_demo"):
            from app.demo_data import DEMO_EMPLOYEES, get_demo_selections, get_demo_skills_config
            # Build filter sets for demo mode
            sel_members = set()
            if selection_id:
                sel = get_demo_selections()
                for s in sel:
                    if str(s["id"]) == str(selection_id):
                        # In demo mode, assign members by index
                        sel_members = {str(i+1) for i in range(s.get("member_count", 0))}
                        break

            emps = []
            for e in DEMO_EMPLOYEES:
                if lob and e.get("Latest Skill Name", "") != lob:
                    continue
                if str(e.get("Status", "")).strip().lower() in ("inactive", "terminated"):
                    continue
                eid = str(e.get("Employee ID", ""))
                if selection_id and eid not in sel_members:
                    continue
                first = str(e.get("First Name", "")).strip()
                last = str(e.get("Last Name", "")).strip()
                emps.append({
                    "employee_id": e.get("Employee ID", ""),
                    "name": f"{first} {last}".strip(),
                    "lob": e.get("Latest Skill Name", ""),
                })
            return jsonify({"success": True, "employees": emps})

        from app.scheduling.engine import _get_employees_for_lob
        sheet = _get_sheet()
        # Support comma-separated multi-LOB
        lob_list = [l.strip() for l in lob.split(",") if l.strip()] if lob else []
        if lob_list:
            emps = []
            seen = set()
            for _lname in lob_list:
                for e in _get_employees_for_lob(_lname, sheet):
                    eid = e.get("employee_id")
                    if eid not in seen:
                        seen.add(eid)
                        emps.append(e)
        else:
            from app.people.manager import get_active_employees
            active, _ = get_active_employees(sheet)
            emps = []
            for e in active:
                first = str(e.get("First Name", "")).strip()
                last = str(e.get("Last Name", "")).strip()
                emps.append({
                    "employee_id": e.get("Employee ID", ""),
                    "name": f"{first} {last}".strip(),
                    "lob": (e.get("Latest Skill Name") or "").strip(),
                })

        # ── Apply Selection / Skill / Shift-Sequence filters ──
        if selection_id or skill_id or shift_sequence_id:
            from app.models import (SelectionMember, SkillMapping,
                                    EmployeeShiftSequence)
            # Collect the PW employee IDs from the list
            pw_ids = [str(e.get("employee_id", "")) for e in emps]
            # Map PW employee_id → DB Employee.id
            db_emps = Employee.query.filter(
                Employee.employee_id.in_(pw_ids)
            ).all()
            pw_to_db = {str(e.employee_id): e.id for e in db_emps}

            allowed_pw_ids = None  # None = no restriction yet

            if selection_id:
                member_db_ids = {sm.employee_id for sm in
                    SelectionMember.query.filter_by(
                        selection_id=int(selection_id)
                    ).filter(SelectionMember.valid_to.is_(None)).all()}
                sel_pw = {pw for pw, dbid in pw_to_db.items()
                          if dbid in member_db_ids}
                allowed_pw_ids = sel_pw if allowed_pw_ids is None \
                    else allowed_pw_ids & sel_pw

            if skill_id:
                skill_db_ids = {sm.employee_id for sm in
                    SkillMapping.query.filter_by(
                        skill_group_id=int(skill_id), is_active=True
                    ).all()}
                sk_pw = {pw for pw, dbid in pw_to_db.items()
                         if dbid in skill_db_ids}
                allowed_pw_ids = sk_pw if allowed_pw_ids is None \
                    else allowed_pw_ids & sk_pw

            if shift_sequence_id:
                ss_db_ids = {ess.employee_id for ess in
                    EmployeeShiftSequence.query.filter_by(
                        shift_sequence_id=int(shift_sequence_id)
                    ).filter(EmployeeShiftSequence.valid_to.is_(None)).all()}
                ss_pw = {pw for pw, dbid in pw_to_db.items()
                         if dbid in ss_db_ids}
                allowed_pw_ids = ss_pw if allowed_pw_ids is None \
                    else allowed_pw_ids & ss_pw

            if allowed_pw_ids is not None:
                emps = [e for e in emps
                        if str(e.get("employee_id", "")) in allowed_pw_ids]

        return jsonify({"success": True, "employees": emps})

    except Exception as e:
        log.exception("Employees for LOB error")
        return jsonify({"success": False, "error": str(e)})


# ── Import schedules from connected WFM system ───────────────
@scheduling_bp.route("/import/wfm", methods=["POST"])
@scheduling_bp.route("/import/wfm-api", methods=["POST"])  # backwards compat
@supervisor_required
def import_wfm():
    """POST JSON: {lob?, start_date, end_date}
    Pulls schedules from the connected WFM system into Serevo for the range.
    If lob is given, only that LOB's employees are pulled."""
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify({"success": True, "created": 0, "replaced": 0, "skipped": 0,
                        "message": "Demo mode — schedules are pre-loaded"})
    try:
        payload = request.get_json(silent=True) or {}
        lob = (payload.get("lob") or "").strip()
        start_date = datetime.datetime.strptime(payload["start_date"], "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(payload["end_date"], "%Y-%m-%d").date()
        if end_date < start_date or (end_date - start_date).days > 62:
            return jsonify({"success": False, "error": "Choose a range of up to 62 days"})

        from app.capacity import planning as cp
        import threading

        # Check if a background import is already running
        if getattr(cp, '_import_running', False):
            status = getattr(cp, '_import_status', {})
            return jsonify({"success": False,
                            "error": f"An import is already in progress. {status.get('message', '')}"})

        # Reset status BEFORE starting the thread so polls don't see old results
        cp._import_running = True
        cp._import_status = {"message": "Fetching schedules from API...", "done": False}

        # Run the import in a background thread to avoid Render's 30s timeout.
        # ~450 employees × 7 days = ~3,150 API calls which takes several minutes.
        def _bg_import(app, sd, ed):
            with app.app_context():
                try:
                    shifts = cp.fetch_pw_schedules(sd, ed)
                    if not shifts:
                        cp._import_status = {
                            "message": "Completed — no schedules found for the selected date range.",
                            "done": True, "success": False,
                        }
                        return
                    created, replaced, skipped = cp.upsert_pw_schedules(shifts, sd, ed)
                    msg = f"Imported {created} shift(s)"
                    if replaced:
                        msg += f", replaced {replaced} existing"
                    if skipped:
                        msg += f", skipped {skipped} unknown employees"
                    cp._import_status = {"message": msg, "done": True, "success": True,
                                         "created": created, "replaced": replaced,
                                         "skipped": skipped}
                except Exception as e:
                    log.exception("Background WFM import failed")
                    cp._import_status = {"message": f"Import failed: {e}",
                                         "done": True, "success": False}
                finally:
                    cp._import_running = False

        from flask import current_app
        t = threading.Thread(target=_bg_import, args=(current_app._get_current_object(),
                                                       start_date, end_date), daemon=True)
        t.start()
        return jsonify({"success": True,
                        "message": "Schedule import started in the background. "
                                   "This may take a few minutes — check back shortly.",
                        "poll": True})
    except Exception as e:
        log.exception("WFM schedule import error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/import/wfm/status", methods=["GET"])
@supervisor_required
def import_wfm_status():
    """Poll for background import status."""
    from app.capacity import planning as cp
    running = getattr(cp, '_import_running', False)
    status = getattr(cp, '_import_status', {})
    return jsonify({"running": running, **status})


@scheduling_bp.route("/import/wfm/reset", methods=["POST"])
@admin_required
def import_wfm_reset():
    """Force-clear a stuck import flag so a new import can start."""
    from app.capacity import planning as cp
    cp._import_running = False
    cp._import_status = {"message": "Import cancelled by admin.", "done": True, "success": False}
    return jsonify({"success": True, "message": "Import flag cleared."})


# ── Helpers for manual shift entry ──────────────────────────
@scheduling_bp.route("/segments/auto", methods=["POST"])
@supervisor_required
def segments_auto():
    """POST {start, end, type, existing_count?} → {segments:[...]} using the
    segment-code rules (break/lunch placement), staggered by existing_count."""
    try:
        payload = request.get_json(silent=True) or {}
        from app.scheduling.engine import _generate_segments
        idx = int(payload.get("existing_count") or 0)
        segs = _generate_segments(payload.get("start", "09:00"), payload.get("end", "17:00"),
                                  payload.get("type", "full"), stagger_index=idx,
                                  total_employees=idx + 1)
        for s_ in segs:
            s_.setdefault("notes", "")
        return jsonify({"success": True, "segments": segs})
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "segments": []})


@scheduling_bp.route("/shift-templates", methods=["POST"])
@supervisor_required
def shift_templates():
    """Active shift templates for the Add Shift picker."""
    user = get_current_user()
    try:
        if user and user.get("is_demo"):
            from app.demo_data import get_demo_settings_data
            t = [{"name": x["name"], "start_time": x["start_time"], "end_time": x["end_time"],
                  "shift_type": x.get("shift_type", "full")} for x in get_demo_settings_data()["shifts"]]
            return jsonify({"success": True, "templates": t})
        from app.models import ShiftTemplate
        rows = org_scope(ShiftTemplate.query, ShiftTemplate).filter_by(is_active=True).order_by(ShiftTemplate.sort_order, ShiftTemplate.name).all()
        return jsonify({"success": True, "templates": [
            {"name": r.name, "start_time": r.start_time, "end_time": r.end_time, "shift_type": r.shift_type or "full"}
            for r in rows]})
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "templates": []})


# ═══════════════════════════════════════════════════════════════
# MASS SEGMENT UPDATE
# ═══════════════════════════════════════════════════════════════

def _time_to_mins(t):
    """Convert 'HH:MM' string to minutes since midnight."""
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _mins_to_time(m):
    """Convert minutes since midnight to 'HH:MM'."""
    return f"{m // 60:02d}:{m % 60:02d}"


@scheduling_bp.route("/mass-segment/suggest", methods=["POST"])
@supervisor_required
def mass_segment_suggest():
    """
    Suggest optimal segment placements for multiple shifts based on coverage.

    POST JSON: {
        shift_ids: [int],         # shifts to place segments on
        activity_type: str,       # e.g. 'break', 'lunch', 'meeting'
        duration_mins: int,       # segment length in minutes
        window_start: 'HH:MM',   # earliest allowed start
        window_end: 'HH:MM',     # latest allowed end
        coverage: [{time, required, scheduled, gap}]  # from current day's data
    }

    Returns {suggestions: [{shift_id, employee, start, end, coverage_impact}]}
    """
    try:
        payload = request.get_json(silent=True) or {}
        shift_ids = payload.get("shift_ids", [])
        activity = payload.get("activity_type", "break")
        duration = int(payload.get("duration_mins", 15))
        win_start = payload.get("window_start", "10:00")
        win_end = payload.get("window_end", "14:00")
        coverage = payload.get("coverage", [])

        if not shift_ids:
            return jsonify({"success": False, "error": "No shifts selected"})

        win_s = _time_to_mins(win_start)
        win_e = _time_to_mins(win_end)

        if win_e - win_s < duration:
            return jsonify({"success": False, "error": "Window too small for segment duration"})

        # Build a coverage map: minute -> {required, scheduled}
        cov_map = {}
        for c in coverage:
            t = c.get("time", "")
            if len(t) >= 5:
                m = _time_to_mins(t[:5])
                cov_map[m] = {"req": c.get("required", 0), "sched": c.get("scheduled", 0)}

        # Determine interval step (usually 15 or 30 min)
        cov_times = sorted(cov_map.keys())
        interval = 15
        if len(cov_times) >= 2:
            interval = cov_times[1] - cov_times[0]
        if interval < 1:
            interval = 15

        # Load shift info
        shifts = Schedule.query.filter(Schedule.id.in_(shift_ids)).all()
        if not shifts:
            return jsonify({"success": False, "error": "No matching shifts found"})

        # For each shift, find the time slot within the window where pulling
        # that person off-line has the LEAST coverage impact.
        # We score each candidate slot by the MINIMUM surplus across its intervals.
        # Higher minimum surplus = safer to remove someone there.
        suggestions = []
        already_placed = []  # track placements so we stagger

        for shift in shifts:
            s_start = shift.shift_start
            s_end = shift.shift_end
            if not s_start or not s_end:
                continue
            s_s = s_start.hour * 60 + s_start.minute
            s_e = s_end.hour * 60 + s_end.minute

            # Effective window: intersection of requested window and shift times
            eff_start = max(win_s, s_s)
            eff_end = min(win_e, s_e)
            if eff_end - eff_start < duration:
                continue

            best_slot = None
            best_score = -9999

            # Try every possible start in interval steps
            t = eff_start
            while t + duration <= eff_end:
                # Calculate worst-case surplus if we pull this person at time t
                min_surplus = 9999
                overlap_count = 0
                m = t
                while m < t + duration:
                    cov = cov_map.get(m)
                    if cov:
                        surplus = cov["sched"] - cov["req"]
                        # Subtract anyone we've already placed in this interval
                        for placed in already_placed:
                            if placed[0] <= m < placed[1]:
                                surplus -= 1
                        min_surplus = min(min_surplus, surplus)
                    for placed in already_placed:
                        if placed[0] <= m < placed[1]:
                            overlap_count += 1
                    m += interval

                if min_surplus == 9999:
                    min_surplus = -overlap_count  # stagger when no coverage data

                if min_surplus > best_score:
                    best_score = min_surplus
                    best_slot = t

                t += interval

            if best_slot is not None:
                seg_end = best_slot + duration
                already_placed.append((best_slot, seg_end))
                emp = shift.employee
                suggestions.append({
                    "shift_id": shift.id,
                    "employee": emp.full_name if emp else f"ID {shift.employee_id}",
                    "start": _mins_to_time(best_slot),
                    "end": _mins_to_time(seg_end),
                    "coverage_impact": best_score,
                })

        return jsonify({"success": True, "suggestions": suggestions})

    except Exception as e:
        log.exception("Mass segment suggest error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/mass-segment/apply", methods=["POST"])
@supervisor_required
def mass_segment_apply():
    """
    Apply segments to multiple shifts at once.

    POST JSON: {
        segments: [{shift_id, activity_type, start, end, notes?}]
    }
    """
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True, "applied": 0,
                        "message": "Demo mode — changes kept on screen only"})
    try:
        payload = request.get_json(silent=True) or {}
        items = payload.get("segments", [])
        if not items:
            return jsonify({"success": False, "error": "No segments to apply"})

        applied = 0
        for item in items:
            shift_id = item.get("shift_id")
            if not shift_id:
                continue
            sched = org_get(Schedule, shift_id, allow_none=True)
            if not sched:
                continue

            start_t = _parse_time(item.get("start", ""))
            end_t = _parse_time(item.get("end", ""))
            if not start_t or not end_t:
                continue

            dur = (end_t.hour * 60 + end_t.minute) - (start_t.hour * 60 + start_t.minute)
            max_order = max((s.sort_order for s in sched.segments), default=-1) + 1

            seg = ShiftSegment(
                schedule_id=sched.id,
                activity_type=item.get("activity_type", "break"),
                start_time=start_t,
                end_time=end_t,
                duration_mins=max(dur, 0),
                sort_order=max_order,
                notes=item.get("notes", ""),
            )
            db.session.add(seg)
            applied += 1

        db.session.commit()
        return jsonify({"success": True, "applied": applied})

    except Exception as e:
        db.session.rollback()
        log.exception("Mass segment apply error")
        return jsonify({"success": False, "error": str(e)})


def _optimize_demo_segments(payload):
    """Optimize break/lunch placement for demo mode using in-memory shift data."""
    shifts_data = payload.get("shifts", [])
    coverage = payload.get("coverage", [])
    types_to_opt = set(payload.get("activity_types", ["break", "lunch"]))

    # Build coverage map
    cov_map = {}
    for c in coverage:
        t = c.get("time", "")
        if len(t) >= 5:
            m = _time_to_mins(t[:5])
            cov_map[m] = {"req": c.get("required", 0), "sched": c.get("scheduled", 0)}

    cov_times = sorted(cov_map.keys())
    interval = 15
    if len(cov_times) >= 2:
        interval = cov_times[1] - cov_times[0]
    if interval < 1:
        interval = 15

    def _matches(activity_type):
        if activity_type in types_to_opt:
            return True
        for t in types_to_opt:
            if activity_type and activity_type.startswith(t):
                return True
        return False

    # Get day model rules for window constraints
    from app.demo_data import get_demo_day_models
    dm_rules_cache = {}
    for dm in get_demo_day_models():
        if dm.get("activities"):
            key = (dm.get("start_time"), dm.get("end_time"))
            dm_rules_cache[key] = dm["activities"]
    # Also check real DB day models
    try:
        from app.models import DayModel
        import json as _json
        for dm in org_scope(DayModel.query, DayModel).filter_by(is_active=True).all():
            acts = _json.loads(dm.activities_json) if dm.activities_json else []
            if acts:
                key = (dm.start_time, dm.end_time)
                dm_rules_cache[key] = acts
    except Exception:
        pass

    # Collect segments to reposition
    to_reposition = []
    already_placed = []

    for shift in shifts_data:
        s_s = _time_to_mins(shift.get("start", "00:00"))
        s_e = _time_to_mins(shift.get("end", "00:00"))
        for seg in shift.get("segments", []):
            if _matches(seg.get("type", "")):
                to_reposition.append((shift, seg, s_s, s_e))
            elif seg.get("type") != "on-call":
                if seg.get("start") and seg.get("end"):
                    already_placed.append((_time_to_mins(seg["start"]), _time_to_mins(seg["end"])))

    if not to_reposition:
        return jsonify({"success": True, "demo": True, "changes": [],
                        "message": "No break/lunch segments found to optimise"})

    changes = []
    for shift, seg, s_s, s_e in to_reposition:
        duration = seg.get("duration_mins") or 15
        seg_type = seg.get("type", "")

        # Find rule window from day model — match by type AND proximity
        dm_acts = dm_rules_cache.get((shift.get("start"), shift.get("end")), [])
        rule = None
        seg_current_mins = _time_to_mins(seg.get("start", "00:00"))
        seg_offset = seg_current_mins - s_s  # how far into shift

        def _act_matches_type(act_id, seg_t):
            """Check if activity_id matches segment type."""
            if act_id == seg_t or act_id.startswith(seg_t) or seg_t.startswith(act_id):
                return True
            # Try SegmentCode lookup for numeric IDs
            try:
                from app.models import SegmentCode
                sc = org_scope(SegmentCode.query, SegmentCode).filter_by(id=int(act_id)).first() if act_id.isdigit() else None
                if sc and (seg_t in sc.code.lower() or sc.code.lower().startswith(seg_t)):
                    return True
            except Exception:
                pass
            return False

        # Collect all matching rules, pick the one whose window center is closest
        # to the segment's current position (handles multiple breaks)
        candidates = []
        for act in dm_acts:
            act_id = str(act.get("activity_id", ""))
            if _act_matches_type(act_id, seg_type):
                # Calculate rule window midpoint relative to shift
                w_s = act.get("window_start_mins", 0)
                w_e = act.get("window_end_mins", w_s)
                if act.get("relative", True):
                    mid = (w_s + w_e) / 2
                else:
                    mid = (w_s + w_e) / 2 - s_s
                dist = abs(mid - seg_offset)
                candidates.append((dist, act))
        if candidates:
            candidates.sort(key=lambda x: x[0])
            rule = candidates[0][1]

        # Determine window
        if rule:
            relative = rule.get("relative", True)
            win_s = rule.get("window_start_mins", 0)
            win_e = rule.get("window_end_mins", win_s)
            if relative:
                win_s = s_s + win_s
                win_e = s_s + win_e
        else:
            win_s = s_s
            win_e = s_e

        win_s = max(win_s, s_s)
        win_e = min(win_e, s_e)
        if win_e - win_s < duration:
            continue

        # Find best slot by coverage surplus
        best_slot = None
        best_score = -9999

        t = win_s
        while t + duration <= win_e:
            min_surplus = 9999
            overlap_count = 0
            m = t
            while m < t + duration:
                cov = cov_map.get(m)
                if cov:
                    surplus = cov["sched"] - cov["req"]
                    for placed in already_placed:
                        if placed[0] <= m < placed[1]:
                            surplus -= 1
                    min_surplus = min(min_surplus, surplus)
                for placed in already_placed:
                    if placed[0] <= m < placed[1]:
                        overlap_count += 1
                m += interval
            if min_surplus == 9999:
                min_surplus = -overlap_count
            if min_surplus > best_score:
                best_score = min_surplus
                best_slot = t
            t += interval

        if best_slot is None:
            continue

        old_start = seg.get("start", "")
        old_end = seg.get("end", "")
        new_start = _mins_to_time(best_slot)
        new_end = _mins_to_time(best_slot + duration)

        already_placed.append((best_slot, best_slot + duration))

        if old_start == new_start and old_end == new_end:
            continue

        changes.append({
            "shift_id": shift.get("id"),
            "employee": shift.get("employee", ""),
            "type": seg_type,
            "old_start": old_start,
            "old_end": old_end,
            "new_start": new_start,
            "new_end": new_end,
            "coverage_impact": best_score,
        })

    return jsonify({"success": True, "demo": True, "changes": changes})


@scheduling_bp.route("/optimize-segments", methods=["POST"])
@supervisor_required
def optimize_segments():
    """
    Re-position break and lunch segments across shifts for a day to
    minimise coverage impact.  Reads existing flexible segments, removes
    them, then re-places them using a greedy best-surplus algorithm with
    stagger tracking so no two employees are on break at the same time
    when avoidable.

    POST JSON: {
        shift_ids: [int],                 # shifts to optimise
        coverage: [{time, required, scheduled, gap}],  # day's coverage
        activity_types: [str]             # which segment types to reposition
                                          #   default: ['break','lunch']
    }
    Returns {
        success: true,
        changes: [{shift_id, employee, type, old_start, old_end,
                   new_start, new_end, coverage_impact}]
    }
    """
    _u = get_current_user()
    is_demo = _u and _u.get("is_demo")
    try:
        payload = request.get_json(silent=True) or {}
        shift_ids = payload.get("shift_ids", [])
        coverage = payload.get("coverage", [])
        types_to_opt = set(payload.get("activity_types", ["break", "lunch"]))

        # Demo mode: optimize using shift data from the request payload
        if is_demo and payload.get("shifts"):
            return _optimize_demo_segments(payload)


        if not shift_ids:
            return jsonify({"success": False, "error": "No shifts selected"})

        # Build coverage map
        cov_map = {}
        for c in coverage:
            t = c.get("time", "")
            if len(t) >= 5:
                m = _time_to_mins(t[:5])
                cov_map[m] = {"req": c.get("required", 0), "sched": c.get("scheduled", 0)}

        cov_times = sorted(cov_map.keys())
        interval = 15
        if len(cov_times) >= 2:
            interval = cov_times[1] - cov_times[0]
        if interval < 1:
            interval = 15

        # Load shifts and their segments
        shifts = Schedule.query.filter(Schedule.id.in_(shift_ids)).all()
        if not shifts:
            return jsonify({"success": False, "error": "No matching shifts found"})

        def _matches_opt_type(activity_type):
            """Check if activity_type matches any type to optimise.
            'break_2' matches 'break', 'lunch_b' matches 'lunch', etc."""
            if activity_type in types_to_opt:
                return True
            # Check base type: strip trailing _N, _suffix
            for t in types_to_opt:
                if activity_type and activity_type.startswith(t):
                    return True
            return False

        # Collect all segments that we'll reposition, and track ones we won't
        # move (so they count as "already placed" for coverage)
        to_reposition = []   # [(shift, segment, shift_start_min, shift_end_min)]
        fixed_placed = []    # [(start_min, end_min)]

        for shift in shifts:
            s_start = shift.shift_start
            s_end = shift.shift_end
            if not s_start or not s_end:
                continue
            s_s = s_start.hour * 60 + s_start.minute
            s_e = s_end.hour * 60 + s_end.minute

            for seg in shift.segments:
                if _matches_opt_type(seg.activity_type):
                    to_reposition.append((shift, seg, s_s, s_e))
                elif seg.activity_type != "on-call":
                    # Fixed segments (meetings, training, etc.) reduce coverage
                    if seg.start_time and seg.end_time:
                        fs = seg.start_time.hour * 60 + seg.start_time.minute
                        fe = seg.end_time.hour * 60 + seg.end_time.minute
                        fixed_placed.append((fs, fe))

        if not to_reposition:
            return jsonify({"success": True, "changes": [],
                            "message": "No break/lunch segments found to optimise"})

        # Get segment rules — prefer day model activities_json, fall back to engine rules
        from app.scheduling.engine import _get_segment_rules
        from app.models import DayModel
        import json as _json

        # Load all day models and index by (start_time, end_time, planning_unit_id)
        _dm_cache = {}  # (start, end, pu_id) -> [{activity rule}]
        for dm in org_scope(DayModel.query, DayModel).filter_by(is_active=True).all():
            acts = _json.loads(dm.activities_json) if dm.activities_json else []
            if acts:
                key = (dm.start_time, dm.end_time, dm.planning_unit_id)
                _dm_cache[key] = acts

        # Build lookup: find SegmentCode name by id for matching activity_type
        from app.models import SegmentCode
        _code_by_id = {}
        for sc in org_scope(SegmentCode.query, SegmentCode).all():
            _code_by_id[str(sc.id)] = sc.code
            _code_by_id[sc.code] = sc.code

        _rules_cache = {}

        def _rules_for_shift(shift):
            """Return list of rules for a shift, using day model windows first.
            Multiple rules with the same type (e.g. two breaks) are kept separate."""
            cache_key = (shift.shift_start, shift.shift_end, shift.planning_unit_id, shift.shift_type)
            if cache_key in _rules_cache:
                return _rules_cache[cache_key]

            rules_list = []

            # Try to match a day model by shift times
            s_str = shift.shift_start.strftime("%H:%M") if shift.shift_start else ""
            e_str = shift.shift_end.strftime("%H:%M") if shift.shift_end else ""

            # Try with PU, then without
            dm_acts = _dm_cache.get((s_str, e_str, shift.planning_unit_id))
            if not dm_acts:
                dm_acts = _dm_cache.get((s_str, e_str, None))

            if dm_acts:
                for act in dm_acts:
                    act_id = str(act.get("activity_id", ""))
                    act_type = _code_by_id.get(act_id, act_id)
                    rules_list.append({
                        "type": act_type,
                        "offset_mins": act.get("offset_mins") or act.get("window_start_mins", 0),
                        "duration_mins": act.get("duration_mins", 15),
                        "is_flexible": True,
                        "window_start_mins": act.get("window_start_mins", 0),
                        "window_end_mins": act.get("window_end_mins", 0),
                        "interval_mins": act.get("interval_mins"),
                        "relative": act.get("relative", True),
                    })
            else:
                # Fall back to engine segment rules
                rules_list = list(_get_segment_rules(shift.shift_type or "full"))

            _rules_cache[cache_key] = rules_list
            return rules_list

        # Build per-shift fixed segments (meetings, training, etc.) that must not overlap
        shift_fixed = {}  # shift.id -> [(start_min, end_min)]
        for shift in shifts:
            fixed = []
            for seg in shift.segments:
                if seg.activity_type not in types_to_opt and seg.activity_type != "on-call":
                    if seg.start_time and seg.end_time:
                        fs = seg.start_time.hour * 60 + seg.start_time.minute
                        fe = seg.end_time.hour * 60 + seg.end_time.minute
                        fixed.append((fs, fe))
            shift_fixed[shift.id] = fixed
            if fixed:
                emp = shift.employee
                log.info(f"Optimizer: shift {shift.id} ({emp.full_name if emp else '?'}) "
                         f"has {len(fixed)} fixed segments: {fixed}")

        # Greedy placement: process each segment, find best slot
        already_placed = list(fixed_placed)
        changes = []

        for shift, seg, s_s, s_e in to_reposition:
            duration = seg.duration_mins or 15
            rules_list = _rules_for_shift(shift)
            seg_start_min = (seg.start_time.hour * 60 + seg.start_time.minute) if seg.start_time else s_s
            seg_offset = seg_start_min - s_s  # how far into the shift

            # Find the best-matching rule by type similarity AND proximity
            rule = None
            seg_base = (seg.activity_type or "").rstrip("_0123456789")
            candidates = []
            for r in rules_list:
                rtype = r.get("type", "")
                r_base = rtype.rstrip("_0123456789")
                if (rtype == seg.activity_type or r_base == seg_base
                        or rtype.startswith(seg.activity_type or "~~")
                        or (seg.activity_type or "~~").startswith(rtype)):
                    # Score by how close this rule's window midpoint is to the segment
                    w_s = r.get("window_start_mins", 0)
                    w_e = r.get("window_end_mins", w_s)
                    if r.get("relative", True):
                        mid = (w_s + w_e) / 2
                    else:
                        mid = (w_s + w_e) / 2 - s_s
                    dist = abs(mid - seg_offset)
                    candidates.append((dist, r))
            if candidates:
                candidates.sort(key=lambda x: x[0])
                rule = candidates[0][1]

            # Determine window: use rule window (relative to shift start or absolute),
            # or fall back to full shift
            if rule and rule.get("is_flexible"):
                if rule.get("relative", True):
                    win_s = s_s + (rule.get("window_start_mins", 0))
                    win_e = s_s + (rule.get("window_end_mins", s_e - s_s))
                else:
                    # Absolute clock minutes
                    win_s = rule.get("window_start_mins", s_s)
                    win_e = rule.get("window_end_mins", s_e)
            else:
                # Non-flexible segment — still try to optimise within
                # a ±30 minute window of its current position
                if seg.start_time:
                    cur_start = seg.start_time.hour * 60 + seg.start_time.minute
                    win_s = max(s_s, cur_start - 30)
                    win_e = min(s_e, cur_start + 30 + duration)
                else:
                    win_s = s_s
                    win_e = s_e

            # Clamp to shift bounds
            win_s = max(win_s, s_s)
            win_e = min(win_e, s_e)
            if win_e - win_s < duration:
                continue  # can't fit

            # Find best slot
            best_slot = None
            best_score = -9999

            t = win_s
            while t + duration <= win_e:
                # Skip slots that overlap fixed segments on this shift
                overlaps_fixed = False
                for fs, fe in shift_fixed.get(shift.id, []):
                    if t < fe and t + duration > fs:
                        overlaps_fixed = True
                        break
                if overlaps_fixed:
                    t += interval
                    continue

                min_surplus = 9999
                overlap_count = 0
                m = t
                while m < t + duration:
                    cov = cov_map.get(m)
                    if cov:
                        surplus = cov["sched"] - cov["req"]
                        for placed in already_placed:
                            if placed[0] <= m < placed[1]:
                                surplus -= 1
                        min_surplus = min(min_surplus, surplus)
                    # Count overlaps with already-placed segments even without coverage
                    for placed in already_placed:
                        if placed[0] <= m < placed[1]:
                            overlap_count += 1
                    m += interval
                if min_surplus == 9999:
                    # No coverage data — use negative overlap count to spread breaks apart
                    min_surplus = -overlap_count
                if min_surplus > best_score:
                    best_score = min_surplus
                    best_slot = t
                t += interval

            if best_slot is None:
                continue

            old_start = seg.start_time.strftime("%H:%M") if seg.start_time else ""
            old_end = seg.end_time.strftime("%H:%M") if seg.end_time else ""
            new_start_str = _mins_to_time(best_slot)
            new_end_str = _mins_to_time(best_slot + duration)

            already_placed.append((best_slot, best_slot + duration))

            # Skip no-op changes (same position)
            if old_start == new_start_str and old_end == new_end_str:
                continue

            # Update the segment in the DB
            import datetime as _dt
            seg.start_time = _dt.time(best_slot // 60, best_slot % 60)
            seg.end_time = _dt.time((best_slot + duration) // 60, (best_slot + duration) % 60)

            emp = shift.employee
            changes.append({
                "shift_id": shift.id,
                "segment_id": seg.id,
                "employee": emp.full_name if emp else f"ID {shift.employee_id}",
                "type": seg.activity_type,
                "old_start": old_start,
                "old_end": old_end,
                "new_start": new_start_str,
                "new_end": new_end_str,
                "coverage_impact": best_score,
            })

        db.session.commit()
        log.info(f"Optimizer: {len(changes)} changes made out of {len(to_reposition)} segments")
        for c in changes:
            log.info(f"  {c['employee']} {c['type']}: {c['old_start']}-{c['old_end']} -> {c['new_start']}-{c['new_end']}")
        return jsonify({"success": True, "changes": changes})

    except Exception as e:
        db.session.rollback()
        log.exception("Optimize segments error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/mass-segment/cross-lob-shifts", methods=["POST"])
@supervisor_required
def mass_segment_cross_lob_shifts():
    """
    Fetch shifts across multiple LOBs for a given date, for the cross-LOB mass update.

    POST JSON: { lobs: [str], date: 'YYYY-MM-DD' }
    Returns { shifts: [{id, employee, start, end, lob}], coverage: {...} }
    """
    try:
        payload = request.get_json(silent=True) or {}
        lobs = payload.get("lobs", [])
        date_str = payload.get("date", "")
        if not lobs or not date_str:
            return jsonify({"success": False, "error": "LOBs and date are required"})

        import datetime as _dt
        target_date = _dt.datetime.strptime(date_str, "%Y-%m-%d").date()

        from app.models import PlanningUnit
        # Get planning unit IDs for the requested LOBs
        pu_ids = []
        for lob_name in lobs:
            pu = org_scope_pu().filter(db.func.lower(PlanningUnit.name) == lob_name.lower()).first()
            if pu:
                pu_ids.append(pu.id)

        if not pu_ids:
            return jsonify({"success": True, "shifts": []})

        # Find all scheduled shifts on the target date for those planning units
        shifts = Schedule.query.filter(
            Schedule.schedule_date == target_date,
            Schedule.planning_unit_id.in_(pu_ids),
            Schedule.shift_type.in_(["scheduled", "regular"]),
        ).all()

        results = []
        for s in shifts:
            emp = s.employee
            pu = org_get(PlanningUnit, s.planning_unit_id, allow_none=True) if s.planning_unit_id else None
            results.append({
                "id": s.id,
                "employee": emp.full_name if emp else f"ID {s.employee_id}",
                "start": s.shift_start.strftime("%H:%M") if s.shift_start else "",
                "end": s.shift_end.strftime("%H:%M") if s.shift_end else "",
                "lob": pu.name if pu else "Unknown",
                "team_lead": emp.team_lead if emp and emp.team_lead else "",
            })

        # Also build aggregated coverage data for the day across all requested LOBs
        coverage = []
        try:
            from app.models import RequirementInterval
            reqs = RequirementInterval.query.filter(
                RequirementInterval.interval_date == target_date,
                RequirementInterval.planning_unit_id.in_(pu_ids),
            ).all()
            # Aggregate by time
            cov_map = {}
            for r in reqs:
                t_str = r.interval_time.strftime("%H:%M") if r.interval_time else ""
                if t_str not in cov_map:
                    cov_map[t_str] = {"time": t_str, "required": 0, "scheduled": 0}
                cov_map[t_str]["required"] += r.required or 0
                cov_map[t_str]["scheduled"] += r.scheduled or 0
            coverage = sorted(cov_map.values(), key=lambda x: x["time"])
        except Exception as e:
            log.warning("Coverage data unavailable: %s", e)

        return jsonify({"success": True, "shifts": results, "coverage": coverage})

    except Exception as e:
        log.exception("Cross-LOB shifts error")
        return jsonify({"success": False, "error": str(e)})


# ═══════════════════════════════════════════════════════════════
# BULK SHIFT EDITING
# ═══════════════════════════════════════════════════════════════

@scheduling_bp.route("/bulk-edit", methods=["POST"])
@supervisor_required
def bulk_edit():
    """
    Apply the same change to multiple shifts at once.

    POST JSON: {
        shift_ids: [int],
        action: "change_time" | "change_activity" | "remove_shifts" | "add_day_off",
        params: {
            // for change_time:
            new_start: "HH:MM",
            new_end: "HH:MM",
            // for change_activity:
            activity_type: str,
            activity_start: "HH:MM",
            activity_end: "HH:MM",
            notes: str,
        }
    }
    """
    _u = get_current_user()
    if _u and _u.get("is_demo"):
        return jsonify({"success": True, "demo": True,
                        "message": "Demo mode — changes not saved",
                        "affected": 0})
    try:
        payload = request.get_json(silent=True) or {}
        shift_ids = payload.get("shift_ids", [])
        action = payload.get("action", "")
        params = payload.get("params", {})

        if not shift_ids:
            return jsonify({"success": False, "error": "No shifts selected"})
        if not action:
            return jsonify({"success": False, "error": "No action specified"})

        shifts = Schedule.query.filter(Schedule.id.in_(shift_ids)).all()
        if not shifts:
            return jsonify({"success": False, "error": "No matching shifts found"})

        affected = 0

        if action == "change_time":
            new_start = _parse_time(params.get("new_start"))
            new_end = _parse_time(params.get("new_end"))
            if not new_start or not new_end:
                return jsonify({"success": False, "error": "Start and end times required"})
            for s in shifts:
                s.shift_start = new_start
                s.shift_end = new_end
                s.hours = _time_diff_hours(new_start, new_end)
                affected += 1

        elif action == "change_activity":
            act_type = params.get("activity_type", "break")
            act_start = _parse_time(params.get("activity_start"))
            act_end = _parse_time(params.get("activity_end"))
            notes = params.get("notes", "")
            if not act_start or not act_end:
                return jsonify({"success": False, "error": "Activity start/end required"})
            dur = (act_end.hour * 60 + act_end.minute) - (act_start.hour * 60 + act_start.minute)
            for s in shifts:
                seg = ShiftSegment(
                    schedule_id=s.id,
                    activity_type=act_type,
                    start_time=act_start,
                    end_time=act_end,
                    duration_mins=dur,
                    notes=notes,
                )
                db.session.add(seg)
                affected += 1

        elif action == "remove_shifts":
            for s in shifts:
                # Remove segments first
                ShiftSegment.query.filter_by(schedule_id=s.id).delete()
                db.session.delete(s)
                affected += 1

        elif action == "add_day_off":
            for s in shifts:
                s.shift_type = "day_off"
                s.shift_start = None
                s.shift_end = None
                s.hours = 0
                # Remove segments
                ShiftSegment.query.filter_by(schedule_id=s.id).delete()
                affected += 1

        else:
            return jsonify({"success": False, "error": f"Unknown action: {action}"})

        db.session.commit()
        return jsonify({"success": True, "affected": affected})

    except Exception as e:
        db.session.rollback()
        log.exception("Bulk edit error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/score", methods=["POST"])
@supervisor_required
def get_schedule_score():
    """
    Score the current schedule.

    POST JSON: { days: [{date, shifts: [...], coverage: [...]}] }
    OR: { schedule_date: "YYYY-MM-DD", lob: "..." } to score from DB
    """
    try:
        from app.scheduling.engine import score_schedule
        from app.models import PlanningUnit
        payload = request.get_json(silent=True) or {}

        days_data = payload.get("days")
        if days_data:
            result = score_schedule(days_data, payload.get("lob"))
            return jsonify({"success": True, "score": result})

        # Score from DB
        lob = payload.get("lob")
        start = payload.get("start_date")
        end = payload.get("end_date")
        if not lob or not start:
            return jsonify({"success": False, "error": "Provide days data or lob+start_date"})

        start_dt = datetime.datetime.strptime(start, "%Y-%m-%d").date()
        end_dt = datetime.datetime.strptime(end or start, "%Y-%m-%d").date()

        # Load saved schedule
        pu = org_scope_pu().filter_by(name=lob).first()
        sched_filter = [
            Schedule.schedule_date >= start_dt,
            Schedule.schedule_date <= end_dt,
        ]
        if pu:
            sched_filter.append(Schedule.planning_unit_id == pu.id)
        schedules = Schedule.query.filter(*sched_filter).all()

        if not schedules:
            return jsonify({"success": False, "error": "No saved schedule found"})

        # Group by date
        by_date = defaultdict(list)
        for s in schedules:
            d = s.schedule_date.strftime("%Y-%m-%d")
            emp = s.employee
            by_date[d].append({
                "employee": emp.full_name if emp else "",
                "employee_id": emp.employee_id if emp else "",
                "start": s.shift_start.strftime("%H:%M") if s.shift_start else "08:00",
                "end": s.shift_end.strftime("%H:%M") if s.shift_end else "16:30",
                "hours": s.hours or 0,
                "type": s.shift_type or "full",
                "effectiveness": 1.0,
            })

        days = []
        for date_str in sorted(by_date.keys()):
            days.append({
                "date": date_str,
                "shifts": by_date[date_str],
                "coverage": [],  # would need requirements to fill
            })

        result = score_schedule(days, lob)
        return jsonify({"success": True, "score": result})

    except Exception as e:
        log.exception("Score error")
        return jsonify({"success": False, "error": str(e)})


@scheduling_bp.route("/publish", methods=["POST"])
@supervisor_required
def publish_schedule():
    """Publish a week's schedule — sends in-app notifications to affected agents."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    payload = request.get_json(silent=True) or {}
    lob = payload.get("lob")
    start = payload.get("start_date")
    end = payload.get("end_date")

    if not start:
        return jsonify(success=False, error="start_date is required")

    try:
        start_dt = datetime.datetime.strptime(start, "%Y-%m-%d").date()
        end_dt = datetime.datetime.strptime(end or start, "%Y-%m-%d").date()
    except ValueError:
        return jsonify(success=False, error="Invalid date format")

    from app.models import db, Schedule, Employee, PlanningUnit, Notification, User

    q = Schedule.query.filter(
        Schedule.schedule_date >= start_dt,
        Schedule.schedule_date <= end_dt,
    )
    if lob:
        pu = org_scope_pu().filter_by(name=lob).first()
        if pu:
            q = q.filter_by(planning_unit_id=pu.id)

    schedules = q.all()
    if not schedules:
        return jsonify(success=False, error="No schedules found for this period")

    # Collect unique employee IDs
    emp_ids = set(s.employee_id for s in schedules)
    notified = 0

    for emp_id in emp_ids:
        emp = org_get(Employee, emp_id, allow_none=True)
        if not emp:
            continue
        # Find the user account linked to this employee
        linked_user = User.query.filter_by(employee_id=emp.id).first()
        if not linked_user:
            continue
        notif = Notification(
            user_id=linked_user.id,
            category="schedule",
            title="Schedule Published",
            message=f"Your schedule for {start_dt.strftime('%b %d')} – {end_dt.strftime('%b %d')} has been published.",
            link="/portal/",
        )
        db.session.add(notif)
        notified += 1

    # Audit trail
    from app.utils.audit import log_audit
    log_audit("schedule_published",
              detail=f"{lob or 'All'} {start} to {end or start}, {len(schedules)} shifts, {notified} notified",
              entity_type="schedule")

    db.session.commit()
    return jsonify(success=True, notified=notified, total_shifts=len(schedules))


# ═══════════════════════════════════════════════════════════════
# SHIFT BIDDING — PAGE + API ENDPOINTS
# ═══════════════════════════════════════════════════════════════

@scheduling_bp.route("/bidding")
@supervisor_required
def bidding_page():
    """Dedicated Shift Bidding page."""
    user = get_current_user()
    if user and user.get("is_demo"):
        from app.demo_data import DEMO_LOBS
        return render_template("scheduling/bidding.html",
                               lobs=list(DEMO_LOBS))
    from app.models import PlanningUnit
    lobs = [pu.name for pu in org_scope_pu().filter_by(is_active=True).order_by(PlanningUnit.name).all()]
    return render_template("scheduling/bidding.html",
                           lobs=lobs)

@scheduling_bp.route("/bidding/generate", methods=["POST"])
@supervisor_required
def bidding_generate():
    """Generate shift slots for bidding based on LOB hours and employee contracts.
    Unlike regular scheduling which needs requirements data, this builds shifts
    from operating hours and employee availability — designed for future weeks
    where no forecast exists yet."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    if user.get("is_demo"):
        from app.demo_data import get_demo_bidding_shifts
        return jsonify(success=True, shifts=get_demo_bidding_shifts(0),
                       message="Demo: shifts generated", count=20)

    payload = request.get_json(silent=True) or {}
    lob_name = (payload.get("lob") or "").strip()
    start_str = payload.get("start_date")
    end_str = payload.get("end_date")

    if not lob_name or not start_str or not end_str:
        return jsonify(success=False, error="LOB, start_date, and end_date are required")

    try:
        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()
    except ValueError:
        return jsonify(success=False, error="Invalid date format")

    if (end_date - start_date).days > 42:
        return jsonify(success=False, error="Max 6 weeks per bidding generation")

    try:
        from app.models import PlanningUnit, LOBSetting, EmployeePlanningUnit, PTOEntry
        pu = org_scope_pu().filter(
            db.func.lower(PlanningUnit.name) == lob_name.lower()
        ).first()
        if not pu:
            return jsonify(success=False, error=f"Planning unit '{lob_name}' not found")

        # Get operating hours
        lob_set = pu.lob_setting
        default_shift_hrs = lob_set.default_shift_hrs if lob_set else 8.0

        # Get active employees in this LOB
        direct_ids = {e.id for e in org_scope_emp().filter(
            Employee.planning_unit_id == pu.id, Employee.status == "Active"
        ).all()}
        assigned_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
            EmployeePlanningUnit.planning_unit_id == pu.id
        ).all()}
        all_emp_ids = list(direct_ids | assigned_ids)
        employees = org_scope_emp().filter(
            Employee.id.in_(all_emp_ids), Employee.status == "Active"
        ).all() if all_emp_ids else []

        log.info(f"Bidding generate: {lob_name} ({start_date} to {end_date}), "
                 f"PU id={pu.id}, LOB setting={'yes' if lob_set else 'NO'}, "
                 f"employees found: {len(employees)}")

        if not employees:
            return jsonify(success=False,
                           error=f"No active employees found in {lob_name}. "
                                 f"Check that employees are assigned to this planning unit.")

        # Get PTO entries for the date range
        pto_dates = {}  # {emp_id: set of dates}
        ptos = PTOEntry.query.filter(
            PTOEntry.employee_id.in_([e.id for e in employees]),
            PTOEntry.start_date <= end_date,
            PTOEntry.end_date >= start_date,
            PTOEntry.approval_status == "approved"
        ).all()
        for p in ptos:
            d = max(p.start_date, start_date)
            while d <= min(p.end_date, end_date):
                pto_dates.setdefault(p.employee_id, set()).add(d)
                d += datetime.timedelta(days=1)

        # Clear any existing generated schedules for this range/LOB
        existing_ids = [s.id for s in Schedule.query.filter(
            Schedule.planning_unit_id == pu.id,
            Schedule.schedule_date >= start_date,
            Schedule.schedule_date <= end_date,
        ).all()]
        if existing_ids:
            from app.models import ShiftSegment
            ShiftSegment.query.filter(ShiftSegment.schedule_id.in_(existing_ids)).delete(synchronize_session=False)
            Schedule.query.filter(Schedule.id.in_(existing_ids)).delete(synchronize_session=False)

        # Count available employees per day to determine how many slots to create
        def _available_count(date_obj, emps, pto_map):
            count = 0
            dow = date_obj.weekday()
            for emp in emps:
                if emp.id in pto_map and date_obj in pto_map[emp.id]:
                    continue
                days_pw = emp.days_per_week or 5
                if days_pw < 7:
                    off_days = set()
                    seed = emp.id % 7
                    for i in range(7 - days_pw):
                        off_days.add((seed + i) % 7)
                    if dow in off_days:
                        continue
                count += 1
            return count

        # Generate UNASSIGNED shift slots day by day
        # Slots have no employee — agents bid on them, then lottery assigns
        shifts_created = []
        d = start_date
        while d <= end_date:
            dow = d.weekday()
            if lob_set:
                op_start, op_end = lob_set.get_hours_for_day(dow)
            else:
                op_start, op_end = "08:00", "22:00"

            if not op_start or not op_end:
                d += datetime.timedelta(days=1)
                continue

            op_start_mins = int(op_start.split(":")[0]) * 60 + int(op_start.split(":")[1])
            op_end_mins = int(op_end.split(":")[0]) * 60 + int(op_end.split(":")[1])
            if op_end_mins <= op_start_mins:
                op_end_mins += 1440  # overnight

            shift_len_mins = int(default_shift_hrs * 60)

            # Build staggered start times across the operating window
            stagger = 30
            start_times = []
            t = op_start_mins
            while t + shift_len_mins <= op_end_mins:
                start_times.append(t)
                t += stagger
            if not start_times:
                start_times = [op_start_mins]

            # Number of slots = number of available employees for this day
            num_slots = _available_count(d, employees, pto_dates)

            # Distribute slots across staggered start times
            for slot_i in range(num_slots):
                s_mins = start_times[slot_i % len(start_times)]
                e_mins = s_mins + shift_len_mins
                s_time = datetime.time(s_mins // 60, s_mins % 60)
                e_hr = (e_mins // 60) % 24
                e_min = e_mins % 60
                e_time = datetime.time(e_hr, e_min)
                hrs = round(shift_len_mins / 60, 1)

                # Create UNASSIGNED slot — employee_id=None, status='open'
                sched = Schedule(
                    employee_id=None,
                    planning_unit_id=pu.id,
                    schedule_date=d,
                    shift_start=s_time,
                    shift_end=e_time,
                    shift_type="full",
                    hours=hrs,
                    status="open",
                    source="bidding",
                )
                db.session.add(sched)
                shifts_created.append({
                    "employee": "",
                    "employee_id": "",
                    "date": d.isoformat(),
                    "start": s_time.strftime("%H:%M"),
                    "end": e_time.strftime("%H:%M"),
                    "hours": hrs,
                    "status": "open",
                })

            d += datetime.timedelta(days=1)

        # Auto-create a bidding window (or reuse existing one for same PU/date range)
        from app.models import BiddingWindow
        existing_bw = BiddingWindow.query.filter_by(
            planning_unit_id=pu.id,
            start_date=start_date,
            end_date=end_date,
        ).first()
        if existing_bw:
            db.session.commit()
            log.info(f"Bidding generate complete: {len(shifts_created)} shifts for {lob_name}, reusing window {existing_bw.id}")
            return jsonify(success=True, shifts=shifts_created,
                           count=len(shifts_created),
                           window_id=existing_bw.id,
                           message=f"Generated {len(shifts_created)} shifts for {lob_name}. Existing bidding window reused.")
        default_deadline = datetime.datetime.utcnow() + datetime.timedelta(days=3)
        bw = BiddingWindow(
            planning_unit_id=pu.id,
            start_date=start_date,
            end_date=end_date,
            deadline=default_deadline,
            status="bidding_open",
            rotation_seed=0,
            created_by=user.get("id"),
        )
        db.session.add(bw)
        db.session.commit()
        log.info(f"Bidding generate complete: {len(shifts_created)} shifts for {lob_name}, window {bw.id} created")
        return jsonify(success=True, shifts=shifts_created,
                       count=len(shifts_created),
                       window_id=bw.id,
                       message=f"Generated {len(shifts_created)} shifts for {lob_name}. Bidding is now open (deadline: 3 days).")

    except Exception as e:
        db.session.rollback()
        log.exception("Bidding generate failed")
        return jsonify(success=False, error=str(e))


@scheduling_bp.route("/bidding/open", methods=["POST"])
@supervisor_required
def bidding_open():
    """Open a bidding window for a generated schedule range."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    if user.get("is_demo"):
        return jsonify(success=True, window_id=901,
                       message="Demo: bidding window opened")

    payload = request.get_json(silent=True) or {}
    lob = payload.get("lob")
    start = payload.get("start_date")
    end = payload.get("end_date")
    deadline_str = payload.get("deadline")

    if not start or not end or not deadline_str:
        return jsonify(success=False, error="start_date, end_date, and deadline are required")

    try:
        start_dt = datetime.datetime.strptime(start, "%Y-%m-%d").date()
        end_dt = datetime.datetime.strptime(end, "%Y-%m-%d").date()
        deadline_dt = datetime.datetime.fromisoformat(deadline_str)
    except ValueError:
        return jsonify(success=False, error="Invalid date format")

    from app.models import PlanningUnit, BiddingWindow

    pu = None
    if lob and lob.lower() != "all":
        pu = org_scope_pu().filter(db.func.lower(PlanningUnit.name) == lob.lower()).first()
        if not pu:
            return jsonify(success=False, error=f"Planning unit '{lob}' not found")

    # Check schedules exist for this range
    q = Schedule.query.filter(
        Schedule.schedule_date >= start_dt,
        Schedule.schedule_date <= end_dt,
    )
    if pu:
        q = q.filter(Schedule.planning_unit_id == pu.id)
    if q.count() == 0:
        return jsonify(success=False, error="No generated schedules found for this range")

    # Check for existing open window
    existing = BiddingWindow.query.filter(
        BiddingWindow.start_date == start_dt,
        BiddingWindow.end_date == end_dt,
        BiddingWindow.status.in_(["bidding_open", "bidding_closed", "lottery_complete"]),
    )
    if pu:
        existing = existing.filter(BiddingWindow.planning_unit_id == pu.id)
    if existing.first():
        return jsonify(success=False, error="A bidding window already exists for this range")

    try:
        window = BiddingWindow(
            planning_unit_id=pu.id if pu else None,
            start_date=start_dt,
            end_date=end_dt,
            deadline=deadline_dt,
            status="bidding_open",
            created_by=user.get("id"),
        )
        db.session.add(window)
        db.session.commit()
        return jsonify(success=True, window_id=window.id)
    except Exception as e:
        db.session.rollback()
        log.exception("Error opening bidding window")
        return jsonify(success=False, error=str(e))


@scheduling_bp.route("/bidding/close", methods=["POST"])
@supervisor_required
def bidding_close():
    """Close bidding early."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    if user.get("is_demo"):
        return jsonify(success=True, message="Demo: bidding closed")

    payload = request.get_json(silent=True) or {}
    window_id = payload.get("window_id")
    if not window_id:
        return jsonify(success=False, error="window_id is required")

    from app.models import BiddingWindow
    window = org_get(BiddingWindow, window_id, allow_none=True)
    if not window:
        return jsonify(success=False, error="Window not found")
    if window.status != "bidding_open":
        return jsonify(success=False, error=f"Window is '{window.status}', not bidding_open")

    try:
        window.status = "bidding_closed"
        db.session.commit()
        return jsonify(success=True)
    except Exception as e:
        db.session.rollback()
        return jsonify(success=False, error=str(e))


@scheduling_bp.route("/bidding/status", methods=["GET"])
@supervisor_required
def bidding_status():
    """Get bidding window status for a LOB/date range."""
    user = get_current_user()
    if not user:
        return jsonify(success=False, error="Unauthorized"), 401

    if user.get("is_demo"):
        from app.demo_data import get_demo_bidding_windows
        windows = get_demo_bidding_windows()
        lob = request.args.get("lob", "")
        start = request.args.get("start_date", "")
        end = request.args.get("end_date", "")
        # Return the first matching or open window
        for w in windows:
            if (not start or w["start_date"] == start) and (not end or w["end_date"] == end):
                return jsonify(success=True, window=w)
        return jsonify(success=True, window=None)

    lob = request.args.get("lob", "")
    start = request.args.get("start_date", "")
    end = request.args.get("end_date", "")

    if not start or not end:
        return jsonify(success=False, error="start_date and end_date required")

    try:
        start_dt = datetime.datetime.strptime(start, "%Y-%m-%d").date()
        end_dt = datetime.datetime.strptime(end, "%Y-%m-%d").date()
    except ValueError:
        return jsonify(success=False, error="Invalid date format")

    from app.models import PlanningUnit, BiddingWindow, ShiftPreference

    q = BiddingWindow.query.filter(
        BiddingWindow.start_date == start_dt,
        BiddingWindow.end_date == end_dt,
    )
    if lob and lob.lower() != "all":
        pu = org_scope_pu().filter(db.func.lower(PlanningUnit.name) == lob.lower()).first()
        if pu:
            q = q.filter(BiddingWindow.planning_unit_id == pu.id)

    window = q.order_by(BiddingWindow.created_at.desc()).first()
    if not window:
        return jsonify(success=True, window=None)

    bid_count = ShiftPreference.query.filter_by(bidding_window_id=window.id).count()
    bidder_count = db.session.query(db.func.count(db.distinct(ShiftPreference.employee_id))).filter_by(
        bidding_window_id=window.id).scalar() or 0

    result = window.to_dict()
    result["bid_count"] = bid_count
    result["bidder_count"] = bidder_count
    return jsonify(success=True, window=result)


@scheduling_bp.route("/bidding/lottery", methods=["POST"])
@supervisor_required
def bidding_lottery():
    """Run the fair lottery to assign shifts from preferences."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    if user.get("is_demo"):
        return jsonify(success=True, assigned=5, unassigned=1,
                       message="Demo: lottery complete")

    payload = request.get_json(silent=True) or {}
    window_id = payload.get("window_id")
    if not window_id:
        return jsonify(success=False, error="window_id is required")

    from app.models import BiddingWindow, ShiftPreference

    window = org_get(BiddingWindow, window_id, allow_none=True)
    if not window:
        return jsonify(success=False, error="Window not found")
    if window.status not in ("bidding_open", "bidding_closed"):
        return jsonify(success=False, error=f"Window status is '{window.status}', must be bidding_open or bidding_closed")

    try:
        prefs = ShiftPreference.query.filter_by(bidding_window_id=window.id).all()
        if not prefs:
            window.status = "lottery_complete"
            db.session.commit()
            return jsonify(success=True, assigned=0, unassigned=0,
                           message="No bids submitted — lottery complete")

        # Group preferences by DATE, then by employee within each date
        # Each pref's schedule has a date — look it up
        sched_cache = {}
        for p in prefs:
            if p.schedule_id not in sched_cache:
                s = org_get(Schedule, p.schedule_id, allow_none=True)
                sched_cache[p.schedule_id] = s

        # date_str -> { employee_id -> [pref sorted by rank] }
        day_emp_prefs = {}
        for p in prefs:
            s = sched_cache.get(p.schedule_id)
            if not s:
                continue
            d = s.schedule_date.strftime("%Y-%m-%d")
            day_emp_prefs.setdefault(d, {}).setdefault(p.employee_id, []).append(p)

        # Sort each employee's prefs by rank within each day
        for d in day_emp_prefs:
            for eid in day_emp_prefs[d]:
                day_emp_prefs[d][eid].sort(key=lambda p: p.preference_rank)

        assigned_count = 0
        unassigned_count = 0

        # Run lottery per day
        for date_str in sorted(day_emp_prefs.keys()):
            emp_prefs_today = day_emp_prefs[date_str]
            emp_ids = list(emp_prefs_today.keys())
            emp_count = len(emp_ids)
            if not emp_count:
                continue

            # Rotation order — rotate by seed so it's fair across windows
            emp_ids.sort(key=lambda eid: (eid + window.rotation_seed) % max(emp_count, 1))

            assigned_today = set()  # schedule_ids already taken today
            assigned_emps = set()   # employees who got a shift today

            for eid in emp_ids:
                got_one = False
                for pref in emp_prefs_today[eid]:
                    if pref.schedule_id not in assigned_today:
                        # Assign this shift to this employee
                        pref.status = "assigned"
                        assigned_today.add(pref.schedule_id)
                        assigned_emps.add(eid)
                        assigned_count += 1

                        # Actually update the Schedule record
                        sched = sched_cache[pref.schedule_id]
                        sched.employee_id = eid
                        sched.status = "scheduled"
                        got_one = True
                        break
                if not got_one:
                    unassigned_count += 1
                # Mark remaining prefs for this employee/day as not_assigned
                for pref in emp_prefs_today[eid]:
                    if pref.status != "assigned":
                        pref.status = "not_assigned"

        window.status = "lottery_complete"
        window.rotation_seed += 1
        db.session.commit()

        return jsonify(success=True, assigned=assigned_count, unassigned=unassigned_count)
    except Exception as e:
        db.session.rollback()
        log.exception("Lottery error")
        return jsonify(success=False, error=str(e))


@scheduling_bp.route("/bidding/reset", methods=["POST"])
@supervisor_required
def bidding_reset():
    """Reset lottery — unassign employees from bidding shifts and reopen the window."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    if user.get("is_demo"):
        return jsonify(success=True, message="Demo: lottery reset")

    payload = request.get_json(silent=True) or {}
    window_id = payload.get("window_id")
    if not window_id:
        return jsonify(success=False, error="window_id is required")

    from app.models import BiddingWindow, ShiftPreference

    window = org_get(BiddingWindow, window_id, allow_none=True)
    if not window:
        return jsonify(success=False, error="Window not found")
    if window.status not in ("lottery_complete", "bidding_closed"):
        return jsonify(success=False, error=f"Window status is '{window.status}', nothing to reset")

    try:
        # Unassign employees from bidding shifts in this window's range
        scheds = Schedule.query.filter(
            Schedule.schedule_date >= window.start_date,
            Schedule.schedule_date <= window.end_date,
            Schedule.source == "bidding",
        )
        if window.planning_unit_id:
            scheds = scheds.filter(Schedule.planning_unit_id == window.planning_unit_id)
        reset_count = 0
        for s in scheds.all():
            if s.employee_id is not None:
                s.employee_id = None
                s.status = "open"
                reset_count += 1

        # Reset all preference statuses back to pending
        ShiftPreference.query.filter_by(bidding_window_id=window.id).update(
            {"status": "pending"}, synchronize_session="fetch")

        window.status = "bidding_open"
        db.session.commit()

        return jsonify(success=True, reset=reset_count,
                       message=f"Reset {reset_count} assignments. Bidding reopened — agent bids are preserved.")
    except Exception as e:
        db.session.rollback()
        log.exception("Bidding reset error")
        return jsonify(success=False, error=str(e))


@scheduling_bp.route("/bidding/cancel", methods=["POST"])
@supervisor_required
def bidding_cancel():
    """Cancel a bidding window — deletes the window, all preferences, and any remaining bidding shifts."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    if user.get("is_demo"):
        return jsonify(success=True, message="Demo: bidding cancelled")

    payload = request.get_json(silent=True) or {}
    window_id = payload.get("window_id")
    if not window_id:
        return jsonify(success=False, error="window_id is required")

    from app.models import BiddingWindow, ShiftPreference

    window = org_get(BiddingWindow, window_id, allow_none=True)
    if not window:
        return jsonify(success=False, error="Window not found")

    try:
        # Delete all preferences for this window
        ShiftPreference.query.filter_by(bidding_window_id=window.id).delete()

        # Delete unassigned bidding shifts in this window's range
        scheds = Schedule.query.filter(
            Schedule.schedule_date >= window.start_date,
            Schedule.schedule_date <= window.end_date,
            Schedule.source == "bidding",
        )
        if window.planning_unit_id:
            scheds = scheds.filter(Schedule.planning_unit_id == window.planning_unit_id)

        deleted = 0
        for s in scheds.all():
            db.session.delete(s)
            deleted += 1

        # Delete the window itself
        db.session.delete(window)
        db.session.commit()

        return jsonify(success=True, deleted_shifts=deleted,
                       message=f"Bidding cancelled. Removed window, {deleted} shifts, and all bids.")
    except Exception as e:
        db.session.rollback()
        log.exception("Bidding cancel error")
        return jsonify(success=False, error=str(e))


@scheduling_bp.route("/bidding/publish", methods=["POST"])
@supervisor_required
def bidding_publish():
    """Publish a schedule after lottery and notify agents."""
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(success=False, error="Forbidden"), 403

    if user.get("is_demo"):
        return jsonify(success=True, message="Demo: schedule published")

    payload = request.get_json(silent=True) or {}
    window_id = payload.get("window_id")
    if not window_id:
        return jsonify(success=False, error="window_id is required")

    from app.models import BiddingWindow, Notification, User

    window = org_get(BiddingWindow, window_id, allow_none=True)
    if not window:
        return jsonify(success=False, error="Window not found")
    if window.status != "lottery_complete":
        return jsonify(success=False, error=f"Window status is '{window.status}', must be lottery_complete")

    try:
        window.status = "published"

        # Notify employees in this LOB range
        q = org_scope_schedule(Schedule.query).filter(
            Schedule.schedule_date >= window.start_date,
            Schedule.schedule_date <= window.end_date,
        )
        if window.planning_unit_id:
            q = q.filter(Schedule.planning_unit_id == window.planning_unit_id)

        emp_ids = set(s.employee_id for s in q.all())
        notified = 0
        for emp_id in emp_ids:
            emp = org_get(Employee, emp_id, allow_none=True)
            if not emp:
                continue
            linked_user = User.query.filter_by(employee_id=emp.id).first()
            if not linked_user:
                continue
            notif = Notification(
                user_id=linked_user.id,
                category="schedule",
                title="Schedule Published (Bidding)",
                message=f"Your schedule for {window.start_date.strftime('%b %d')} – {window.end_date.strftime('%b %d')} has been published after shift bidding.",
                link="/portal/",
            )
            db.session.add(notif)
            notified += 1

        db.session.commit()
        return jsonify(success=True, notified=notified)
    except Exception as e:
        db.session.rollback()
        log.exception("Bidding publish error")
        return jsonify(success=False, error=str(e))


@scheduling_bp.route("/bidding/bids", methods=["GET"])
@supervisor_required
def bidding_bids():
    """Get all bids for a window (manager view)."""
    user = get_current_user()
    if not user:
        return jsonify(success=False, error="Unauthorized"), 401

    if user.get("is_demo"):
        from app.demo_data import get_demo_bidding_windows
        windows = get_demo_bidding_windows()
        # Return prefs from the completed window
        for w in windows:
            if w.get("preferences"):
                return jsonify(success=True, bids=w["preferences"])
        return jsonify(success=True, bids=[])

    window_id = request.args.get("window_id")
    if not window_id:
        return jsonify(success=False, error="window_id is required")

    from app.models import ShiftPreference
    prefs = ShiftPreference.query.filter_by(bidding_window_id=int(window_id)).order_by(
        ShiftPreference.schedule_id, ShiftPreference.preference_rank).all()

    return jsonify(success=True, bids=[p.to_dict() for p in prefs])
