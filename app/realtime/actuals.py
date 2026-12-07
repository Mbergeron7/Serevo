"""
realtime/actuals.py — Access layer for ACD actuals
==================================================
Interval call statistics and agent status events can come from:
  1. Demo generator (demo users)
  2. Database tables (CSV upload / API connector)
  3. Google Sheet tabs 'ACTUALS RAW' and 'AGENT STATUS RAW'

All functions return plain dicts so report builders never touch the ORM.

Interval actual dict:
  {time "HH:MM", timestamp "YYYY-MM-DD HH:MM", offered, answered,
   answered_within, abandoned, rolled, asa, aht, max_queued}

Agent event dict:
  {employee, employee_id, status, start "YYYY-MM-DD HH:MM:SS", end|None}
"""

import datetime
import logging

log = logging.getLogger("serevo.actuals")

TAB_ACTUALS = "ACTUALS RAW"
TAB_AGENT_STATUS = "AGENT STATUS RAW"

# ── Database-driven status classification ─────────────────────
# Instead of hardcoding status names, we build the sets from the
# client's configured SegmentCode (Activity) records.  The sets
# are cached and refreshed every 5 minutes.
#
# activity_type on SegmentCode determines classification:
#   presence  → productive / logged-in
#   break     → logged-in (not productive)
#   meeting   → logged-in (not productive) — includes ooq activities
#   absence   → offline
#   vacation  → offline
#
# is_productive flag on the SegmentCode further refines it.

import time as _time

_status_sets_cache = {"ts": 0, "productive": set(), "logged_in": set(), "offline": set()}
_STATUS_SETS_TTL = 300  # 5 minutes


def _build_status_sets():
    """Build status classification sets from the client's SegmentCode records."""
    productive = set()
    logged_in = set()
    offline = set()
    try:
        from app.models import SegmentCode
        codes = SegmentCode.query.filter_by(is_active=True).all()
        for sc in codes:
            label = sc.label.strip().lower()
            at = (sc.activity_type or "presence").lower()

            if at in ("absence", "vacation"):
                offline.add(label)
            else:
                # presence, break, meeting — all count as logged in
                logged_in.add(label)
                if sc.is_productive:
                    productive.add(label)

            # Also add any external ID labels that the client mapped
            for ext_id in (sc.get_external_ids() or []):
                ext_lower = ext_id.strip().lower()
                if at in ("absence", "vacation"):
                    offline.add(ext_lower)
                else:
                    logged_in.add(ext_lower)
                    if sc.is_productive:
                        productive.add(ext_lower)
    except Exception:
        pass

    # Bare-minimum fallback if DB is empty or unreachable
    if not logged_in:
        logged_in = {"ready", "on call", "break", "lunch", "available", "busy"}
        productive = {"ready", "on call", "available", "busy"}
        offline = {"offline", "logged out"}

    return productive, logged_in, offline


def _get_status_sets():
    """Return cached (productive, logged_in, offline) sets, refreshing every 5 min."""
    now = _time.time()
    if now - _status_sets_cache["ts"] > _STATUS_SETS_TTL or not _status_sets_cache["logged_in"]:
        p, l, o = _build_status_sets()
        _status_sets_cache["productive"] = p
        _status_sets_cache["logged_in"] = l
        _status_sets_cache["offline"] = o
        _status_sets_cache["ts"] = now
    return _status_sets_cache["productive"], _status_sets_cache["logged_in"], _status_sets_cache["offline"]


# Keep these names exported for backwards compatibility — they now
# delegate to the cached DB-driven sets.
@property
def _lazy_productive():
    return _get_status_sets()[0]

PRODUCTIVE_STATUSES = set()   # populated on first use via _get_status_sets()
LOGGED_IN_STATUSES = set()
OFFLINE_STATUSES = set()


def is_logged_in(status):
    """Check if status represents a logged-in state.
    Uses the client's configured activities, not hardcoded names."""
    _, logged_in, _ = _get_status_sets()
    s = str(status or "").strip().lower()
    return s in logged_in


