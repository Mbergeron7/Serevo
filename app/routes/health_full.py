"""
Full health check  —  GET /health/full
=======================================

Runs a quick, read-only check on every area of Serevo and returns JSON
with pass / warn / fail, timing and a short reason for each check. It is
meant to be called right after a deploy (by a person or a scheduled
audit) so that "we fixed one thing and broke another" shows up before a
user hits it.

Protection
----------
The page is off unless the HEALTHCHECK_TOKEN environment variable is set.
Callers send the token in a header, never in the URL (URLs end up in logs):

    curl -H "X-Health-Token: $HEALTHCHECK_TOKEN" https://app.example.com/health/full
    curl -H "Authorization: Bearer $HEALTHCHECK_TOKEN" https://app.example.com/health/full

A missing or wrong token gets a plain 404, the same as a page that does
not exist.

Read-only guarantee
-------------------
While the checks run, every SQL statement issued from this request's
thread goes through a guard that refuses INSERT / UPDATE / DELETE / DDL
before it reaches the database, and on PostgreSQL every transaction is
also opened with SET TRANSACTION READ ONLY. A page that tries to write
is reported as a warning and nothing is saved. No email, notification,
Google Sheet write or export is triggered: only pages and read endpoints
are called, and the forecast export (which ran out of memory on large
ranges) is not run.

Privacy
-------
The output holds check names, status codes, timings and short error
reasons only. Response bodies are never included, and error text is
scrubbed of email addresses and long numbers.

Query options
-------------
    ?areas=scheduling,forecasting   run only these areas
    ?demo=0                         skip the demo-account pass
"""

import contextvars
import datetime
import hmac
import logging
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from flask import Blueprint, current_app, jsonify, request, abort

log = logging.getLogger("serevo.health_full")

health_full_bp = Blueprint("health_full", __name__)

TOKEN_ENV = "HEALTHCHECK_TOKEN"
USER_ENV = "HEALTHCHECK_USER_EMAIL"   # optional: which admin to check pages as

TIME_BUDGET_SEC = 120          # stop starting new checks after this
SHEETS_TIMEOUT_SEC = 15        # max wait for a Google Sheets open
SYNC_STALE_MIN = 30            # realtime sync older than this → warn

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"
_RANK = {PASS: 0, SKIP: 0, WARN: 1, FAIL: 2}


# ═══════════════════════════════════════════════════════════════
# READ-ONLY GUARD
# ═══════════════════════════════════════════════════════════════

class WriteBlocked(Exception):
    """Raised when a statement would change data during a health check."""


_read_only = contextvars.ContextVar("serevo_health_read_only", default=False)
_blocked_writes = contextvars.ContextVar("serevo_health_blocked", default=None)
_request_errors = contextvars.ContextVar("serevo_health_errors", default=None)

_WRITE_START = re.compile(
    r"^\s*(?:(?:INSERT|UPDATE|DELETE|MERGE|UPSERT|REPLACE|CREATE|ALTER|DROP|TRUNCATE|"
    r"GRANT|REVOKE|COMMENT|VACUUM|REINDEX|CLUSTER|COPY|LOCK|CALL|DO|REFRESH)\b"
    r"|PRAGMA\s+\w+\s*=)",
    re.IGNORECASE,
)
_CTE_WRITE = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE)\b", re.IGNORECASE)
_SQL_COMMENT = re.compile(r"^\s*(--[^\n]*\n|/\*.*?\*/)", re.DOTALL)

_guarded_engines = set()


def _is_write_sql(statement):
    s = statement or ""
    while True:
        m = _SQL_COMMENT.match(s)
        if not m:
            break
        s = s[m.end():]
    if _WRITE_START.match(s):
        return True
    if re.match(r"^\s*WITH\b", s, re.IGNORECASE) and _CTE_WRITE.search(s):
        return True
    return False


