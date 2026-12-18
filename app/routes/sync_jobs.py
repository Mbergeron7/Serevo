"""
routes/sync_jobs.py — Sync Job Configuration
==============================================
CRUD for sync jobs (field mapping, value mapping, scheduling)
attached to platform connections.
"""

import json
import logging
from datetime import datetime

from flask import request, jsonify
from app.auth import admin_required, get_current_user
from app.routes.settings import settings_bp, _demo_guard

log = logging.getLogger("serevo.sync_jobs")

# Serevo target fields per sync type — these are the fields a client can map to
SYNC_TYPE_FIELDS = {
    "employees": {
        "label": "Employees / Roster",
        "fields": [
            {"key": "employee_id",    "label": "Employee ID",        "required": True},
            {"key": "first_name",     "label": "First Name",         "required": True},
            {"key": "last_name",      "label": "Last Name",          "required": True},
            {"key": "email",          "label": "Email",              "required": False},
            {"key": "phone",          "label": "Phone",              "required": False},
            {"key": "start_date",     "label": "Start Date",         "required": False},
            {"key": "end_date",       "label": "End Date",           "required": False},
            {"key": "planning_unit",  "label": "Planning Unit / LOB", "required": False},
            {"key": "contract_type",  "label": "Contract Type",      "required": False},
            {"key": "contract_start", "label": "Contract Start",     "required": False},
            {"key": "contract_end",   "label": "Contract End",       "required": False},
            {"key": "skills",         "label": "Skills",             "required": False},
            {"key": "status",         "label": "Status (Active/Inactive/LOA)", "required": False},
            {"key": "title",          "label": "Job Title",          "required": False},
            {"key": "birth_date",     "label": "Birth Date",         "required": False},
            {"key": "personnel_number", "label": "Personnel Number", "required": False},
            {"key": "schedule_position", "label": "Schedule Position", "required": False},
            {"key": "address_city",   "label": "City",               "required": False},
            {"key": "address_country", "label": "Country",           "required": False},
        ],
    },
    "forecasts": {
        "label": "Forecasts (Offered Volume)",
        "fields": [
            {"key": "timestamp",      "label": "Timestamp",          "required": True},
            {"key": "lob",            "label": "LOB / Queue",        "required": True},
            {"key": "offered",        "label": "Offered / Volume",   "required": True},
            {"key": "interval_minutes", "label": "Interval (minutes)", "required": False},
        ],
    },
    "aht": {
        "label": "Average Handle Time (AHT)",
        "fields": [
            {"key": "timestamp",      "label": "Timestamp",          "required": True},
            {"key": "lob",            "label": "LOB / Queue",        "required": True},
            {"key": "aht",            "label": "AHT (seconds)",      "required": True},
            {"key": "interval_minutes", "label": "Interval (minutes)", "required": False},
        ],
    },
    "requirements": {
        "label": "Staffing Requirements",
        "fields": [
            {"key": "timestamp",      "label": "Timestamp",          "required": True},
            {"key": "lob",            "label": "LOB / Queue",        "required": True},
            {"key": "agents_required", "label": "Agents Required",   "required": True},
            {"key": "interval_minutes", "label": "Interval (minutes)", "required": False},
        ],
    },
    "schedules": {
        "label": "Schedules",
        "fields": [
            {"key": "employee_id",    "label": "Employee ID",        "required": True},
            {"key": "date",           "label": "Date",               "required": True},
            {"key": "start_time",     "label": "Shift Start",        "required": True},
            {"key": "end_time",       "label": "Shift End",          "required": True},
            {"key": "planning_unit",  "label": "Planning Unit / LOB", "required": False},
            {"key": "activity",       "label": "Activity / Status",  "required": False},
        ],
    },
    "actuals": {
        "label": "Call Actuals (Historical Volumes)",
        "fields": [
            {"key": "timestamp",      "label": "Timestamp",          "required": True},
            {"key": "lob",            "label": "LOB / Queue",        "required": True},
            {"key": "offered",        "label": "Offered",            "required": True},
            {"key": "answered",       "label": "Answered",           "required": False},
            {"key": "abandoned",      "label": "Abandoned",          "required": False},
            {"key": "aht",            "label": "AHT (seconds)",      "required": False},
            {"key": "asa",            "label": "ASA (seconds)",      "required": False},
            {"key": "service_level",  "label": "Service Level %",    "required": False},
        ],
    },
}


@settings_bp.route("/sync-jobs/types", methods=["GET"])
@admin_required
def sync_job_types():
    """Return the available sync types and their target fields."""
    return jsonify(success=True, types=SYNC_TYPE_FIELDS)