def _parse_ts(v):
    s = str(v or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M"):
        try:
            return datetime.datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def _num(v, default=None):
    try:
        s = str(v).replace(",", "").strip()
        return float(s) if s not in ("", "None") else default
    except (TypeError, ValueError):
        return default


def is_productive(status):
    """Check if status represents productive time.
    Uses the client's configured activities, not hardcoded names."""
    productive, _, _ = _get_status_sets()
    s = str(status or "").strip().lower()
    return s in productive


# ── Interval actuals ──────────────────────────────────────────

def get_interval_actuals(lob, date_obj, user=None, sheet=None):
    """Return list of interval actual dicts for one LOB + date (sorted)."""
    if user and user.get("is_demo"):
        from app.demo_data import get_demo_interval_actuals
        return get_demo_interval_actuals(lob, date_obj)

    rows = _db_interval_actuals(lob, date_obj)
    if rows is None or not rows:
        sheet_rows = _sheet_interval_actuals(lob, date_obj, sheet)
        if sheet_rows:
            rows = sheet_rows
    result = sorted(rows or [], key=lambda r: r["time"])
    return result


def _db_interval_actuals(lob, date_obj):
    try:
        from app.models import db, IntervalActual, PlanningUnit, org_scope_pu
        from collections import defaultdict
        pu = org_scope_pu().filter(db.func.lower(PlanningUnit.name) == lob.lower()).first()
        if not pu:
            return []
        start = datetime.datetime.combine(date_obj, datetime.time.min)
        end = start + datetime.timedelta(days=1)
        rows = IntervalActual.query.filter(
            IntervalActual.planning_unit_id == pu.id,
            IntervalActual.timestamp >= start,
            IntervalActual.timestamp < end,
        ).order_by(IntervalActual.timestamp).all()

        # Aggregate across routes: a PU with multiple routes can have
        # separate rows per route for the same interval.  SUM volume
        # metrics and weighted-average rate metrics per interval.
        #
        # Step 1: per (time, route_id) — max to dedup legacy copies
        # (same data stored with route_id=NULL and a real route_id).
        per_route = defaultdict(lambda: {
            "offered": 0, "answered": 0, "answered_within": 0,
            "abandoned": 0, "rolled": 0,
            "asa": 0.0, "aht": 0.0, "max_queued": None,
        })
        ts_map = {}  # time_s -> timestamp for output
        for r in rows:
            ts = r.timestamp
            time_s = ts.strftime("%H:%M")
            route = r.route_id or "__none__"
            key = (time_s, route)
            b = per_route[key]
            b["offered"]         = max(b["offered"],         int(r.offered or 0))
            b["answered"]        = max(b["answered"],        int(r.answered or 0))
            b["answered_within"] = max(b["answered_within"], int(r.answered_within or 0))
            b["abandoned"]       = max(b["abandoned"],       int(r.abandoned or 0))
            b["rolled"]          = max(b["rolled"],          int(r.rolled or 0))
            if r.asa_secs is not None:
                b["asa"] = max(b["asa"], float(r.asa_secs))
            if r.aht_secs is not None:
                b["aht"] = max(b["aht"], float(r.aht_secs))
            if r.max_queued is not None:
                b["max_queued"] = max(b["max_queued"] or 0, r.max_queued)
            ts_map[time_s] = ts

        # Step 2: sum across routes per interval
        buckets = defaultdict(lambda: {
            "offered": 0, "answered": 0, "answered_within": 0,
            "abandoned": 0, "rolled": 0,
            "asa_w": 0.0, "asa_n": 0, "aht_w": 0.0, "aht_n": 0,
            "max_queued": None,
        })
        for (time_s, _route), vals in per_route.items():
            b = buckets[time_s]
            b["offered"]         += vals["offered"]
            b["answered"]        += vals["answered"]
            b["answered_within"] += vals["answered_within"]
            b["abandoned"]       += vals["abandoned"]
            b["rolled"]          += vals["rolled"]
            ans = vals["answered"]
            if vals["asa"] > 0 and ans > 0:
                b["asa_w"] += vals["asa"] * ans
                b["asa_n"] += ans
            if vals["aht"] > 0 and ans > 0:
                b["aht_w"] += vals["aht"] * ans
                b["aht_n"] += ans
            if vals["max_queued"] is not None:
                b["max_queued"] = max(b["max_queued"] or 0, vals["max_queued"])

        result = []
        for time_s in sorted(buckets.keys()):
            b = buckets[time_s]
            ts = ts_map[time_s]
            result.append({
                "time": time_s,
                "timestamp": ts.strftime("%Y-%m-%d %H:%M"),
                "offered": b["offered"],
                "answered": b["answered"],
                "answered_within": b["answered_within"],
                "abandoned": b["abandoned"],
                "rolled": b["rolled"],
                "asa": round(b["asa_w"] / b["asa_n"], 1) if b["asa_n"] else None,
                "aht": round(b["aht_w"] / b["aht_n"], 1) if b["aht_n"] else None,
                "max_queued": b["max_queued"],
            })
        return result
    except Exception as e:
        try:
            from app.models import db as _db
            _db.session.rollback()
        except Exception:
            pass
        log.debug(f"DB actuals unavailable: {e}")
        return None


def _sheet_records(tab, sheet=None, date_col=None, date_obj=None):
    """Read sheet tab rows as dicts.  When *date_col* and *date_obj* are given
    the rows are filtered to today+yesterday before building dicts (avoids
    timeout on large sheets)."""
    try:
        if sheet is None:
            from app.data_source import _open_capacity_sheet
            sheet, err = _open_capacity_sheet()
            if err:
                return []
        ws = sheet.worksheet(tab)
        all_vals = ws.get_all_values()
        if not all_vals:
            return []
        headers = all_vals[0]
        data_rows = all_vals[1:]
        # Optional date filtering to trim large sheets before dict construction
        if date_col and date_obj and date_col in headers:
            idx = headers.index(date_col)
            today_pfx = date_obj.strftime("%Y-%m-%d")
            yest_pfx = (date_obj - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            data_rows = [r for r in data_rows if str(r[idx]).startswith(today_pfx) or str(r[idx]).startswith(yest_pfx)]
        return [dict(zip(headers, r)) for r in data_rows]
    except Exception as e:
        log.debug(f"Sheet tab {tab} unavailable: {e}")
        return []


def _sheet_interval_actuals(lob, date_obj, sheet=None):
    target = date_obj.strftime("%Y-%m-%d")
    out = []
    for r in _sheet_records(TAB_ACTUALS, sheet, date_col="Timestamp", date_obj=date_obj):
        if str(r.get("LOB", "")).strip().lower() != lob.lower():
            continue
        ts = _parse_ts(r.get("Timestamp"))
        if not ts or ts.strftime("%Y-%m-%d") != target:
            continue
        answered = int(_num(r.get("Answered"), 0) or 0)
        aw = _num(r.get("Answered Within")) or _num(r.get("Answered WI")) or _num(r.get("Answered_WI"))
        out.append({
            "time": ts.strftime("%H:%M"),
            "timestamp": ts.strftime("%Y-%m-%d %H:%M"),
            "offered": int(_num(r.get("Offered"), 0) or 0),
            "answered": answered,
            "answered_within": int(aw) if aw is not None else answered,
            "abandoned": int(_num(r.get("Abandoned"), 0) or 0),
            "rolled": int(_num(r.get("Rolled"), 0) or 0),
            "asa": _num(r.get("ASA")),
            "aht": _num(r.get("AHT")),
            "max_queued": (int(_num(r.get("Max Queued"))) if _num(r.get("Max Queued")) is not None else None),
        })
    return out


# ── Agent status events ───────────────────────────────────────

def get_agent_events(date_obj, user=None, sheet=None, employee_ext_ids=None):
    """Return agent status events overlapping the given date.
    employee_ext_ids: optional set of external IDs to restrict to."""
    if user and user.get("is_demo"):
        from app.demo_data import get_demo_agent_events
        events = get_demo_agent_events(date_obj)
    else:
        events = _db_agent_events(date_obj)
        if not events:
            events = _sheet_agent_events(date_obj, sheet)
    if employee_ext_ids is not None:
        ids = {str(i) for i in employee_ext_ids}
        events = [e for e in events if str(e["employee_id"]) in ids]
    return sorted(events, key=lambda e: (e["employee"], e["start"]))


def _db_agent_events(date_obj):
    try:
        from app.models import AgentStatusEvent
        start = datetime.datetime.combine(date_obj, datetime.time.min)
        end = start + datetime.timedelta(days=1)
        rows = AgentStatusEvent.query.filter(
            AgentStatusEvent.start_ts < end,
            (AgentStatusEvent.end_ts.is_(None)) | (AgentStatusEvent.end_ts >= start),
        ).order_by(AgentStatusEvent.start_ts).all()
        return [r.to_dict() for r in rows]
    except Exception as e:
        try:
            from app.models import db as _db
            _db.session.rollback()
        except Exception:
            pass
        log.debug(f"DB agent events unavailable: {e}")
        return []


def _sheet_agent_events(date_obj, sheet=None):
    target = date_obj.strftime("%Y-%m-%d")
    out = []
    name_by_id = {}
    try:
        from app.people.manager import get_employees
        emps, _ = get_employees(sheet)
        for e in emps or []:
            name_by_id[str(e.get("Employee ID", ""))] = f"{e.get('First Name','')} {e.get('Last Name','')}".strip()
    except Exception:
        pass
    for r in _sheet_records(TAB_AGENT_STATUS, sheet, date_col="Start", date_obj=date_obj):
        start = _parse_ts(r.get("Start"))
        if not start:
            continue
        end = _parse_ts(r.get("End"))
        if start.strftime("%Y-%m-%d") != target and not (end and end.strftime("%Y-%m-%d") == target):
            continue
        ext = str(r.get("Employee ID", "")).strip()
        out.append({
            "employee": r.get("Employee") or name_by_id.get(ext, ext),
            "employee_id": ext,
            "status": str(r.get("Status", "")).strip(),
            "start": start.strftime("%Y-%m-%d %H:%M:%S"),
            "end": end.strftime("%Y-%m-%d %H:%M:%S") if end else None,
        })
    return out
