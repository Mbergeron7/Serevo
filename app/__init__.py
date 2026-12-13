"""
Serevo — Flask application factory
====================================
Creates and configures the Flask app. All routes are registered via
blueprints (to be added as modules are ported in).
"""

import logging
import sys
from datetime import timedelta
from flask import Flask, jsonify
from flask_bcrypt import Bcrypt
from flask_wtf.csrf import CSRFProtect
from config import cfg

# Rate limiter — uses in-memory storage (suitable for single-instance Render)
try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    limiter = Limiter(
        key_func=get_remote_address,
        default_limits=[],  # no global limit — applied per-route
        storage_uri="memory://",
    )
except ImportError:
    limiter = None

# Configure root serevo logger — ensures all serevo.* logs go to stdout
_serevo_logger = logging.getLogger("serevo")
if not _serevo_logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    _serevo_logger.addHandler(_handler)
    _serevo_logger.setLevel(logging.INFO)

log = logging.getLogger("serevo.app")

bcrypt = Bcrypt()
csrf = CSRFProtect()

_scheduler_started = False


def _start_scheduler(app):
    """Start APScheduler for the periodic realtime data sync.
    Uses a file lock so only one Gunicorn worker runs the scheduler."""
    global _scheduler_started
    if _scheduler_started:
        return

    import os
    # Don't start in testing, or when explicitly disabled
    if app.testing:
        return
    if os.environ.get("REALTIME_SYNC_ENABLED", os.environ.get("CALLPOTENTIAL_SYNC_ENABLED", "true")).lower() != "true":
        log.info("Realtime sync disabled (REALTIME_SYNC_ENABLED=false)")
        return

    # File-lock guard: only one worker should run the scheduler
    import fcntl
    lock_path = os.path.join(os.environ.get("TMPDIR", "/tmp"), ".serevo_scheduler.lock")
    try:
        _lock_fd = open(lock_path, "w")
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Keep fd open — lock released when process dies
        app._scheduler_lock_fd = _lock_fd
    except (IOError, OSError):
        log.info("Scheduler lock held by another worker — skipping")
        return

    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from app.routes.realtime_sync import run_sync
        from app.routes.sync_jobs import run_due_sync_jobs

        scheduler = BackgroundScheduler(daemon=True)
        scheduler.add_job(
            func=run_sync,
            trigger="interval",
            minutes=2,
            id="realtime_sync",
            kwargs={"app": app},
            replace_existing=True,
            max_instances=1,
        )
        scheduler.add_job(
            func=run_due_sync_jobs,
            trigger="interval",
            minutes=1,
            id="sync_job_scheduler",
            kwargs={"app": app},
            replace_existing=True,
            max_instances=1,
        )
        scheduler.start()
        _scheduler_started = True
        log.info("Realtime auto-sync started (every 2 minutes)")
        log.info("Sync job scheduler started (checks every 1 minute)")
    except ImportError:
        log.warning("APScheduler not installed — realtime auto-sync disabled. "
                     "Install with: pip install APScheduler")
    except Exception as e:
        log.warning(f"Could not start scheduler: {e}")