def _install_guard(engine):
    """Attach the read-only listeners to an engine (once per engine)."""
    if id(engine) in _guarded_engines:
        return
    from sqlalchemy import event

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _block_writes(conn, cursor, statement, parameters, context, executemany):
        if _read_only.get() and _is_write_sql(statement):
            counter = _blocked_writes.get()
            if counter is not None:
                counter.append(1)
            raise WriteBlocked("health check is read-only; write statement refused")
        return statement, parameters

    if engine.dialect.name == "postgresql":
        @event.listens_for(engine, "begin")
        def _read_only_txn(conn):
            if _read_only.get():
                try:
                    cur = conn.connection.dbapi_connection.cursor()
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.close()
                except Exception:
                    log.warning("Could not set read-only transaction", exc_info=True)

    _guarded_engines.add(id(engine))


# ═══════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_LONG_NUM = re.compile(r"\d{5,}")


def _scrub(text, limit=180):
    """Short, data-free version of an error message."""
    text = str(text or "").strip().splitlines()[0] if text else ""
    text = _EMAIL.sub("[email]", text)
    text = _LONG_NUM.sub("[n]", text)
    return text[:limit]


def _where(exc):
    """'file.py:123 in func' for the deepest frame inside the app package."""
    try:
        app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        root = os.path.dirname(app_dir)
        found = None
        for fs in traceback.extract_tb(exc.__traceback__):
            if os.path.abspath(fs.filename).startswith(app_dir):
                found = fs
        if found:
            rel = os.path.relpath(found.filename, root)
            return f"{rel}:{found.lineno} in {found.name}"
    except Exception:
        pass
    return ""


def _describe_exc(exc):
    """Exception → short reason with no data in it."""
    name = type(exc).__name__
    if isinstance(exc, WriteBlocked):
        return "tried to write to the database (blocked)"
    orig = getattr(exc, "orig", None)   # SQLAlchemy DBAPIError
    msg = _scrub(orig if orig is not None else exc)
    where = _where(exc)
    out = f"{name}: {msg}" if msg else name
    return f"{out} at {where}" if where else out


def _rss_mb():
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except Exception:
        pass
    try:
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        return None


def _today():
    try:
        from zoneinfo import ZoneInfo
        from app.constants import DEFAULT_TIMEZONE
        return datetime.datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).date()
    except Exception:
        return datetime.date.today()


class _Run:
    """Collects results and enforces the time budget."""

    def __init__(self, only=None):
        self.started = time.monotonic()
        self.only = only
        self.areas = {}
        self.order = []

    def out_of_time(self):
        return time.monotonic() - self.started > TIME_BUDGET_SEC

    def wanted(self, area):
        return not self.only or area in self.only

    def add(self, area, name, status, ms=None, detail=""):
        if not self.wanted(area):
            return
        if area not in self.areas:
            self.areas[area] = []
            self.order.append(area)
        item = {"name": name, "status": status}
        if ms is not None:
            item["ms"] = ms
        if detail:
            item["detail"] = detail
        self.areas[area].append(item)

    def check(self, area, name, fn):
        """Run fn() → (status, detail). Exceptions become a fail."""
        if not self.wanted(area):
            return
        if self.out_of_time():
            self.add(area, name, SKIP, detail="time budget used up")
            return
        t0 = time.monotonic()
        try:
            status, detail = fn()
        except Exception as e:
            status, detail = FAIL, _describe_exc(e)
            try:
                from app.models import db
                db.session.rollback()
            except Exception:
                pass
        self.add(area, name, status, int((time.monotonic() - t0) * 1000), detail)

    def result(self):
        counts = {PASS: 0, WARN: 0, FAIL: 0, SKIP: 0}
        areas = []
        overall = PASS
        for a in self.order:
            checks = self.areas[a]
            st = PASS
            for c in checks:
                counts[c["status"]] += 1
                if _RANK[c["status"]] > _RANK[st]:
                    st = c["status"]
            if _RANK[st] > _RANK[overall]:
                overall = st
            areas.append({"area": a, "status": st, "checks": checks})
        return overall, counts, areas


# ═══════════════════════════════════════════════════════════════
# DEPLOY / CODE CHECKS
# ═══════════════════════════════════════════════════════════════

def _check_code_scan():
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    hits = _scan_cached(app_dir)
    if hits:
        more = f" (+{len(hits) - 8} more)" if len(hits) > 8 else ""
        return FAIL, "; ".join(hits[:8]) + more
    return PASS, ""


_scan_cache = {}