@settings_bp.route("/sync-jobs/list", methods=["GET"])
@admin_required
def sync_jobs_list():
    """List sync jobs, optionally filtered by connection_id."""
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify(success=True, jobs=_demo_sync_jobs())
    from app.models import SyncJob, org_scope
    q = org_scope(SyncJob.query, SyncJob)
    conn_id = request.args.get("connection_id")
    if conn_id:
        q = q.filter_by(connection_id=int(conn_id))
    jobs = q.order_by(SyncJob.created_at.desc()).all()
    return jsonify(success=True, jobs=[j.to_dict() for j in jobs])


@settings_bp.route("/sync-jobs/save", methods=["POST"])
@admin_required
def sync_jobs_save():
    dg = _demo_guard()
    if dg:
        return dg
    from app.models import db, SyncJob
    d = request.get_json(silent=True) or {}

    from app.models import org_get
    job_id = d.get("id")
    if job_id:
        job = org_get(SyncJob, job_id, allow_none=True)
        if not job:
            return jsonify(success=False, error="Sync job not found")
    else:
        job = SyncJob()
        job.organization_id = d.get("organization_id")

    job.connection_id = int(d["connection_id"])
    job.name = d.get("name", "").strip()
    job.sync_type = d.get("sync_type", "employees")
    job.endpoint_path = d.get("endpoint_path", "")
    job.request_method = d.get("request_method", "GET")
    job.field_mapping = json.dumps(d.get("field_mapping", {}))
    job.value_mapping = json.dumps(d.get("value_mapping", {}))
    job.schedule_mode = d.get("schedule_mode", "manual")
    job.schedule_interval_min = int(d.get("schedule_interval_min", 60))
    job.schedule_time = d.get("schedule_time", "06:00")
    job.conflict_mode = d.get("conflict_mode", "replace")
    job.filter_json = json.dumps(d.get("filter_json", {}))
    job.is_active = d.get("is_active", True)

    if not job_id:
        db.session.add(job)
    db.session.commit()
    return jsonify(success=True, job=job.to_dict())


@settings_bp.route("/sync-jobs/delete", methods=["POST"])
@admin_required
def sync_jobs_delete():
    dg = _demo_guard()
    if dg:
        return dg
    from app.models import db, SyncJob, org_get
    d = request.get_json(silent=True) or {}
    job = org_get(SyncJob, int(d.get("id", 0)), allow_none=True)
    if job:
        db.session.delete(job)
        db.session.commit()
    return jsonify(success=True)


@settings_bp.route("/sync-jobs/toggle", methods=["POST"])
@admin_required
def sync_jobs_toggle():
    dg = _demo_guard()
    if dg:
        return dg
    from app.models import db, SyncJob, org_get
    d = request.get_json(silent=True) or {}
    job = org_get(SyncJob, int(d.get("id", 0)), allow_none=True)
    if job:
        job.is_active = not job.is_active
        db.session.commit()
        return jsonify(success=True, is_active=job.is_active)
    return jsonify(success=False, error="Not found")


@settings_bp.route("/sync-jobs/logs", methods=["GET"])
@admin_required
def sync_jobs_logs():
    """Return recent logs for a sync job."""
    from app.models import SyncLog
    job_id = request.args.get("job_id")
    if not job_id:
        return jsonify(success=False, error="job_id required")
    logs = SyncLog.query.filter_by(sync_job_id=int(job_id)).order_by(
        SyncLog.started_at.desc()).limit(20).all()
    return jsonify(success=True, logs=[l.to_dict() for l in logs])