def create_app():
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.secret_key = cfg.SECRET_KEY
    if app.secret_key == "change-me":
        log.warning("⚠️  WFM_SECRET_KEY is using the default value — set it in your environment for production!")

    # ---- session security ----
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = cfg.DATABASE_URL.startswith("postgresql")  # HTTPS in prod
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)

    # ---- database ----
    app.config["SQLALCHEMY_DATABASE_URI"] = cfg.SQLALCHEMY_DATABASE_URI
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = cfg.SQLALCHEMY_TRACK_MODIFICATIONS
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,      # test connections before use, discard stale ones
        "pool_recycle": 300,         # recycle connections every 5 min to avoid SSL drops
    }

    from app.models import db
    db.init_app(app)
    bcrypt.init_app(app)
    csrf.init_app(app)
    if limiter:
        limiter.init_app(app)

    from flask_migrate import Migrate
    Migrate(app, db)

    # Ensure all tables exist (fallback if migrations haven't run)
    with app.app_context():
        try:
            db.create_all()
        except Exception as e:
            log.warning(f"db.create_all() error (rolling back): {e}")
            db.session.rollback()
            # Retry once after rollback
            try:
                db.create_all()
            except Exception as e2:
                log.warning(f"db.create_all() retry also failed: {e2}")
                db.session.rollback()
        # Ensure new columns exist on existing tables (db.create_all doesn't add columns)
        _new_columns = [
            ("users", "organization_id", "INTEGER"),
            ("users", "is_superadmin", "BOOLEAN DEFAULT FALSE"),
            ("organizations", "domain", "VARCHAR(200) DEFAULT ''"),
            ("organizations", "logo_url", "VARCHAR(500) DEFAULT ''"),
            ("organizations", "settings_json", "TEXT DEFAULT ''"),
            ("employees", "organization_id", "INTEGER"),
            ("planning_units", "organization_id", "INTEGER"),
            ("data_uploads", "organization_id", "INTEGER"),
            ("data_feeds", "organization_id", "INTEGER"),
            ("data_sources", "organization_id", "INTEGER"),
            ("api_connections", "organization_id", "INTEGER"),
            ("segment_codes", "organization_id", "INTEGER"),
            ("shift_templates", "organization_id", "INTEGER"),
            ("contracts", "organization_id", "INTEGER"),
            ("day_models", "organization_id", "INTEGER"),
            ("employee_quartiles", "organization_id", "INTEGER"),
            ("selections", "organization_id", "INTEGER"),
            ("selection_members", "organization_id", "INTEGER"),
            ("skill_groups", "organization_id", "INTEGER"),
            ("skill_mappings", "organization_id", "INTEGER"),
            ("shift_sequences", "organization_id", "INTEGER"),
            ("shift_sequence_rows", "organization_id", "INTEGER"),
            ("employee_shift_sequences", "organization_id", "INTEGER"),
            ("lob_settings", "organization_id", "INTEGER"),
            ("lob_mappings", "organization_id", "INTEGER"),
            ("holidays", "organization_id", "INTEGER"),
            ("special_days", "organization_id", "INTEGER"),
            ("announcements", "organization_id", "INTEGER"),
            ("wfm_tickets", "organization_id", "INTEGER"),
            ("support_tickets", "organization_id", "INTEGER"),
            ("audit_log", "organization_id", "INTEGER"),
            ("time_off_types", "organization_id", "INTEGER"),
            ("overtime_rules", "organization_id", "INTEGER"),
            ("schedule_rules", "organization_id", "INTEGER"),
            ("alert_configs", "organization_id", "INTEGER"),
            ("brand_settings", "organization_id", "INTEGER"),
            ("adherence_exceptions", "organization_id", "INTEGER"),
            ("schema_mappings", "organization_id", "INTEGER"),
            ("training_modules", "organization_id", "INTEGER"),
            ("shift_notes", "organization_id", "INTEGER"),
            ("roster_groups", "organization_id", "INTEGER"),
            ("work_time_pattern_models", "abbreviation", "VARCHAR(20)"),
            ("work_time_pattern_models", "model_type", "VARCHAR(20) DEFAULT 'Fixed'"),
            ("work_time_pattern_models", "description", "TEXT"),
            ("work_time_pattern_models", "patterns_json", "TEXT DEFAULT '[]'"),
            ("work_time_pattern_models", "exception_wtp_id", "INTEGER"),
            ("work_time_pattern_models", "planning_unit_id", "INTEGER"),
            ("work_time_pattern_models", "is_active", "BOOLEAN DEFAULT TRUE"),
            ("work_time_pattern_models", "created_at", "TIMESTAMP"),
            ("sync_jobs", "progress_json", "TEXT DEFAULT '{}'"),
        ]
        for table, col, col_type in _new_columns:
            try:
                db.session.execute(db.text(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"))
                db.session.commit()
                log.info(f"Added column {table}.{col}")
            except Exception as exc:
                db.session.rollback()
                exc_str = str(exc)
                if "does not exist" in exc_str and "relation" in exc_str:
                    log.warning(f"Table {table} does not exist yet — running create_all again")
                    try:
                        db.create_all()
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

    # Seed default organization if none exists
    try:
        from app.models import Organization
        with app.app_context():
            if Organization.query.first() is None:
                default_org = Organization(
                    name=cfg.BRAND_NAME or "Serevo",
                    slug="default",
                    timezone="America/Toronto",
                )
                db.session.add(default_org)
                db.session.commit()
                log.info("Seeded default organization: %s", default_org.name)
    except Exception as e:
        log.warning(f"seed_default_org() failed (may be expected on first run): {e}")
        try:
            db.session.rollback()
        except Exception:
            pass

    # Backfill organization_id — assign all NULL records to the default org
    try:
        with app.app_context():
            from app.models import Organization
            default_org = Organization.query.filter_by(slug="default").first()
            if default_org:
                _backfill_tables = [
                    "employees", "planning_units", "users",
                    "data_uploads", "data_feeds", "data_sources", "api_connections",
                    "segment_codes", "shift_templates", "contracts", "day_models",
                    "employee_quartiles", "selections", "selection_members",
                    "skill_groups", "skill_mappings", "shift_sequences",
                    "shift_sequence_rows", "employee_shift_sequences",
                    "lob_settings", "lob_mappings", "holidays", "special_days",
                    "announcements", "wfm_tickets", "support_tickets", "audit_log",
                    "time_off_types", "overtime_rules", "schedule_rules",
                    "alert_configs", "brand_settings", "adherence_exceptions",
                    "schema_mappings", "training_modules", "shift_notes", "roster_groups",
                ]
                total_updated = 0
                for tbl in _backfill_tables:
                    try:
                        result = db.session.execute(db.text(
                            f"UPDATE {tbl} SET organization_id = :oid WHERE organization_id IS NULL"
                        ), {"oid": default_org.id})
                        count = result.rowcount
                        db.session.commit()
                        if count > 0:
                            log.info(f"Backfill: set organization_id={default_org.id} on {count} rows in {tbl}")
                            total_updated += count
                    except Exception:
                        db.session.rollback()
                if total_updated > 0:
                    log.info(f"Backfill complete: {total_updated} total rows assigned to org '{default_org.name}'")
    except Exception as e:
        log.warning(f"org backfill failed: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass

    # Seed the demo user if it doesn't exist (may fail on first run
    # before the is_demo migration has been applied — that's fine)
    try:
        from app.demo_data import seed_demo_user
        seed_demo_user(app)
    except Exception as e:
        log.warning(f"seed_demo_user() failed (may be expected on first run): {e}")

    # Seed default adherence exception codes
    try:
        from app.routes.attendance import seed_adherence_codes
        seed_adherence_codes(app)
    except Exception as e:
        log.warning(f"seed_adherence_codes() failed: {e}")

    # Ensure standard time-off types exist (adds missing ones by label)
    try:
        defaults = [
            {"code": "vto", "label": "VTO (Voluntary Time Off)", "color": "#10b981", "is_paid": False, "requires_approval": True, "sort_order": 4},
            {"code": "appointment", "label": "Appointment", "color": "#f59e0b", "is_paid": True, "requires_approval": True, "sort_order": 5},
            {"code": "sick", "label": "Sick", "color": "#ef4444", "is_paid": True, "requires_approval": True, "sort_order": 2},
            {"code": "personal", "label": "Personal", "color": "#8b5cf6", "is_paid": True, "requires_approval": True, "sort_order": 3},
            {"code": "bereavement", "label": "Bereavement", "color": "#6b7280", "is_paid": True, "requires_approval": True, "sort_order": 6},
            {"code": "fmla", "label": "FMLA", "color": "#6b7280", "is_paid": False, "requires_approval": True, "sort_order": 7},
        ]
        # Get existing labels and the default org_id for new rows
        existing = db.session.execute(db.text("SELECT label FROM time_off_types")).fetchall()
        existing_labels = {str(r[0]).strip().lower() for r in existing}
        log.info(f"Time-off types: {len(existing)} existing ({existing_labels})")

        # Get the default org id (same as existing rows)
        org_row = db.session.execute(db.text(
            "SELECT organization_id FROM time_off_types WHERE organization_id IS NOT NULL LIMIT 1"
        )).first()
        org_id = org_row[0] if org_row else None
        if org_id is None:
            org_row2 = db.session.execute(db.text("SELECT id FROM organizations LIMIT 1")).first()
            org_id = org_row2[0] if org_row2 else None

        added = 0
        for d in defaults:
            if d["label"].strip().lower() not in existing_labels:
                try:
                    db.session.execute(db.text(
                        "INSERT INTO time_off_types (code, label, color, is_paid, requires_approval, sort_order, is_active, is_default, organization_id, created_at) "
                        "VALUES (:code, :label, :color, :is_paid, :requires_approval, :sort_order, true, false, :org_id, NOW())"
                    ), {**d, "org_id": org_id})
                    added += 1
                    log.info(f"Added time-off type: {d['label']}")
                except Exception as ie:
                    log.warning(f"Failed to add time-off type '{d['label']}': {ie}")
                    db.session.rollback()
        if added:
            db.session.commit()
            log.info(f"Added {added} missing time-off types (org_id={org_id})")
        else:
            log.info("All standard time-off types already exist")
    except Exception as e:
        log.warning(f"seed_time_off_types failed: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass

    # ── One-time cleanup: remove duplicate active contract & planning unit assignments ──
    try:
        with app.app_context():
            from app.models import EmployeeContract, EmployeePlanningUnit
            from sqlalchemy import func
            removed = 0
            log.info("Startup dedup: starting duplicate assignment cleanup...")

            # Duplicate active contracts: same employee + multiple active contracts (by name)
            # The PW sync created duplicate Contract RECORDS with the same name,
            # so we need to find employees with >1 active contract assignment and
            # deduplicate by contract name, keeping the newest junction record.
            try:
                from app.models import Contract
                # Find employees with >1 active contract assignment
                emps_with_multi = db.session.query(
                    EmployeeContract.employee_id,
                ).filter(
                    EmployeeContract.valid_to.is_(None)
                ).group_by(
                    EmployeeContract.employee_id,
                ).having(func.count(EmployeeContract.id) > 1).all()
                log.info(f"Startup dedup: found {len(emps_with_multi)} employees with multiple active contracts")

                for (emp_id,) in emps_with_multi:
                    assigns = EmployeeContract.query.filter(
                        EmployeeContract.employee_id == emp_id,
                        EmployeeContract.valid_to.is_(None),
                    ).order_by(EmployeeContract.valid_from.desc().nullslast(),
                               EmployeeContract.id.desc()).all()
                    # Group by contract name
                    by_name = {}
                    for a in assigns:
                        c = Contract.query.get(a.contract_id) if a.contract_id else None
                        name = c.name.strip() if c and c.name else str(a.contract_id)
                        by_name.setdefault(name, []).append(a)
                    # Log first few for debugging
                    if len(emps_with_multi) <= 3 or emp_id == emps_with_multi[0][0]:
                        log.info(f"Startup dedup: emp {emp_id} has {len(assigns)} contracts, names: {list(by_name.keys())}, group sizes: {[len(v) for v in by_name.values()]}")
                    # For each name group with >1 assignment, keep newest, delete rest
                    for name, group in by_name.items():
                        if len(group) > 1:
                            for d in group[1:]:
                                db.session.delete(d)
                                removed += 1
            except Exception as ce:
                log.warning(f"Contract dedup error: {ce}")
                db.session.rollback()

            # Duplicate active planning units: same employee + multiple active PU assignments
            try:
                from app.models import PlanningUnit
                emps_with_multi_pu = db.session.query(
                    EmployeePlanningUnit.employee_id,
                ).filter(
                    EmployeePlanningUnit.valid_to.is_(None)
                ).group_by(
                    EmployeePlanningUnit.employee_id,
                ).having(func.count(EmployeePlanningUnit.id) > 1).all()
                log.info(f"Startup dedup: found {len(emps_with_multi_pu)} employees with multiple active PU assignments")

                for (emp_id,) in emps_with_multi_pu:
                    assigns = EmployeePlanningUnit.query.filter(
                        EmployeePlanningUnit.employee_id == emp_id,
                        EmployeePlanningUnit.valid_to.is_(None),
                    ).order_by(EmployeePlanningUnit.valid_from.desc().nullslast(),
                               EmployeePlanningUnit.id.desc()).all()
                    by_name = {}
                    for a in assigns:
                        pu = PlanningUnit.query.get(a.planning_unit_id) if a.planning_unit_id else None
                        name = pu.name if pu else str(a.planning_unit_id)
                        by_name.setdefault(name, []).append(a)
                    for name, group in by_name.items():
                        if len(group) > 1:
                            for d in group[1:]:
                                db.session.delete(d)
                                removed += 1
            except Exception as pe:
                log.warning(f"PU dedup error: {pe}")
                db.session.rollback()

            # Duplicate active selection memberships
            try:
                from app.models import SelectionMember, Selection
                emps_with_multi_sel = db.session.query(
                    SelectionMember.employee_id,
                ).filter(
                    SelectionMember.valid_to.is_(None)
                ).group_by(
                    SelectionMember.employee_id,
                ).having(func.count(SelectionMember.id) > 1).all()
                log.info(f"Startup dedup: found {len(emps_with_multi_sel)} employees with multiple active selections")

                for (emp_id,) in emps_with_multi_sel:
                    assigns = SelectionMember.query.filter(
                        SelectionMember.employee_id == emp_id,
                        SelectionMember.valid_to.is_(None),
                    ).order_by(SelectionMember.valid_from.desc().nullslast(),
                               SelectionMember.id.desc()).all()
                    by_name = {}
                    for a in assigns:
                        sel = Selection.query.get(a.selection_id) if a.selection_id else None
                        name = sel.name if sel else str(a.selection_id)
                        by_name.setdefault(name, []).append(a)
                    for name, group in by_name.items():
                        if len(group) > 1:
                            for d in group[1:]:
                                db.session.delete(d)
                                removed += 1
            except Exception as se:
                log.warning(f"Selection dedup error: {se}")
                db.session.rollback()

            if removed:
                db.session.commit()
                log.info(f"Startup dedup: removed {removed} duplicate active assignments")
            else:
                log.info("Startup dedup: no duplicates found")
    except Exception as e:
        log.warning(f"Startup dedup failed: {e}")
        import traceback
        log.warning(traceback.format_exc())
        try:
            db.session.rollback()
        except Exception:
            pass

    # ---- inject brand variables into every template ----
    @app.context_processor
    def inject_brand():
        return cfg.brand_context

    # ---- inject constants into every template ----
    @app.context_processor
    def inject_constants():
        from app.constants import DEFAULT_TIMEZONE
        return {"DEFAULT_TIMEZONE": DEFAULT_TIMEZONE}

    # ---- inject current user into every template ----
    @app.context_processor
    def inject_user():
        from app.auth import get_current_user
        user = get_current_user()
        # Override is_demo if the logged-in user is a demo account
        is_user_demo = bool(user and user.get("is_demo"))
        from app.routes.oauth import is_oauth_enabled
        return {"current_user": user, "is_demo": is_user_demo or cfg.is_demo,
                "oauth_enabled": is_oauth_enabled()}

    # ---- register blueprints ----
    from app.routes.auth import auth_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.capacity import capacity_bp
    from app.routes.people import people_bp
    from app.routes.scheduling import scheduling_bp
    from app.routes.forecasting import forecasting_bp
    from app.routes.realtime import realtime_bp
    from app.routes.data_import import data_import_bp
    from app.routes.settings import settings_bp
    from app.routes.manual_entry import manual_entry_bp
    from app.routes.agent import agent_bp
    from app.routes.quality import quality_bp
    from app.routes.oauth import oauth_bp
    from app.routes.notifications import notif_bp
    from app.routes.approvals import approvals_bp
    from app.routes.reports import reports_bp
    from app.routes.search import search_bp
    from app.routes.team_calendar import team_cal_bp
    from app.routes.attendance import attendance_bp
    from app.routes.announcements import announce_bp
    from app.routes.payroll import payroll_bp
    from app.routes.shift_notes import shift_notes_bp
    from app.routes.employee_docs import employee_docs_bp
    from app.routes.training import training_bp
    from app.routes.audit import audit_bp
    from app.routes.support import support_bp
    from app.routes.help_guide import help_bp
    from app.routes.wfm_tickets import wfm_tickets_bp
    from app.routes.scheduling_config import scheduling_config_bp
    from app.routes.realtime_sync import realtime_sync_bp
    from app.routes.rosters import rosters_bp
    from app.routes.organizations import org_bp
    from app.routes.health_full import health_full_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(capacity_bp)
    app.register_blueprint(people_bp)
    app.register_blueprint(scheduling_bp)
    app.register_blueprint(forecasting_bp)
    app.register_blueprint(realtime_bp)
    app.register_blueprint(data_import_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(manual_entry_bp)
    app.register_blueprint(agent_bp)
    app.register_blueprint(quality_bp)
    app.register_blueprint(oauth_bp)
    app.register_blueprint(notif_bp)
    app.register_blueprint(approvals_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(search_bp)
    app.register_blueprint(team_cal_bp)
    app.register_blueprint(attendance_bp)
    app.register_blueprint(announce_bp)
    app.register_blueprint(payroll_bp)
    app.register_blueprint(shift_notes_bp)
    app.register_blueprint(employee_docs_bp)
    app.register_blueprint(training_bp)
    app.register_blueprint(audit_bp)
    app.register_blueprint(support_bp)
    app.register_blueprint(help_bp)
    app.register_blueprint(wfm_tickets_bp)
    app.register_blueprint(scheduling_config_bp)
    app.register_blueprint(realtime_sync_bp)
    app.register_blueprint(rosters_bp)
    app.register_blueprint(org_bp)
    app.register_blueprint(health_full_bp)

    # Exempt blueprints whose POST endpoints are called via fetch() with
    # JSON payloads.  CSRF tokens are unnecessary for JSON requests —
    # browsers enforce CORS on non-simple Content-Types, blocking
    # cross-site forgery at the browser level.  Session-cookie auth
    # still protects every endpoint.
    for bp in [
        scheduling_bp, realtime_bp, capacity_bp, people_bp,
        forecasting_bp, data_import_bp, settings_bp, manual_entry_bp,
        quality_bp, approvals_bp, reports_bp, team_cal_bp,
        attendance_bp, announce_bp, payroll_bp, shift_notes_bp,
        employee_docs_bp, training_bp, support_bp, wfm_tickets_bp,
        scheduling_config_bp, realtime_sync_bp, notif_bp, search_bp,
        agent_bp, audit_bp, rosters_bp, org_bp,
    ]:
        csrf.exempt(bp)

    # ---- rate limiting on sensitive endpoints ----
    if limiter:
        limiter.limit("5 per minute")(app.view_functions["auth.login"])
        limiter.limit("3 per minute")(app.view_functions["auth.setup"])
        limiter.limit("3 per minute")(app.view_functions["auth.admin_setup"])

    # ---- APScheduler: periodic realtime data sync ----
    _start_scheduler(app)

    # ---- error handlers ----
    def _wants_json():
        """True when the caller expects JSON, not an HTML error page."""
        from app.auth import _is_api_request
        return _is_api_request()

    @app.errorhandler(429)
    def rate_limit_exceeded(e):
        if _wants_json():
            return jsonify({"success": False, "error": "Too many requests. Please wait a moment and try again."}), 429
        from flask import render_template
        return "<h2>Too many requests</h2><p>Please wait a moment and try again.</p>", 429

    @app.errorhandler(400)
    def bad_request(e):
        if _wants_json():
            return jsonify({"success": False, "error": "Bad request"}), 400
        from flask import render_template
        return render_template("404.html"), 400

    @app.errorhandler(403)
    def forbidden(e):
        if _wants_json():
            return jsonify({"success": False, "error": "Forbidden"}), 403
        from flask import render_template
        return render_template("403.html"), 403

    @app.errorhandler(404)
    def not_found(e):
        if _wants_json():
            return jsonify({"success": False, "error": "Not found"}), 404
        from flask import render_template
        return render_template("404.html"), 404

    @app.errorhandler(500)
    def server_error(e):
        import traceback
        detail = str(e)
        try:
            detail = traceback.format_exc()
        except Exception:
            pass
        log.error(f"500 error: {detail}")
        if _wants_json():
            return jsonify({"success": False, "error": f"Internal server error: {e}"}), 500
        from flask import render_template
        return render_template("500.html"), 500

    # ---- security headers + prevent browser caching of HTML pages ----
    @app.after_request
    def _security_headers(response):
        # Prevent clickjacking
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        # Prevent MIME-type sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"
        # XSS protection (legacy browsers)
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # Referrer policy
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # Permissions policy — disable unused browser features
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        # No cache for HTML pages
        if response.content_type and "text/html" in response.content_type:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # ---- health check ----
    @app.route("/health")
    def health():
        return {"status": "ok", "brand": cfg.BRAND_NAME, "demo": cfg.is_demo}

    @app.route("/health/org-debug")
    def org_debug():
        """Diagnostic endpoint — shows org column status and record counts."""
        from flask import session as s
        info = {
            "session_active_org_id": s.get("active_org_id"),
            "session_user_id": s.get("user_id"),
            "tables": {},
        }
        for tbl in ["employees", "planning_units", "users", "organizations"]:
            try:
                # Check if org_id column exists
                db.session.execute(db.text(f"SELECT organization_id FROM {tbl} LIMIT 0"))
                has_col = True
                # Count by org_id
                rows = db.session.execute(db.text(
                    f"SELECT organization_id, COUNT(*) FROM {tbl} GROUP BY organization_id"
                )).fetchall()
                info["tables"][tbl] = {"has_org_column": True, "counts": {str(r[0]): r[1] for r in rows}}
            except Exception as e:
                db.session.rollback()
                info["tables"][tbl] = {"has_org_column": False, "error": str(e)[:100]}
        # User's org_id
        try:
            uid = s.get("user_id")
            if uid:
                row = db.session.execute(db.text("SELECT organization_id FROM users WHERE id = :uid"), {"uid": uid}).first()
                info["user_org_id"] = row[0] if row else None
        except Exception:
            db.session.rollback()
        return jsonify(info)

    # ---- global DB session cleanup ----
    @app.teardown_appcontext
    def _shutdown_session(exc):
        """Roll back the DB session after any failed request so a
        PendingRollbackError cannot poison later queries on the same
        worker connection."""
        if exc is not None:
            try:
                db.session.rollback()
            except Exception:
                pass

    return app