def _scan_cached(app_dir):
    # Code can't change while a worker is running, so scan once per process.
    if app_dir not in _scan_cache:
        _scan_cache[app_dir] = _find_undefined(app_dir)
    return _scan_cache[app_dir]


def _find_undefined(root_dir):
    import builtins
    import symtable

    module_dunders = {
        "__file__", "__name__", "__doc__", "__spec__", "__path__",
        "__package__", "__builtins__", "__loader__", "__cached__",
        "__annotations__", "__dict__", "__module__", "__qualname__",
        "__class__",
    }
    known = set(dir(builtins)) | module_dunders
    pkg_root = os.path.dirname(root_dir)
    hits = []
    for dirpath, _dirs, files in os.walk(root_dir):
        for fname in sorted(files):
            if not fname.endswith(".py"):
                continue
            path = os.path.join(dirpath, fname)
            rel = os.path.relpath(path, pkg_root)
            try:
                with open(path, encoding="utf-8") as fh:
                    src = fh.read()
                top = symtable.symtable(src, path, "exec")
            except SyntaxError as e:
                hits.append(f"{rel}:{e.lineno} syntax error")
                continue
            if re.search(r"^\s*from\s+\S+\s+import\s+\*", src, re.MULTILINE):
                continue
            defined = {s.get_name() for s in top.get_symbols()
                       if s.is_assigned() or s.is_imported() or s.is_namespace()}
            tables = []

            def gather(t):
                for ch in t.get_children():
                    tables.append(ch)
                    gather(ch)

            gather(top)
            for t in tables:
                for s in t.get_symbols():
                    if s.is_declared_global() and s.is_assigned():
                        defined.add(s.get_name())
            for t in tables:
                for s in t.get_symbols():
                    if (s.is_global() and s.is_referenced()
                            and not s.is_declared_global()):
                        nm = s.get_name()
                        if nm not in defined and nm not in known:
                            hits.append(f"{rel}:{t.get_lineno()} {t.get_name()}() uses undefined name '{nm}'")
    return hits


def _check_templates():
    env = current_app.jinja_env
    names = [n for n in env.list_templates() if n.endswith((".html", ".htm", ".txt", ".xml"))]
    bad = []
    for n in names:
        try:
            env.get_template(n)
        except Exception as e:
            bad.append(f"{n}: {type(e).__name__} {_scrub(e, 100)}")
    if bad:
        return FAIL, f"{len(bad)} of {len(names)} templates fail to compile: " + "; ".join(bad[:5])
    return PASS, f"{len(names)} templates compile"


def _check_routes():
    rules = list(current_app.url_map.iter_rules())
    missing = [r.endpoint for r in rules if r.endpoint not in current_app.view_functions]
    if missing:
        return FAIL, "routes with no handler: " + ", ".join(sorted(set(missing))[:10])
    return PASS, f"{len(rules)} routes registered"


def _check_config():
    from config import cfg
    problems, notes = [], [f"data source: {cfg.DATA_SOURCE}", f"demo mode: {cfg.is_demo}"]
    if cfg.SECRET_KEY in ("change-me", "", "change-me-to-a-long-random-string"):
        problems.append("WFM_SECRET_KEY is the default value")
    if not cfg.DATABASE_URL.startswith("postgresql") and not current_app.testing:
        problems.append("DATABASE_URL is not PostgreSQL")
    if problems:
        return FAIL, "; ".join(problems)
    return PASS, ", ".join(notes)


# ═══════════════════════════════════════════════════════════════
# DATABASE CHECKS
# ═══════════════════════════════════════════════════════════════

def _check_db_connection():
    from app.models import db
    db.session.execute(db.text("SELECT 1")).scalar()
    return PASS, db.engine.dialect.name