@settings_bp.route("/sync-jobs/run", methods=["POST"])
@admin_required
def sync_jobs_run():
    """Manually trigger a sync job run in a background thread."""
    dg = _demo_guard()
    if dg:
        return dg
    from app.models import db, SyncJob, SyncLog, org_get
    d = request.get_json(silent=True) or {}
    job = org_get(SyncJob, int(d.get("id", 0)), allow_none=True)
    if not job:
        return jsonify(success=False, error="Sync job not found")

    if job.last_status == "running":
        return jsonify(success=False, error="This sync job is already running.")

    # Mark as running immediately
    log_entry = SyncLog(sync_job_id=job.id, status="running")
    db.session.add(log_entry)
    job.last_status = "running"
    job.last_run_at = datetime.utcnow()
    db.session.commit()
    log_id = log_entry.id
    job_id = job.id

    # Run in background thread
    import threading
    from flask import current_app
    app = current_app._get_current_object()

    def _run_in_background(app, job_id, log_id):
        with app.app_context():
            from app.models import db, SyncJob, SyncLog
            from app.connectors.sync_engine import run_sync_job
            job = org_get(SyncJob, job_id)
            if not job:
                return
            try:
                result = run_sync_job(job)
                # Update the log entry we created
                log_entry = org_get(SyncLog, log_id)
                if log_entry and result.get("status") == "success":
                    log_entry.status = "success"
                    log_entry.finished_at = datetime.utcnow()
                    log_entry.records_pulled = result.get("pulled", 0)
                    log_entry.records_created = result.get("created", 0)
                    log_entry.records_updated = result.get("updated", 0)
                    log_entry.records_skipped = result.get("skipped", 0)
                    db.session.commit()
            except Exception as e:
                try:
                    log_entry = org_get(SyncLog, log_id)
                    if log_entry:
                        log_entry.status = "error"
                        log_entry.finished_at = datetime.utcnow()
                        log_entry.error_message = str(e)[:2000]
                    job = org_get(SyncJob, job_id)
                    if job:
                        job.last_status = "error"
                        job.last_error = str(e)[:500]
                    db.session.commit()
                except Exception:
                    pass

    t = threading.Thread(target=_run_in_background, args=(app, job_id, log_id))
    t.daemon = True
    t.start()

    return jsonify(success=True, message="Sync job started. It will run in the background — check back in a few minutes for results.")


@settings_bp.route("/sync-jobs/status", methods=["GET"])
@admin_required
def sync_jobs_status():
    """Poll the current status of a sync job (for the UI to check progress)."""
    from app.models import SyncJob, SyncLog, org_get
    job_id = request.args.get("job_id")
    if not job_id:
        return jsonify(success=False, error="job_id required")
    job = org_get(SyncJob, int(job_id), allow_none=True)
    if not job:
        return jsonify(success=False, error="Not found")
    # Get latest log
    latest_log = SyncLog.query.filter_by(sync_job_id=job.id).order_by(
        SyncLog.started_at.desc()).first()
    progress = {}
    try:
        progress = json.loads(job.progress_json) if job.progress_json else {}
    except Exception:
        pass
    return jsonify(
        success=True,
        status=job.last_status,
        last_run_at=job.last_run_at.strftime("%Y-%m-%d %H:%M") if job.last_run_at else None,
        last_records=job.last_records or 0,
        last_error=job.last_error or "",
        progress=progress,
        log=latest_log.to_dict() if latest_log else None,
    )


def _demo_sync_jobs():
    """Sample sync jobs for demo mode."""
    return [
        {
            "id": 1, "name": "Employee Roster Sync", "connection_id": 1,
            "sync_type": "employees", "endpoint_path": "/v1/employees",
            "request_method": "GET",
            "field_mapping": {
                "employee_id": {"source": "employee_id"},
                "first_name": {"source": "first_name"},
                "last_name": {"source": "last_name"},
                "planning_unit": {"source": "planning_unit_name", "transform": "value_map"},
                "status": {"source": "color", "transform": "status_from_color"},
            },
            "value_mapping": {
                "planning_unit": {"SS Sales": "SS Sales", "PS Care": "PS Care", "PS Sales": "PS Sales"},
            },
            "schedule_mode": "interval", "schedule_interval_min": 30,
            "schedule_time": "06:00", "conflict_mode": "replace",
            "filter_json": {}, "is_active": True,
            "last_run_at": "2026-12-11 08:30", "last_status": "success",
            "last_error": "", "last_records": 487,
        },
        {
            "id": 2, "name": "Daily Forecast Pull", "connection_id": 1,
            "sync_type": "forecasts", "endpoint_path": "/workloads/{workload_id}/forecasts",
            "request_method": "GET",
            "field_mapping": {
                "timestamp": {"source": "interval_start"},
                "lob": {"source": "workload_name", "transform": "value_map"},
                "offered": {"source": "offered.values[]"},
            },
            "value_mapping": {
                "lob": {"SS Sales Combined": "SS Sales", "PS Care Combined": "PS Care"},
            },
            "schedule_mode": "daily", "schedule_interval_min": 60,
            "schedule_time": "06:00", "conflict_mode": "replace",
            "filter_json": {}, "is_active": True,
            "last_run_at": "2026-12-11 06:00", "last_status": "success",
            "last_error": "", "last_records": 10012,
        },
        {
            "id": 3, "name": "AHT Sync", "connection_id": 1,
            "sync_type": "aht", "endpoint_path": "",
            "request_method": "GET",
            "field_mapping": {},
            "value_mapping": {},
            "schedule_mode": "daily", "schedule_interval_min": 60,
            "schedule_time": "06:00", "conflict_mode": "replace",
            "filter_json": {}, "is_active": False,
            "last_run_at": None, "last_status": "new",
            "last_error": "", "last_records": 0,
        },
    ]