def _check_migrations():
    from app.models import db
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    mig_dir = os.path.join(os.path.dirname(current_app.root_path), "migrations")
    if not os.path.isdir(mig_dir):
        return WARN, "migrations folder not found"
    acfg = Config()
    acfg.set_main_option("script_location", mig_dir)
    heads = set(ScriptDirectory.from_config(acfg).get_heads())
    try:
        rows = db.session.execute(db.text("SELECT version_num FROM alembic_version")).fetchall()
    except Exception:
        db.session.rollback()
        return WARN, "database has no migration record (alembic_version missing)"
    current = {r[0] for r in rows}
    if len(heads) > 1:
        return FAIL, f"code has {len(heads)} migration heads; they need merging"
    if current != heads:
        return FAIL, (f"database is at {', '.join(sorted(current)) or 'nothing'} "
                      f"but code expects {', '.join(sorted(heads))}; flask db upgrade did not finish")
    return PASS, f"at head {', '.join(sorted(heads))}"


def _check_schema():
    """Every model's columns exist in the database (SELECT ... LIMIT 0)."""
    from app.models import db
    from sqlalchemy import select
    bad = []
    tables = list(db.metadata.sorted_tables)
    for t in tables:
        try:
            db.session.execute(select(t).limit(0)).fetchall()
        except Exception as e:
            db.session.rollback()
            if isinstance(e, WriteBlocked):
                raise
            bad.append(f"{t.name}: {_scrub(getattr(e, 'orig', e), 120)}")
    if bad:
        return FAIL, f"{len(bad)} tables don't match the code: " + "; ".join(bad[:5])
    return PASS, f"{len(tables)} tables match the models"


# ═══════════════════════════════════════════════════════════════
# CONNECTION CHECKS
# ═══════════════════════════════════════════════════════════════

def _check_google_sheets():
    from app.data_source import _get_sheets_config
    sheet_key, sa_file, sa_json = _get_sheets_config()
    if not sheet_key:
        return WARN, ("No Google Sheet key configured (set CAPACITY_SHEET_KEY or "
                      "Settings > Google Sheets); pages that read the capacity sheet will fall back or show nothing")
    if not sa_json and not sa_file:
        return FAIL, "sheet key is set but no service account credentials are configured"
    if sa_file and not sa_json and not os.path.exists(sa_file):
        return FAIL, "SERVICE_ACCOUNT_FILE points to a file that does not exist"

    def _open():
        import json
        import gspread
        from oauth2client.service_account import ServiceAccountCredentials
        scope = ["https://spreadsheets.google.com/feeds",
                 "https://www.googleapis.com/auth/drive"]
        if sa_json:
            creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(sa_json), scope)
        else:
            creds = ServiceAccountCredentials.from_json_keyfile_name(sa_file, scope)
        sh = gspread.authorize(creds).open_by_key(sheet_key)
        return len(sh.worksheets())

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        tabs = pool.submit(_open).result(timeout=SHEETS_TIMEOUT_SEC)
    except FutureTimeout:
        return FAIL, f"Google Sheets did not answer within {SHEETS_TIMEOUT_SEC}s"
    except Exception as e:
        return FAIL, f"could not open the capacity sheet: {type(e).__name__} {_scrub(e, 120)}"
    finally:
        pool.shutdown(wait=False)
    return PASS, f"capacity sheet opened ({tabs} tabs)"


def _check_realtime_sync():
    from app.models import AppSetting
    enabled = os.environ.get(
        "REALTIME_SYNC_ENABLED", os.environ.get("CALLPOTENTIAL_SYNC_ENABLED", "true")
    ).lower() == "true"
    if not enabled:
        return PASS, "realtime sync is turned off (REALTIME_SYNC_ENABLED=false)"
    last = AppSetting.get("realtime_last_sync", "") or AppSetting.get("callpotential_last_sync", "")
    if not last:
        return WARN, "realtime sync is on but has never recorded a run"
    try:
        ts = datetime.datetime.fromisoformat(str(last).replace("Z", ""))
        age_min = (datetime.datetime.utcnow() - ts).total_seconds() / 60
    except Exception:
        return PASS, "last run recorded (time not readable)"
    if age_min > SYNC_STALE_MIN:
        return WARN, f"last realtime sync was {int(age_min)} minutes ago (expected every 2 minutes)"
    return PASS, f"last realtime sync {int(age_min)} minutes ago"


# ═══════════════════════════════════════════════════════════════
# AREA CHECKS (internal requests, read-only)
# ═══════════════════════════════════════════════════════════════

def _pick_users():
    """Return (admin, demo, agent) User rows, or None for each.
    Only used to sign the internal requests in; never put in the output."""
    from sqlalchemy import func
    from app.models import User
    from app.auth import DEMO_EMAILS, _is_demo_user

    active = User.query.filter(User.is_active.is_(True))
    admin = None
    wanted = (os.environ.get(USER_ENV) or "").strip().lower()
    if wanted:
        admin = active.filter(func.lower(User.email) == wanted).first()
    if admin is None:
        for u in active.filter(User.role == "admin").order_by(User.id).limit(50).all():
            if not _is_demo_user(u):
                admin = u
                break
    demo = active.filter(User.email.in_(sorted(DEMO_EMAILS))).order_by(User.id).first()
    agent = None
    for u in active.filter(User.role == "agent").order_by(User.id).limit(200).all():
        if getattr(u, "employee_id", None) and not _is_demo_user(u):
            agent = u
            break
    return admin, demo, agent


def _first_lob(org_id):
    from app.models import PlanningUnit
    try:
        units = PlanningUnit.get_all_active(include_children=False, org_id=org_id)
        return units[0].name if units else None
    except Exception:
        return None


class _Caller:
    """Makes internal requests as one user and grades the answers."""

    def __init__(self, app, user=None):
        self.app = app
        self.client = app.test_client()
        self.base = "https://localhost"
        if user is not None:
            with self.client.session_transaction(base_url=self.base) as s:
                s["user_id"] = user.id
                org_id = getattr(user, "organization_id", None)
                if org_id:
                    s["active_org_id"] = org_id

    def _grade(self, resp, kind, errors, blocked_before, blocked):
        code = resp.status_code
        if errors:
            return FAIL, f"HTTP {code}; " + _describe_exc(errors[0])
        wrote = len(blocked) > blocked_before
        if code >= 500:
            return FAIL, f"HTTP {code}"
        if code in (401, 403):
            return FAIL, f"HTTP {code} (access refused for the check user)"
        if code == 404:
            return FAIL, "HTTP 404 (page missing)"
        if 300 <= code < 400:
            loc = resp.headers.get("Location", "")
            if "/login" in loc:
                return FAIL, "redirected to login (session not recognised)"
            if kind == "api":
                return FAIL, f"HTTP {code} redirect from an API"
            return (WARN if wrote else PASS), f"redirects to {loc.split('?')[0]}" + (
                "; tried to write (blocked)" if wrote else "")
        if code >= 400:
            detail = ""
            if resp.is_json:
                body = resp.get_json(silent=True) or {}
                detail = _scrub(body.get("error", ""))
            return FAIL, f"HTTP {code}" + (f": {detail}" if detail else "")
        if kind == "api" and resp.is_json:
            body = resp.get_json(silent=True)
            if isinstance(body, dict) and body.get("success") is False:
                if wrote:
                    return WARN, "tried to write to the database (blocked)"
                return FAIL, "returned an error: " + (_scrub(body.get("error", "")) or "no reason given")
        if wrote:
            return WARN, "tried to write to the database (blocked)"
        return PASS, ""

    def call(self, method, path, kind="page", json=None):
        errors = []
        token = _request_errors.set(errors)
        blocked = _blocked_writes.get()
        before = len(blocked) if blocked is not None else 0
        try:
            if method == "GET":
                resp = self.client.get(path, base_url=self.base,
                                       headers={"Accept": "application/json"} if kind == "api" else None)
            else:
                resp = self.client.post(path, base_url=self.base, json=json or {})
            try:
                return self._grade(resp, kind, errors, before, blocked or [])
            finally:
                resp.close()
        finally:
            _request_errors.reset(token)


def _on_request_exception(sender, exception, **extra):
    errs = _request_errors.get()
    if errs is not None:
        errs.append(exception)