# ═══════════════════════════════════════════════════════════════
# BACKGROUND SCHEDULER — runs due sync jobs automatically
# ═══════════════════════════════════════════════════════════════

def run_due_sync_jobs(app=None):
    """Check all active sync jobs and run any that are due.
    Called by APScheduler every minute."""
    from flask import current_app
    if app is None:
        try:
            app = current_app._get_current_object()
        except RuntimeError:
            return

    with app.app_context():
        from app.models import db, SyncJob, SyncLog
        from app.connectors.sync_engine import run_sync_job
        import traceback

        now = datetime.utcnow()
        jobs = SyncJob.query.filter_by(is_active=True).all()

        for job in jobs:
            if job.schedule_mode == "manual":
                continue
            if job.last_status == "running":
                # Check if it's been stuck running for over 15 minutes
                if job.last_run_at and (now - job.last_run_at).total_seconds() > 900:
                    log.warning(f"Sync job {job.id} '{job.name}' stuck in running state for 15+ min, resetting")
                    job.last_status = "error"
                    job.last_error = "Job timed out (stuck in running state)"
                    db.session.commit()
                continue

            # Determine if this job is due
            is_due = False

            if job.last_run_at is None:
                # Never run before — run it now
                is_due = True
            elif job.schedule_mode == "interval":
                interval_mins = job.schedule_interval_min or 60
                elapsed = (now - job.last_run_at).total_seconds() / 60
                if elapsed >= interval_mins:
                    is_due = True
            elif job.schedule_mode == "hourly":
                elapsed = (now - job.last_run_at).total_seconds() / 60
                if elapsed >= 60:
                    is_due = True
            elif job.schedule_mode == "daily":
                # Check if we're past the scheduled time and haven't run today
                schedule_time = job.schedule_time or "06:00"
                try:
                    h, m = [int(x) for x in schedule_time.split(":")]
                except Exception:
                    h, m = 6, 0
                scheduled_today = now.replace(hour=h, minute=m, second=0, microsecond=0)
                last_run_date = job.last_run_at.date() if job.last_run_at else None
                if now >= scheduled_today and (last_run_date is None or last_run_date < now.date()):
                    is_due = True

            if not is_due:
                continue

            # Run the job
            log.info(f"Scheduler: running sync job {job.id} '{job.name}' (schedule={job.schedule_mode})")

            # Create log entry
            log_entry = SyncLog(sync_job_id=job.id, status="running")
            db.session.add(log_entry)
            job.last_status = "running"
            job.last_run_at = now
            db.session.commit()
            log_id = log_entry.id

            try:
                result = run_sync_job(job)

                # Background scheduler: no request or org context, and log_id was
                # created just above, so look it up directly (not via org_get).
                log_entry = SyncLog.query.get(log_id)
                if log_entry:
                    if result.get("status") == "success":
                        log_entry.status = "success"
                        log_entry.records_pulled = result.get("pulled", 0)
                        log_entry.records_created = result.get("created", 0)
                        log_entry.records_updated = result.get("updated", 0)
                        log_entry.records_skipped = result.get("skipped", 0)
                    else:
                        log_entry.status = "error"
                        log_entry.error_message = result.get("error", "")[:2000]
                    log_entry.finished_at = datetime.utcnow()
                db.session.commit()

                log.info(f"Scheduler: sync job {job.id} '{job.name}' completed — "
                         f"pulled={result.get('pulled',0)}, created={result.get('created',0)}, "
                         f"updated={result.get('updated',0)}")

            except Exception as e:
                log.exception(f"Scheduler: sync job {job.id} '{job.name}' failed")
                try:
                    log_entry = SyncLog.query.get(log_id)
                    if log_entry:
                        log_entry.status = "error"
                        log_entry.finished_at = datetime.utcnow()
                        log_entry.error_message = str(e)[:2000]
                    job_reload = SyncJob.query.get(job.id)
                    if job_reload:
                        job_reload.last_status = "error"
                        job_reload.last_error = str(e)[:500]
                    db.session.commit()
                except Exception:
                    db.session.rollback()