def _area_plan(lob, today):
    """(area, label, method, path, kind, json) for the logged-in pass."""
    d = today.isoformat()
    week_ago = (today - datetime.timedelta(days=6)).isoformat()
    L = lob or ""
    return [
        ("dashboard", "home page", "GET", "/", "page", None),

        ("people", "roster page", "GET", "/people/", "page", None),
        ("people", "PTO page", "GET", "/people/pto", "page", None),
        ("people", "leave page", "GET", "/people/loa", "page", None),
        ("people", "accommodations page", "GET", "/people/accommodations", "page", None),
        ("people", "names list", "GET", "/people/api/names", "api", None),
        ("people", "expiry warnings", "GET", "/people/api/expiry-warnings", "api", None),

        ("scheduling", "scheduling page", "GET", "/scheduling/", "page", None),
        ("scheduling", "scheduling config page", "GET", "/scheduling/config/", "page", None),
        ("scheduling", "rosters page", "GET", "/scheduling/rosters/", "page", None),
        ("scheduling", "bidding page", "GET", "/scheduling/bidding", "page", None),
        ("scheduling", "load schedule", "POST", "/scheduling/load", "api",
         {"lob": L, "start_date": d, "end_date": d}),
        ("scheduling", "coverage", "POST", "/scheduling/coverage", "api",
         {"lob": L, "date": d, "shifts": []}),
        ("scheduling", "forecast demand", "POST", "/scheduling/forecast-demand", "api",
         {"lob": L, "start_date": d, "end_date": d}),
        ("scheduling", "WFM import status", "GET", "/scheduling/import/wfm/status", "api", None),

        ("forecasting", "forecasting page", "GET", "/forecasting/", "page", None),
        ("forecasting", "forecast data", "POST", "/forecasting/data", "api",
         {"lob": L, "start_date": d, "end_date": d}),
        ("forecasting", "interval forecast", "POST", "/forecasting/api/intervals", "api",
         {"lob": L, "date": d}),
        ("forecasting", "accuracy", "POST", "/forecasting/accuracy", "api",
         {"lob": L, "start_date": week_ago, "end_date": d}),

        ("capacity", "capacity home", "GET", "/capacity/", "page", None),
        ("capacity", "capacity plan", "GET", "/capacity/plan", "page", None),
        ("capacity", "capacity summary", "GET", "/capacity/summary", "page", None),
        ("capacity", "capacity sources", "GET", "/capacity/sources", "page", None),
        ("capacity", "long-range plan", "GET", "/capacity/longrange", "page", None),

        ("realtime", "real-time page", "GET", "/realtime/", "page", None),
        ("realtime", "real-time reports page", "GET", "/realtime/reports", "page", None),
        ("realtime", "VTO/OT page", "GET", "/realtime/vto-ot", "page", None),
        ("realtime", "intraday bundle", "POST", "/realtime/api/bundle", "api",
         {"lob": L, "date": d}),
        ("realtime", "interval report", "POST", "/realtime/reports/interval", "api",
         {"lob": L, "date": d}),
        ("realtime", "sync status", "GET", "/sync/realtime/status", "api", None),

        ("data_import", "data import page", "GET", "/data/", "page", None),
        ("data_import", "manual entry page", "GET", "/data/manual", "page", None),
        ("data_import", "bulk actuals page", "GET", "/data/bulk-actuals", "page", None),
        ("data_import", "import schemas", "GET", "/data/schemas", "api", None),

        ("attendance", "attendance page", "GET", "/attendance/", "page", None),
        ("attendance", "attendance dashboard", "POST", "/attendance/api/dashboard", "api", {"date": d}),
        ("attendance", "attendance events", "POST", "/attendance/api/events/range", "api",
         {"start": week_ago, "end": d}),
        ("attendance", "attendance codes", "GET", "/attendance/api/codes", "api", None),

        ("notifications", "unread count", "POST", "/notifications/api/unread-count", "api", {}),
        ("notifications", "notification list", "POST", "/notifications/api/list", "api", {"limit": 5}),

        ("shift_notes", "shift notes page", "GET", "/shift-notes/", "page", None),
        ("shift_notes", "shift notes list", "POST", "/shift-notes/api/list", "api",
         {"start_date": week_ago, "end_date": d}),

        ("reports", "reports page", "GET", "/reports/", "page", None),
        ("reports", "summary report", "POST", "/reports/api/summary", "api", {"days": 7}),

        ("approvals", "approvals page", "GET", "/approvals/", "page", None),
        ("team_calendar", "team calendar page", "GET", "/team-calendar/", "page", None),
        ("quality", "quality page", "GET", "/quality/", "page", None),
        ("wfm_tickets", "tickets page", "GET", "/wfm-tickets/", "page", None),
        ("wfm_tickets", "ticket dropdowns", "GET", "/wfm-tickets/api/dropdown-data", "api", None),

        ("settings", "settings home", "GET", "/settings/", "page", None),
        ("settings", "users", "GET", "/settings/users", "page", None),
        ("settings", "customization", "GET", "/settings/customization", "page", None),
        ("settings", "activities", "GET", "/settings/activities", "page", None),
        ("settings", "contracts", "GET", "/settings/contracts", "page", None),
        ("settings", "planning units", "GET", "/settings/planning-units", "page", None),
        ("settings", "skills", "GET", "/settings/skills", "page", None),
        ("settings", "selections", "GET", "/settings/selections", "page", None),
        ("settings", "shift sequences", "GET", "/settings/shift-sequences", "page", None),
        ("settings", "planning calendars", "GET", "/settings/planning-calendars", "page", None),
        ("settings", "connections", "GET", "/settings/connections", "page", None),
        ("settings", "activity log", "GET", "/settings/activity-log", "page", None),

        ("other_pages", "announcements", "GET", "/announcements/", "page", None),
        ("other_pages", "payroll", "GET", "/payroll/", "page", None),
        ("other_pages", "training", "GET", "/training/", "page", None),
        ("other_pages", "support", "GET", "/support/", "page", None),
        ("other_pages", "employee documents", "GET", "/employee-docs/", "page", None),
        ("other_pages", "help guide", "GET", "/help/", "page", None),
        ("other_pages", "audit log", "GET", "/audit-log/", "page", None),
    ]


# Areas whose calls need a LOB name to mean anything
_NEEDS_LOB = {"/scheduling/load", "/scheduling/coverage", "/scheduling/forecast-demand",
              "/forecasting/data", "/forecasting/api/intervals", "/forecasting/accuracy",
              "/realtime/api/bundle", "/realtime/reports/interval"}

# What the demo account (used for prospect demos) gets checked on
_DEMO_PATHS = {"/", "/scheduling/", "/forecasting/", "/realtime/", "/people/", "/attendance/",
               "/reports/", "/scheduling/load", "/scheduling/coverage", "/scheduling/forecast-demand",
               "/forecasting/accuracy", "/realtime/api/bundle", "/attendance/api/dashboard",
               "/notifications/api/list", "/shift-notes/api/list", "/reports/api/summary",
               "/quality/"}


def _run_area_checks(run, app, include_demo):
    from app.models import db
    admin, demo, agent = _pick_users()
    today = _today()

    # ---- login / auth ----
    anon = _Caller(app)
    run.check("login", "login page", lambda: anon.call("GET", "/login"))
    run.check("login", "public landing page", lambda: anon.call("GET", "/"))
    run.check("login", "basic health", lambda: anon.call("GET", "/health", kind="api"))

    def _protected():
        r = anon.client.get("/scheduling/", base_url=anon.base)
        try:
            loc = r.headers.get("Location", "")
            if r.status_code in (301, 302, 303, 307, 308) and "/login" in loc:
                return PASS, "signed-out visitors are sent to login"
            return FAIL, f"scheduling page answered HTTP {r.status_code} without a login"
        finally:
            r.close()
    run.check("login", "pages need a login", _protected)

    if admin is None:
        run.add("login", "check user", FAIL, detail=(
            "no active admin account found to check pages with "
            f"(set {USER_ENV} to choose one)"))
        return
    run.add("login", "check user", PASS, detail=f"checking as an account with role {admin.role}")

    lob = _first_lob(getattr(admin, "organization_id", None))
    db.session.rollback()
    caller = _Caller(app, admin)
    for area, label, method, path, kind, payload in _area_plan(lob, today):
        if path in _NEEDS_LOB and not lob:
            if run.wanted(area):
                run.add(area, label, WARN, detail="no active planning unit (LOB) to test with")
            continue
        run.check(area, label,
                  lambda m=method, p=path, k=kind, j=payload: caller.call(m, p, k, j))

    # ---- forecast export: not run (memory) ----
    if run.wanted("forecasting"):
        def _export_parts():
            from openpyxl import Workbook
            import io
            wb = Workbook()
            wb.active.append(["Date", "LOB", "Offered"])
            buf = io.BytesIO()
            wb.save(buf)
            if "forecasting.export_forecast" not in app.view_functions:
                return FAIL, "export route is missing"
            return PASS, "export route present and workbook writer works (full export not run, to save memory)"
        run.check("forecasting", "export pieces", _export_parts)

    # ---- agent portal ----
    if agent is not None:
        ac = _Caller(app, agent)
        for label, path in (("agent portal", "/portal/"), ("my schedule", "/my-schedule/"),
                            ("my time off", "/my-time-off/")):
            run.check("agent_portal", label, lambda p=path: ac.call("GET", p))
    elif run.wanted("agent_portal"):
        run.add("agent_portal", "agent portal", SKIP, detail="no active agent account linked to an employee")

    # ---- demo account (what prospects see) ----
    if include_demo and run.wanted("demo"):
        if demo is None:
            run.add("demo", "demo account", SKIP, detail="no demo account found")
        else:
            dc = _Caller(app, demo)
            try:
                from app.demo_data import DEMO_LOBS
                demo_lob = DEMO_LOBS[0]
            except Exception:
                demo_lob = "Sales Support"
            for area, label, method, path, kind, payload in _area_plan(demo_lob, today):
                if path not in _DEMO_PATHS:
                    continue
                run.check("demo", f"{area}: {label}",
                          lambda m=method, p=path, k=kind, j=payload: dc.call(m, p, k, j))


# ═══════════════════════════════════════════════════════════════
# ROUTE
# ═══════════════════════════════════════════════════════════════

def _authorised():
    expected = os.environ.get(TOKEN_ENV, "")
    if not expected:
        return False
    given = request.headers.get("X-Health-Token", "")
    if not given:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            given = auth[7:].strip()
    if not given:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


_signal_connected = []


@health_full_bp.route("/health/full", methods=["GET"])
def health_full():
    if not _authorised():
        abort(404)

    from app.models import db
    from flask import got_request_exception

    app = current_app._get_current_object()
    _install_guard(db.engine)
    if not _signal_connected:
        got_request_exception.connect(_on_request_exception, app)
        _signal_connected.append(True)

    only = {a.strip() for a in request.args.get("areas", "").split(",") if a.strip()} or None
    include_demo = request.args.get("demo", "1") not in ("0", "false", "no")

    rss_start = _rss_mb()
    run = _Run(only)
    ro_token = _read_only.set(True)
    blocked_token = _blocked_writes.set([])
    try:
        db.session.rollback()   # start a fresh (read-only) transaction

        run.check("deploy", "settings", _check_config)
        run.check("deploy", "code scan (undefined names)", _check_code_scan)
        run.check("deploy", "templates compile", _check_templates)
        run.check("deploy", "routes", _check_routes)

        run.check("database", "connection", _check_db_connection)
        run.check("database", "migrations at head", _check_migrations)
        run.check("database", "tables match models", _check_schema)

        run.check("connections", "Google Sheets", _check_google_sheets)
        run.check("connections", "realtime sync", _check_realtime_sync)

        db_ok = all(c["status"] != FAIL for c in run.areas.get("database", [])
                    if c["name"] == "connection")
        if db_ok:
            _run_area_checks(run, app, include_demo)
        else:
            run.add("login", "area checks", SKIP, detail="database is down; page checks not run")
    finally:
        try:
            db.session.rollback()
        except Exception:
            pass
        _blocked_writes.reset(blocked_token)
        _read_only.reset(ro_token)

    overall, counts, areas = run.result()
    rss_end = _rss_mb()
    body = {
        "status": overall,
        "checked_at": datetime.datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:12] or None,
        "duration_ms": int((time.monotonic() - run.started) * 1000),
        "memory_mb": {"start": rss_start, "end": rss_end},
        "summary": counts,
        "areas": areas,
    }
    if overall == FAIL:
        log.warning("Full health check failed: %s fail, %s warn", counts[FAIL], counts[WARN])
    resp = jsonify(body)
    resp.status_code = 503 if overall == FAIL else 200
    resp.headers["Cache-Control"] = "no-store"
    return resp
