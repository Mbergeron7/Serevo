"""
routes/realtime.py — Real-Time Monitoring blueprint
====================================================
Live queue monitoring, adherence, and staffing alerts.
"""

import logging
import datetime
import time
import threading

from flask import (Blueprint, render_template, request, jsonify)
from app.auth import login_required, supervisor_required, get_current_user
from app.constants import LOB_ALL_LABEL, to_local
from app.utils.timezone import get_app_timezone

log = logging.getLogger("serevo.realtime")


def _parse_lob_param(payload):
    """Parse lob/lobs from request payload.  Returns (lob_label, lob_list_or_none).
    lob_label is a single LOB name or LOB_ALL_LABEL.
    lob_list_or_none is a list of specific LOBs when multi-select, else None."""
    lobs_arr = payload.get("lobs")
    lob_str = (payload.get("lob", "") or "").strip()
    # If lobs array provided (multi-select), use it
    if isinstance(lobs_arr, list) and lobs_arr:
        lobs_arr = [l.strip() for l in lobs_arr if isinstance(l, str) and l.strip()]
        if len(lobs_arr) == 1:
            return lobs_arr[0], None
        if lobs_arr:
            return LOB_ALL_LABEL, lobs_arr
    # Comma-separated in lob param
    if lob_str and "," in lob_str:
        parts = [p.strip() for p in lob_str.split(",") if p.strip()]
        if len(parts) == 1:
            return parts[0], None
        return LOB_ALL_LABEL, parts
    return lob_str or LOB_ALL_LABEL, None

realtime_bp = Blueprint("realtime", __name__, url_prefix="/realtime")

# ── Dismissed unscheduled agents (in-memory, resets on restart/new day) ──
_dismissed_unsched_lock = threading.Lock()
_dismissed_unsched: dict[str, set] = {}  # {"YYYY-MM-DD": {uid1, uid2, ...}}


def _get_dismissed_today() -> set:
    """Return the set of UIDs dismissed for today."""
    today_str = datetime.date.today().isoformat()
    with _dismissed_unsched_lock:
        # Clean old days
        for k in list(_dismissed_unsched.keys()):
            if k != today_str:
                del _dismissed_unsched[k]
        return _dismissed_unsched.get(today_str, set()).copy()


def _dismiss_uid(uid: str):
    """Add a UID to today's dismissed set."""
    today_str = datetime.date.today().isoformat()
    with _dismissed_unsched_lock:
        _dismissed_unsched.setdefault(today_str, set()).add(uid)


@realtime_bp.teardown_request
def _rollback_on_error(exc):
    """Roll back the DB session if any unhandled exception occurred,
    preventing PendingRollbackError from poisoning subsequent requests."""
    if exc is not None:
        try:
            from app.models import db
            db.session.rollback()
        except Exception:
            pass


def _all_lobs(user):
    """Return list of LOB names for the current user."""
    if user and user.get("is_demo"):
        from app.demo_data import DEMO_LOBS
        return list(DEMO_LOBS)
    from app.realtime.engine import get_available_lobs
    return get_available_lobs()


# Google Sheet is no longer needed — DATA_SOURCE=postgres reads from the DB.
# Engine functions accept sheet=None and use DB first, with sheet fallback.
def _get_sheet():
    """Legacy helper — returns None so engine functions use the DB.
    The engine's own fallback will try Google Sheets if DB returns nothing."""
    return None


# ── Direct Google Sheet reading for live agent status ─────────
# Bypasses the 2-minute DB sync for near-real-time agent status,
# matching the old portal's approach of reading the sheet directly.

AGENT_STATUS_SHEET_ID = "15k9ahqgtuaigy4c7YNe2qy-OimAsjlbDQqd6F3VEt_g"
_SHEET_CACHE_TTL = 60  # seconds — balance freshness vs Google Sheets load
_sheet_cache = {}       # key -> (timestamp, data)
_sheet_cache_lock = threading.Lock()
_sheet_fetch_lock = threading.Lock()  # prevents thundering-herd fetches

# Response-level cache for live-agents (avoids DB queries on every poll)
_live_agents_cache = {}  # key -> (timestamp, response_dict)
_live_agents_cache_lock = threading.Lock()
_LIVE_AGENTS_CACHE_TTL = 15  # seconds

# Dialer status SID → human-readable name
def _build_status_map():
    """Build external-ID → label map from SegmentCode (activities) AND
    ExternalStatusMapping in the DB.  Both sources are merged so that
    mappings added through either the Activity-code editor or the
    External-Status-Mapping UI are honoured in the live view.
    Cached for 5 minutes to avoid hitting the DB on every refresh."""
    m = {}
    try:
        from app.models import SegmentCode
        codes = SegmentCode.query.all()
        for sc in codes:
            for ext_id in (sc.get_external_ids() or []):
                m[ext_id.strip()] = sc.label
    except Exception as e:
        log.warning("Could not build status map from SegmentCode: %s", e)

    try:
        from app.models import ExternalStatusMapping, SegmentCode as SC, db as _db
        mappings = (
            _db.session.query(ExternalStatusMapping.external_status, SC.label)
            .join(SC, ExternalStatusMapping.segment_code_id == SC.id)
            .all()
        )
        for ext, label in mappings:
            m[ext.strip()] = label
    except Exception as e:
        log.warning("Could not build status map from ExternalStatusMapping: %s", e)

    return m


_status_map_cache = {"ts": 0, "map": {}}
_STATUS_MAP_TTL = 300  # 5 minutes


def _get_status_map():
    """Return cached external-ID → label map, refreshing every 5 min."""
    import time as _t
    now = _t.time()
    if now - _status_map_cache["ts"] > _STATUS_MAP_TTL or not _status_map_cache["map"]:
        _status_map_cache["map"] = _build_status_map()
        _status_map_cache["ts"] = now
    return _status_map_cache["map"]

# Dialer timestamps arrive in the ACD feed timezone.
# Compute offset to the app timezone dynamically to handle DST.
def _cp_tz_offset_hours():
    """Return hours to add to ACD tz to get app tz.  Handles DST correctly."""
    try:
        from zoneinfo import ZoneInfo
        from app.utils.timezone import get_acd_timezone_name, get_app_timezone_name
        now = datetime.datetime.now(datetime.timezone.utc)
        acd_off = now.astimezone(ZoneInfo(get_acd_timezone_name())).utcoffset()
        app_off = now.astimezone(ZoneInfo(get_app_timezone_name())).utcoffset()
        return (app_off - acd_off).total_seconds() / 3600
    except Exception:
        return 1  # fallback


def _parse_datetime_str(s):
    """Parse a datetime string from the agent status sheet."""
    s = str(s or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            pass
    # Handle single-digit seconds like "2024-10-07 8:30:5"
    parts = s.split(" ")
    if len(parts) == 2:
        time_parts = parts[1].split(":")
        if len(time_parts) >= 2:
            padded = parts[0] + " " + ":".join(p.zfill(2) for p in time_parts)
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    return datetime.datetime.strptime(padded, fmt)
                except ValueError:
                    pass
    return None


def _read_one_agent_sheet(client, sheet_key, tab_name, column_mapping=None):
    """Read one agent-status Google Sheet tab.
    Returns list of dicts with keys: user_id, start_time, c_activity_sid.
    column_mapping: optional dict from the feed's column_mapping config,
    mapping canonical names to actual sheet column names."""
    doc = client.open_by_key(sheet_key)
    if tab_name:
        ws = doc.worksheet(tab_name)
    else:
        ws = doc.get_worksheet(0)

    header_row = ws.row_values(1)
    if not header_row:
        return []

    # Build reverse mapping: canonical name → sheet column name
    # The feed's column_mapping maps sheet_column → canonical_field,
    # but we need canonical → sheet_column for lookup
    custom_map = {}
    if column_mapping:
        try:
            import json
            cm = json.loads(column_mapping) if isinstance(column_mapping, str) else column_mapping
            # cm is {canonical: sheet_col} or {sheet_col: canonical}
            # Try to figure out which format — if values look like our canonical names, reverse it
            canonical_names = {"user_id", "start_time", "c_activity_sid", "agent_id", "status", "timestamp"}
            if any(v in canonical_names for v in cm.values()):
                # {sheet_col: canonical} format — reverse it
                custom_map = {v: k for k, v in cm.items()}
            else:
                custom_map = cm
        except Exception:
            pass

    # Map canonical names to actual column names (using custom mapping or defaults)
    needed = {
        "user_id": custom_map.get("user_id", custom_map.get("agent_id", "user_id")),
        "start_time": custom_map.get("start_time", custom_map.get("timestamp", "start_time")),
        "c_activity_sid": custom_map.get("c_activity_sid", custom_map.get("status", "c_activity_sid")),
    }
    col_map = {}
    header_lower = {h.strip().lower(): i for i, h in enumerate(header_row)}
    for canonical, sheet_col in needed.items():
        # Try exact match first, then case-insensitive
        if sheet_col in header_row:
            col_map[canonical] = header_row.index(sheet_col) + 1
        elif sheet_col.lower() in header_lower:
            col_map[canonical] = header_lower[sheet_col.lower()] + 1

    if "start_time" not in col_map:
        all_vals = ws.get_all_values()
        return [dict(zip(header_row, r)) for r in all_vals[1:]] if all_vals else []

    all_vals = ws.get_all_values()
    _now = datetime.datetime.now(get_app_timezone())
    today_pfx = _now.strftime("%Y-%m-%d")
    yest_pfx = (_now.date() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    st_idx = col_map["start_time"] - 1
    uid_idx = col_map.get("user_id", 0) - 1 if "user_id" in col_map else None
    sid_idx = col_map.get("c_activity_sid", 0) - 1 if "c_activity_sid" in col_map else None

    rows = []
    for r in all_vals[1:]:
        st_val = r[st_idx] if st_idx < len(r) else ""
        if st_val.startswith(today_pfx) or st_val.startswith(yest_pfx):
            rows.append({
                "user_id": r[uid_idx] if uid_idx is not None and uid_idx < len(r) else "",
                "start_time": st_val,
                "c_activity_sid": r[sid_idx] if sid_idx is not None and sid_idx < len(r) else "",
            })
    return rows


def _read_agent_status_sheet():
    """Read agent status rows from ALL configured agent-status Google Sheet feeds.
    Returns list of dicts with keys: user_id, start_time, c_activity_sid.
    Uses a 30-second cache to avoid hammering the API.
    A fetch lock prevents thundering-herd: only one thread fetches at a time,
    others wait and then get the freshly cached result."""
    cache_key = "agent_status"

    # Fast path: return cached data if fresh
    with _sheet_cache_lock:
        entry = _sheet_cache.get(cache_key)
        if entry:
            ts, data = entry
            if time.time() - ts < _SHEET_CACHE_TTL:
                return data

    # Serialize fetches so only one thread hits Google Sheets
    with _sheet_fetch_lock:
        # Re-check cache — another thread may have just populated it
        with _sheet_cache_lock:
            entry = _sheet_cache.get(cache_key)
            if entry:
                ts, data = entry
                if time.time() - ts < _SHEET_CACHE_TTL:
                    return data

        # Cache miss — fetch from Google Sheets
        try:
            from app.routes.realtime_sync import _get_gspread_client
            client, err = _get_gspread_client()
            if err:
                log.warning(f"Sheet auth failed: {err}")
                with _sheet_cache_lock:
                    entry = _sheet_cache.get(cache_key)
                    return entry[1] if entry else []

            # Discover all active agent-status feeds from the database
            from app.models import DataFeed, org_scope
            feeds = org_scope(DataFeed.query, DataFeed).filter_by(feed_type="agent_status", is_active=True).all()

            rows = []
            if feeds:
                for feed in feeds:
                    try:
                        feed_rows = _read_one_agent_sheet(
                            client, feed.sheet_key, feed.sheet_tab,
                            column_mapping=feed.column_mapping
                        )
                        log.info(f"Agent status feed '{feed.name}' tab '{feed.sheet_tab or '0'}': {len(feed_rows)} rows")
                        rows.extend(feed_rows)
                    except Exception as fe:
                        log.error(f"Failed to read feed '{feed.name}': {fe}")
            else:
                # Fallback to hardcoded sheet ID if no feeds configured
                feed_rows = _read_one_agent_sheet(
                    client, AGENT_STATUS_SHEET_ID, ""
                )
                rows.extend(feed_rows)

            log.info(f"Agent status sheets: fetched {len(rows)} total relevant rows from {len(feeds) if feeds else 1} feed(s)")

            # Don't cache suspiciously small results — serve stale
            if len(rows) < 5:
                with _sheet_cache_lock:
                    entry = _sheet_cache.get(cache_key)
                    if entry and len(entry[1]) >= 5:
                        log.warning(f"Sheet returned only {len(rows)} rows — serving stale")
                        return entry[1]

            with _sheet_cache_lock:
                _sheet_cache[cache_key] = (time.time(), rows)
            return rows

        except Exception as e:
            log.error(f"Direct sheet read failed: {e}")
            with _sheet_cache_lock:
                entry = _sheet_cache.get(cache_key)
                if entry:
                    log.warning("Serving stale cache after sheet error")
                    return entry[1]
            return []


def _get_live_agents_from_sheet():
    """Process agent status sheet rows into per-agent current status.
    Returns dict: { user_id: { status, current_since, minutes_in_status } }
    """
    from zoneinfo import ZoneInfo
    tz = get_app_timezone()
    now_est = datetime.datetime.now(tz).replace(tzinfo=None)
    today_str = now_est.strftime("%Y-%m-%d")
    yesterday_str = (now_est.date() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    rows = _read_agent_status_sheet()
    if not rows:
        return {}, now_est

    by_uid = {}
    for r in rows:
        uid = str(r.get("user_id", "") or "").strip()
        st = str(r.get("start_time", "") or "").strip()
        sid = str(r.get("c_activity_sid", "") or "").strip()
        if not uid:
            continue

        is_today = st.startswith(today_str)
        is_yesterday_cst = st.startswith(yesterday_str)
        if not is_today and not is_yesterday_cst:
            continue

        dt_cst = _parse_datetime_str(st)
        if not dt_cst:
            continue
        dt_est = dt_cst + datetime.timedelta(hours=_cp_tz_offset_hours())

        # For yesterday CST rows, only include if they fall on today in EST
        if is_yesterday_cst and dt_est.date() != now_est.date():
            continue

        status = _get_status_map().get(sid, "Unknown")
        by_uid.setdefault(uid, []).append({"dt": dt_est, "status": status})

    # Derive current status per agent (latest event)
    agent_now = {}
    for uid, events in by_uid.items():
        events.sort(key=lambda x: x["dt"])
        first = events[0]
        last = events[-1]
        mins = round((now_est - last["dt"]).total_seconds() / 60, 1)
        # Check if agent ever had a productive (logged-in) status today
        from app.realtime.actuals import _get_status_sets
        _productive_set, _, _ = _get_status_sets()
        had_productive = any(
            e["status"].strip().lower() in _productive_set
            for e in events
        )
        agent_now[uid] = {
            "status": last["status"],
            "current_since": to_local(last["dt"]).strftime("%H:%M"),
            "minutes_in_status": max(0, mins),
            "first_seen": first["dt"],  # for late detection
            "event_count": len(events),  # number of status events today
            "had_productive": had_productive,  # ever Ready/On-call today
        }

    return agent_now, now_est


# ── "All LOBs" aggregation helpers ─────────────────────────

def _aggregate_snapshots(user, date_obj, lob_filter=None):
    """Merge intraday snapshots across LOBs. lob_filter: optional list to restrict."""
    lobs = _all_lobs(user)
    if lob_filter:
        lobs = [l for l in lobs if l in lob_filter]
    is_demo = user and user.get("is_demo")
    sheet = None if is_demo else _get_sheet()

    combined_intervals = {}  # time -> {required, scheduled, offered, aht_sum, aht_cnt}
    all_shifts = []
    all_unassigned = []
    all_alerts = []
    current_interval = None
    current_time = None

    for lob_name in lobs:
        if is_demo:
            from app.demo_data import get_demo_realtime_snapshot
            snap = get_demo_realtime_snapshot(lob_name, date_obj)
        else:
            from app.realtime.engine import get_intraday_snapshot
            snap = get_intraday_snapshot(lob_name, date_obj, sheet)

        current_interval = snap.get("current_interval", current_interval)
        current_time = snap.get("current_time", current_time)

        for iv in snap.get("intervals", []):
            t = iv["time"]
            if t not in combined_intervals:
                combined_intervals[t] = {"required": 0, "scheduled": 0,
                                         "offered": 0.0, "aht_sum": 0.0, "aht_cnt": 0}
            c = combined_intervals[t]
            c["required"] += iv.get("required", 0)
            c["scheduled"] += iv.get("scheduled", 0)
            c["offered"] += iv.get("forecast_offered", 0)
            if iv.get("forecast_aht", 0) > 0:
                c["aht_sum"] += iv["forecast_aht"]
                c["aht_cnt"] += 1

        for s in snap.get("shifts", []):
            s_copy = dict(s)
            s_copy["employee"] = f"{s['employee']} ({lob_name})"
            all_shifts.append(s_copy)

        all_unassigned.extend(snap.get("unassigned", []))

        for a in snap.get("alerts", []):
            a_copy = dict(a)
            a_copy["message"] = f"[{lob_name}] {a['message']}"
            all_alerts.append(a_copy)

    # Build merged intervals list
    intervals = []
    for t in sorted(combined_intervals.keys()):
        c = combined_intervals[t]
        req = c["required"]
        sched = c["scheduled"]
        gap = sched - req
        pct = round((sched / req) * 100, 1) if req > 0 else (100.0 if sched > 0 else 0)
        avg_aht = round(c["aht_sum"] / c["aht_cnt"], 1) if c["aht_cnt"] > 0 else 0
        status = "critical" if pct < 70 and req > 0 else ("warning" if pct < 90 and req > 0 else ("over" if sched > req and req > 0 else "ok"))
        intervals.append({
            "time": t, "required": req, "scheduled": sched,
            "gap": round(gap, 1), "coverage_pct": pct,
            "forecast_offered": round(c["offered"], 1),
            "forecast_aht": avg_aht, "status": status,
        })

    # Current
    current = next((iv for iv in intervals if iv["time"] == current_interval), None)
    if not current:
        current = next((iv for iv in reversed(intervals) if iv["time"] <= (current_interval or "")), None)
    if not current:
        current = {"time": current_interval or "", "required": 0, "scheduled": 0,
                   "gap": 0, "coverage_pct": 0, "status": "ok",
                   "forecast_offered": 0, "forecast_aht": 0}

    understaffed = sum(1 for iv in intervals if iv["gap"] < 0)
    overstaffed = sum(1 for iv in intervals if iv["gap"] > 0 and iv["required"] > 0)
    avg_cov = sum(iv["coverage_pct"] for iv in intervals) / max(1, len(intervals))
    sev_order = {"critical": 0, "warning": 1, "info": 2}
    all_alerts.sort(key=lambda a: (sev_order.get(a["severity"], 9), a.get("time", "")))

    return {
        "lob": "All LOBs",
        "date": date_obj.isoformat(),
        "current_interval": current_interval or "",
        "current_time": current_time or "",
        "intervals": intervals,
        "current": current,
        "shifts": all_shifts,
        "unassigned": all_unassigned,
        "summary": {
            "total_intervals": len(intervals),
            "understaffed_count": understaffed,
            "overstaffed_count": overstaffed,
            "avg_coverage_pct": round(avg_cov, 1),
            "peak_required": max((iv["required"] for iv in intervals), default=0),
            "peak_gap": round(min((iv["gap"] for iv in intervals), default=0), 1),
            "total_scheduled": len(all_shifts),
            "total_unassigned": len(all_unassigned),
        },
        "alerts": all_alerts,
    }


def _aggregate_adherence(user, date_obj, lob_filter=None):
    """Merge adherence across LOBs. lob_filter: optional list to restrict."""
    lobs = _all_lobs(user)
    if lob_filter:
        lobs = [l for l in lobs if l in lob_filter]
    is_demo = user and user.get("is_demo")
    sheet = None if is_demo else _get_sheet()

    all_adherence = []
    all_unassigned = []
    current_interval = None

    for lob_name in lobs:
        if is_demo:
            from app.demo_data import get_demo_adherence
            result = get_demo_adherence(lob_name, date_obj)
        else:
            from app.realtime.engine import get_adherence_snapshot
            result = get_adherence_snapshot(lob_name, date_obj, sheet)

        current_interval = result.get("current_interval", current_interval)
        for a in result.get("adherence", []):
            a_copy = dict(a)
            a_copy["employee"] = f"{a['employee']} ({lob_name})"
            all_adherence.append(a_copy)
        all_unassigned.extend(result.get("unassigned", []))

    all_adherence.sort(key=lambda a: (0 if a.get("is_on_shift") else 1, a["employee"]))

    return {
        "adherence": all_adherence,
        "unassigned": all_unassigned,
        "current_interval": current_interval or "",
        "on_shift_count": sum(1 for a in all_adherence if a.get("is_on_shift")),
        "total_scheduled": len(all_adherence),
    }


def _aggregate_service_level(user, date_obj):
    """Merge service-level data across all LOBs (weighted average SL)."""
    lobs = _all_lobs(user)
    is_demo = user and user.get("is_demo")
    sheet = None if is_demo else _get_sheet()

    combined = {}  # time -> {sl_weighted_sum, offered_sum, agents, traffic, aht_sum, aht_cnt}

    for lob_name in lobs:
        if is_demo:
            from app.demo_data import get_demo_service_level
            intervals = get_demo_service_level(lob_name, date_obj)
        else:
            from app.realtime.engine import get_service_level_intraday
            intervals = get_service_level_intraday(lob_name, date_obj, sheet)

        for iv in intervals:
            t = iv["time"]
            if t not in combined:
                combined[t] = {"sl_w": 0, "offered": 0, "agents": 0,
                               "traffic": 0, "aht_sum": 0, "aht_cnt": 0}
            c = combined[t]
            offered = iv.get("offered", 0)
            c["sl_w"] += iv.get("estimated_sl", 0) * offered
            c["offered"] += offered
            c["agents"] += iv.get("agents", 0)
            c["traffic"] += iv.get("traffic_intensity", 0)
            if iv.get("aht", 0) > 0:
                c["aht_sum"] += iv["aht"]
                c["aht_cnt"] += 1

    result = []
    for t in sorted(combined.keys()):
        c = combined[t]
        avg_sl = round(c["sl_w"] / c["offered"], 4) if c["offered"] > 0 else 0
        avg_aht = round(c["aht_sum"] / c["aht_cnt"], 1) if c["aht_cnt"] > 0 else 0
        result.append({
            "time": t, "estimated_sl": avg_sl, "agents": c["agents"],
            "traffic_intensity": round(c["traffic"], 2),
            "offered": round(c["offered"], 1), "aht": avg_aht,
        })
    return result


# ── Main view ───────────────────────────────────────────────
@realtime_bp.route("/")
@supervisor_required
def index():
    user = get_current_user()
    lobs = _all_lobs(user)
    # Use the configured timezone (not UTC) so the date picker matches the user's day
    try:
        local_today = datetime.datetime.now(get_app_timezone()).date()
    except Exception:
        local_today = datetime.date.today()
    # Load selections for filter dropdown
    selections = []
    if not (user and user.get("is_demo")):
        try:
            from app.models import Selection, org_scope
            selections = [{"id": s.id, "name": s.name,
                           "member_ids": [m.employee_id for m in s.members]}
                          for s in org_scope(Selection.query, Selection).filter_by(is_active=True).order_by(Selection.name).all()]
        except Exception:
            pass
    archived_lobs = []
    if not (user and user.get("is_demo")):
        try:
            from app.models import PlanningUnit
            archived_lobs = PlanningUnit.get_archived_lob_names()
        except Exception:
            pass
    return render_template("realtime/index.html", user=user, lobs=lobs,
                           archived_lobs=archived_lobs,
                           today=local_today.isoformat(), selections=selections)


# ── Combined bundle (snapshot + adherence + service level in one call) ──
@realtime_bp.route("/api/bundle", methods=["POST"])
@supervisor_required
def api_bundle():
    """Single endpoint returning snapshot, adherence, and service-level data.
    Avoids 3 separate round-trips and triples generate_shifts calls."""
    from app.realtime.engine import (get_intraday_snapshot,
                                      get_adherence_snapshot,
                                      get_service_level_intraday)
    try:
        payload = request.get_json(silent=True) or {}
        lob, lob_filter = _parse_lob_param(payload)
        date_str = payload.get("date", "")
        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())
        user = get_current_user()
        is_demo = user and user.get("is_demo")
        sheet = None if is_demo else _get_sheet()

        # Snapshot
        if lob == LOB_ALL_LABEL:
            snap = _aggregate_snapshots(user, date_obj, lob_filter)
        elif is_demo:
            from app.demo_data import get_demo_realtime_snapshot
            snap = get_demo_realtime_snapshot(lob, date_obj)
        else:
            snap = get_intraday_snapshot(lob, date_obj, sheet)
        snap["success"] = True

        # Adherence (generate_shifts is cached from snapshot call)
        if lob == LOB_ALL_LABEL:
            adh = _aggregate_adherence(user, date_obj, lob_filter)
        elif is_demo:
            from app.demo_data import get_demo_adherence
            adh = get_demo_adherence(lob, date_obj)
        else:
            adh = get_adherence_snapshot(lob, date_obj, sheet)
        if isinstance(adh, dict):
            adh["success"] = True
            adh_result = adh
        else:
            adh_result = {"success": True, "adherence": adh}

        # Service level (reuses snapshot data via cache)
        if is_demo:
            from app.demo_data import get_demo_service_level
            sl_data = get_demo_service_level(lob, date_obj)
        else:
            sl_data = get_service_level_intraday(lob, date_obj, sheet)
        sl_result = {"success": True, "intervals": sl_data}

        return jsonify({
            "success": True,
            "snapshot": snap,
            "adherence": adh_result,
            "service_level": sl_result,
        })
    except Exception as e:
        try:
            from app.models import db
            db.session.rollback()
        except Exception:
            pass
        log.error(f"Bundle API error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Intraday snapshot (API) ────────────────────────────────
@realtime_bp.route("/snapshot", methods=["POST"])
@supervisor_required
def snapshot():
    """
    POST JSON: {lob, date?}
    Returns full intraday snapshot with intervals, alerts, summary.
    """
    from app.realtime.engine import get_intraday_snapshot

    try:
        payload = request.get_json(silent=True) or {}
        lob, lob_filter = _parse_lob_param(payload)
        date_str = payload.get("date", "")

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()

        if lob == LOB_ALL_LABEL:
            result = _aggregate_snapshots(user, date_obj, lob_filter)
        elif user and user.get("is_demo"):
            from app.demo_data import get_demo_realtime_snapshot
            result = get_demo_realtime_snapshot(lob, date_obj)
        else:
            sheet = _get_sheet()
            result = get_intraday_snapshot(lob, date_obj, sheet)
        result["success"] = True
        return jsonify(result)

    except Exception as e:
        log.error(f"Snapshot error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Adherence (API) ────────────────────────────────────────
@realtime_bp.route("/adherence", methods=["POST"])
@supervisor_required
def adherence():
    """
    POST JSON: {lob, date?}
    Returns per-agent adherence data.
    """
    from app.realtime.engine import get_adherence_snapshot

    try:
        payload = request.get_json(silent=True) or {}
        lob, lob_filter = _parse_lob_param(payload)
        date_str = payload.get("date", "")

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()

        if lob == LOB_ALL_LABEL:
            result = _aggregate_adherence(user, date_obj, lob_filter)
        elif user and user.get("is_demo"):
            from app.demo_data import get_demo_adherence
            result = get_demo_adherence(lob, date_obj)
        else:
            sheet = _get_sheet()
            result = get_adherence_snapshot(lob, date_obj, sheet)
        result["success"] = True
        return jsonify(result)

    except Exception as e:
        log.error(f"Adherence error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Adherence Timeline (per-agent drill-down) ─────────────
@realtime_bp.route("/adherence-timeline", methods=["POST"])
@supervisor_required
def adherence_timeline():
    """
    POST JSON: {lob, date?, employee_id}
    Returns per-agent schedule segments + simulated actual status for timeline view.
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip() or LOB_ALL_LABEL
        date_str = payload.get("date", "")
        employee_id = payload.get("employee_id", "").strip()
        employee_name = payload.get("employee", "").strip()

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()
        is_demo = user and user.get("is_demo")

        # Get shifts for this day
        if is_demo:
            from app.demo_data import plan_demo_day
            day_plan, _ = plan_demo_day(date_obj, lob if lob != LOB_ALL_LABEL else None)
            shifts = [s for s in day_plan if s.get("status") == "scheduled"]
        else:
            from app.scheduling.engine import generate_shifts
            sheet = _get_sheet()
            try:
                shifts, _, _ = generate_shifts(
                    lob if lob != LOB_ALL_LABEL else None, date_obj, sheet=sheet
                )
            except Exception:
                log.warning("Failed to generate shifts for adherence", exc_info=True)
                shifts = []

        # Find the matching employee's shift
        target_shift = None
        for s in shifts:
            eid = s.get("employee_id", "")
            ename = s.get("employee", "")
            if employee_id and str(eid) == str(employee_id):
                target_shift = s
                break
            if employee_name and ename == employee_name:
                target_shift = s
                break

        if not target_shift:
            return jsonify({"success": False, "error": "Employee shift not found"})

        # Build scheduled segments (the "expected" timeline)
        segments = target_shift.get("segments", [])
        shift_start = target_shift["start"]
        shift_end = target_shift["end"]

        scheduled = []
        for seg in segments:
            scheduled.append({
                "type": seg.get("type", "on-call"),
                "start": seg.get("start", shift_start),
                "end": seg.get("end", shift_end),
            })
        if not scheduled:
            scheduled.append({
                "type": "on-call",
                "start": shift_start,
                "end": shift_end,
            })

        # Build actual status events
        actual = []
        if is_demo:
            actual = _build_demo_actuals(
                scheduled, shift_start, shift_end, date_obj,
                employee_name or target_shift.get("employee", "")
            )
        else:
            actual = _build_db_actuals(
                employee_id or target_shift.get("employee_id"),
                date_obj, shift_start, shift_end
            )

        # Compute adherence percentage
        adh_pct = _calc_adherence_pct(scheduled, actual, shift_start, shift_end)

        return jsonify({
            "success": True,
            "employee": target_shift.get("employee", ""),
            "employee_id": target_shift.get("employee_id", ""),
            "shift_start": shift_start,
            "shift_end": shift_end,
            "scheduled": scheduled,
            "actual": actual,
            "adherence_pct": round(adh_pct, 1),
        })

    except Exception as e:
        log.error(f"Adherence timeline error: {e}")
        return jsonify({"success": False, "error": str(e)})


def _time_to_mins(t):
    h, m = map(int, t.split(":"))
    return h * 60 + m


def _mins_to_time(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def _build_demo_actuals(scheduled, shift_start, shift_end, date_obj, emp_name):
    """Generate simulated actual status events with small deviations from schedule."""
    import random
    rng = random.Random(hash(emp_name) + date_obj.toordinal())
    now = datetime.datetime.now()
    cur_mins = now.hour * 60 + now.minute
    s_mins = _time_to_mins(shift_start)
    e_mins = _time_to_mins(shift_end)

    # Only show actuals up to current time
    actual_end = min(cur_mins, e_mins)
    if cur_mins < s_mins:
        return []  # shift hasn't started

    actual = []
    for seg in scheduled:
        seg_start = _time_to_mins(seg["start"])
        seg_end = _time_to_mins(seg["end"])

        if seg_start >= actual_end:
            break

        clipped_end = min(seg_end, actual_end)

        # Add small time deviations for realism
        if seg["type"] in ("break", "lunch"):
            # Breaks sometimes start a bit late (0-5 min) and run over (0-3 min)
            late = rng.randint(0, 5)
            over = rng.randint(0, 3)
            act_start = min(seg_start + late, clipped_end)
            act_end = min(clipped_end + over, actual_end)
            # On-call before break deviation
            if actual and actual[-1]["end"] != _mins_to_time(act_start):
                actual[-1]["end"] = _mins_to_time(act_start)
            actual.append({
                "type": seg["type"],
                "start": _mins_to_time(act_start),
                "end": _mins_to_time(act_end),
            })
        else:
            # On-call: mostly adherent, occasionally a short aux/wrap
            actual.append({
                "type": "on-call",
                "start": _mins_to_time(seg_start),
                "end": _mins_to_time(clipped_end),
            })

    # Fix gaps and add a random short non-adherent period
    if len(actual) > 2 and rng.random() < 0.4:
        # Insert a short "aux" period somewhere in the on-call time
        idx = rng.randint(0, len(actual) - 1)
        if actual[idx]["type"] == "on-call":
            a_start = _time_to_mins(actual[idx]["start"])
            a_end = _time_to_mins(actual[idx]["end"])
            if a_end - a_start > 20:
                aux_start = a_start + rng.randint(10, max(11, a_end - a_start - 10))
                aux_dur = rng.randint(3, 8)
                aux_end = min(aux_start + aux_dur, a_end)
                # Split the on-call around the aux period
                new_events = []
                for i, ev in enumerate(actual):
                    if i == idx:
                        if aux_start > a_start:
                            new_events.append({"type": "on-call", "start": _mins_to_time(a_start), "end": _mins_to_time(aux_start)})
                        new_events.append({"type": "aux", "start": _mins_to_time(aux_start), "end": _mins_to_time(aux_end)})
                        if aux_end < a_end:
                            new_events.append({"type": "on-call", "start": _mins_to_time(aux_end), "end": _mins_to_time(a_end)})
                    else:
                        new_events.append(ev)
                actual = new_events

    return actual


def _status_to_type(status):
    """Map an ACD/CP status string to a timeline segment type.
    Uses the client's SegmentCode activity_type from the DB."""
    s = (status or "").strip().lower()
    if not s:
        return "aux"
    try:
        from app.models import SegmentCode, db
        # Try to find this status as a label in the DB
        sc = SegmentCode.query.filter(
            db.func.lower(SegmentCode.label) == s
        ).first()
        if sc:
            at = (sc.activity_type or "presence").lower()
            if at == "break":
                return "break"
            if at == "meeting":
                return "meeting"
            if at in ("absence", "vacation"):
                return "aux"
            if sc.is_productive:
                return "on-call"
            return "aux"
    except Exception:
        pass
    # Fallback: use the DB-driven status sets
    from app.realtime.actuals import _get_status_sets
    productive, logged_in, offline = _get_status_sets()
    if s in productive:
        return "on-call"
    if s in logged_in:
        return "aux"
    return "aux"


def _build_db_actuals(employee_id, date_obj, shift_start, shift_end):
    """Load actual status events for an employee on a date.

    Tries the AgentStatusEvent DB table first, then falls back to the
    live Google Sheet data (the same source the Agent Status tab uses).

    employee_id: the alphanumeric Employee.employee_id string from
    Schedule.to_dict (e.g. "EMP001").
    """
    if not employee_id:
        return []

    # ── Try DB first ──
    try:
        from app.models import db, AgentStatusEvent, Employee, org_scope_emp

        # Resolve alphanumeric employee_id to integer DB id
        emp = org_scope_emp().filter_by(employee_id=str(employee_id)).first()
        db_emp_id = emp.id if emp else None

        if db_emp_id:
            start_dt = datetime.datetime.combine(date_obj, datetime.time(
                *map(int, shift_start.split(":"))))
            end_dt = datetime.datetime.combine(date_obj, datetime.time(
                *map(int, shift_end.split(":"))))
            events = (AgentStatusEvent.query
                      .filter_by(employee_id=db_emp_id)
                      .filter(AgentStatusEvent.start_ts >= start_dt,
                              AgentStatusEvent.start_ts < end_dt)
                      .order_by(AgentStatusEvent.start_ts)
                      .all())
            if events:
                result = []
                for ev in events:
                    s = to_local(ev.start_ts).strftime("%H:%M")
                    e = to_local(ev.end_ts).strftime("%H:%M") if ev.end_ts else to_local(datetime.datetime.now(datetime.timezone.utc)).strftime("%H:%M")
                    result.append({"type": _status_to_type(ev.status), "start": s, "end": e})
                return result
    except Exception:
        log.debug("DB actuals lookup failed, trying sheet", exc_info=True)

    # ── Fall back to Google Sheet agent status data ──
    try:
        from app.models import Employee, org_scope_emp as _osc
        emp = _osc().filter_by(employee_id=str(employee_id)).first() if not locals().get("emp") else emp
        if not emp:
            return []

        # Build set of IDs this employee might appear as in the sheet
        lookup_ids = set()
        if emp.external_id_1:
            lookup_ids.add(emp.external_id_1.strip())
        if getattr(emp, "external_id_2", None):
            lookup_ids.add(emp.external_id_2.strip())
        if emp.employee_id:
            lookup_ids.add(str(emp.employee_id).strip())
        if not lookup_ids:
            return []

        rows = _read_agent_status_sheet()
        if not rows:
            return []

        tz = get_app_timezone()
        now_local = datetime.datetime.now(tz).replace(tzinfo=None)
        today_str = date_obj.strftime("%Y-%m-%d")

        # Collect this employee's events for today
        events = []
        for r in rows:
            uid = str(r.get("user_id", "") or "").strip()
            if uid not in lookup_ids:
                continue
            st = str(r.get("start_time", "") or "").strip()
            dt = _parse_datetime_str(st)
            if not dt:
                continue
            dt_local = dt + datetime.timedelta(hours=_cp_tz_offset_hours())
            if dt_local.strftime("%Y-%m-%d") != today_str:
                continue
            sid = str(r.get("c_activity_sid", "") or "").strip()
            status = _get_status_map().get(sid, "Unknown")
            events.append({"dt": dt_local, "status": status})

        if not events:
            return []

        events.sort(key=lambda x: x["dt"])

        # Convert to timeline segments with start/end
        result = []
        for i, ev in enumerate(events):
            s = ev["dt"].strftime("%H:%M")
            if i + 1 < len(events):
                e = events[i + 1]["dt"].strftime("%H:%M")
            else:
                e = now_local.strftime("%H:%M")
            result.append({"type": _status_to_type(ev["status"]), "start": s, "end": e})
        return result
    except Exception:
        log.warning("Failed to build actuals from sheet", exc_info=True)
        return []


def _calc_adherence_pct(scheduled, actual, shift_start, shift_end):
    """Calculate adherence % = minutes in-adherence / total scheduled minutes (up to now).

    Adherence rules:
    - Scheduled on-call: adherent if actual is on-call OR aux (productive work
      like ACW/wrap-up counts as on-call adherence)
    - Scheduled break/lunch: adherent if actual is break or lunch
    - Unknown (no status data): adherent if agent has any events today
      (gap before first event is not penalised — the ACD may not emit
      a status until the first call)
    """
    now = datetime.datetime.now()
    cur_mins = now.hour * 60 + now.minute
    s_mins = _time_to_mins(shift_start)
    e_mins = _time_to_mins(shift_end)

    check_end = min(cur_mins, e_mins)
    if check_end <= s_mins:
        return 100.0

    total_mins = check_end - s_mins
    if total_mins <= 0:
        return 100.0

    # Build minute-by-minute scheduled state
    sched_state = ["on-call"] * total_mins
    for seg in scheduled:
        seg_s = max(_time_to_mins(seg["start"]) - s_mins, 0)
        seg_e = min(_time_to_mins(seg["end"]) - s_mins, total_mins)
        for m in range(seg_s, seg_e):
            sched_state[m] = seg["type"]

    # Build minute-by-minute actual state
    # Default to "no-data" (not penalised) rather than "unknown" (penalised)
    has_any_events = bool(actual)
    actual_state = ["no-data"] * total_mins
    for ev in actual:
        ev_s = max(_time_to_mins(ev["start"]) - s_mins, 0)
        ev_e = min(_time_to_mins(ev["end"]) - s_mins, total_mins)
        for m in range(ev_s, ev_e):
            actual_state[m] = ev["type"]

    # Compare with flexible matching
    in_adherence = 0
    for m in range(total_mins):
        sched = sched_state[m]
        act = actual_state[m]

        if act == "no-data":
            # No status data for this minute — count as adherent if agent
            # has any events today (they were working, just a gap in data)
            if has_any_events:
                in_adherence += 1
            continue

        if sched == act:
            # Exact match
            in_adherence += 1
        elif sched == "on-call" and act in ("on-call", "aux"):
            # Productive work (ACW, wrap-up, not-ready) during on-call
            # time counts as adherent — agent is handling calls
            in_adherence += 1
        elif sched in ("break", "lunch", "meeting") and act in ("break", "lunch", "meeting", "aux"):
            # Non-productive scheduled time: any non-productive actual counts as adherent
            in_adherence += 1

    return (in_adherence / total_mins) * 100


# ── Leaderboard / Gamification (API) ──────────────────────
@realtime_bp.route("/leaderboard", methods=["POST"])
@supervisor_required
def leaderboard():
    """
    POST JSON: {lob, date?}
    Returns adherence leaderboard with points and badges.
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip() or LOB_ALL_LABEL
        date_str = payload.get("date", "")

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()
        is_demo = user and user.get("is_demo")

        # DEBUG — temporary, remove after diagnosis
        _debug = {"lob": lob, "date": str(date_obj), "is_demo": is_demo}

        # Get shifts from saved schedules in DB (not the live scheduling engine,
        # which is too expensive for a report and returns nothing for "All LOBs").
        if is_demo:
            from app.demo_data import plan_demo_day
            day_plan, _ = plan_demo_day(date_obj, lob if lob != LOB_ALL_LABEL else None)
            shifts = [s for s in day_plan if s.get("status") == "scheduled"]
        else:
            shifts = []
            try:
                from app.models import db, Schedule, PlanningUnit, org_scope_pu
                from app.models import Employee, org_scope_emp
                if lob == LOB_ALL_LABEL:
                    # All LOBs: load all saved schedules for the date
                    # Include schedules with explicit PU AND those with null PU
                    # where the employee belongs to an org-scoped PU
                    pu_ids = [pu.id for pu in org_scope_pu().all()]
                    emp_ids = [e.id for e in org_scope_emp().filter(
                        Employee.status == "Active"
                    ).all()]
                    rows = Schedule.query.filter(
                        Schedule.schedule_date == date_obj,
                        Schedule.status == "scheduled",
                        db.or_(
                            Schedule.planning_unit_id.in_(pu_ids) if pu_ids else db.false(),
                            db.and_(
                                Schedule.planning_unit_id.is_(None),
                                Schedule.employee_id.in_(emp_ids) if emp_ids else db.false(),
                            ),
                        ),
                    ).all()
                    _debug["raw_rows_allLob"] = len(rows)
                    _debug["rows_w_shift_start"] = sum(1 for r in rows if r.shift_start)
                    if rows:
                        _debug["sample_row"] = {"pu_id": rows[0].planning_unit_id, "emp_id": rows[0].employee_id, "start": str(rows[0].shift_start), "status": rows[0].status}
                    for r in rows:
                        if not r.shift_start:
                            continue
                        try:
                            shifts.append(r.to_dict())
                        except Exception as td_err:
                            # Don't lose all shifts because one to_dict() fails
                            _debug.setdefault("to_dict_errors", [])
                            _debug["to_dict_errors"].append(str(td_err)[:100])
                            emp = r.employee
                            shifts.append({
                                "employee": emp.full_name if emp else "",
                                "employee_id": emp.employee_id if emp else "",
                                "start": r.shift_start.strftime("%H:%M"),
                                "end": r.shift_end.strftime("%H:%M") if r.shift_end else "",
                                "type": r.shift_type or "full",
                                "hours": r.hours or 0,
                                "status": r.status or "scheduled",
                                "segments": [],
                            })
                else:
                    pu = org_scope_pu().filter(db.func.lower(PlanningUnit.name) == lob.lower()).first()
                    if pu:
                        # Get employees in this PU
                        pu_emp_ids = [e.id for e in org_scope_emp().filter(
                            Employee.planning_unit_id == pu.id, Employee.status == "Active"
                        ).all()]
                        rows = Schedule.query.filter(
                            Schedule.schedule_date == date_obj,
                            Schedule.status == "scheduled",
                            db.or_(
                                Schedule.planning_unit_id == pu.id,
                                db.and_(
                                    Schedule.planning_unit_id.is_(None),
                                    Schedule.employee_id.in_(pu_emp_ids) if pu_emp_ids else db.false(),
                                ),
                            ),
                        ).all()
                        for r in rows:
                            if not r.shift_start:
                                continue
                            try:
                                shifts.append(r.to_dict())
                            except Exception:
                                emp = r.employee
                                shifts.append({
                                    "employee": emp.full_name if emp else "",
                                    "employee_id": emp.employee_id if emp else "",
                                    "start": r.shift_start.strftime("%H:%M"),
                                    "end": r.shift_end.strftime("%H:%M") if r.shift_end else "",
                                    "type": r.shift_type or "full",
                                    "hours": r.hours or 0,
                                    "status": r.status or "scheduled",
                                    "segments": [],
                                })
            except Exception as exc:
                _debug["exception"] = str(exc)
                log.warning("Failed to load schedules for leaderboard: %s", exc, exc_info=True)

        _debug["shift_count"] = len(shifts)
        try:
            from app.models import db, Schedule, PlanningUnit, org_scope_pu, Employee, org_scope_emp
            _pu_ids = [p.id for p in org_scope_pu().all()]
            _emp_ids_q = org_scope_emp().filter(Employee.status == "Active")
            _emp_count = _emp_ids_q.count()
            _all_scheds = Schedule.query.filter(Schedule.schedule_date == date_obj).count()
            _sched_status = Schedule.query.filter(Schedule.schedule_date == date_obj, Schedule.status == "scheduled").count()
            _sched_w_pu = Schedule.query.filter(Schedule.schedule_date == date_obj, Schedule.planning_unit_id.isnot(None)).count()
            _sched_null_pu = Schedule.query.filter(Schedule.schedule_date == date_obj, Schedule.planning_unit_id.is_(None)).count()
            _distinct_statuses = db.session.query(Schedule.status).filter(Schedule.schedule_date == date_obj).distinct().all()
            _sched_pu_ids = [r[0] for r in db.session.query(Schedule.planning_unit_id).filter(
                Schedule.schedule_date == date_obj, Schedule.planning_unit_id.isnot(None)
            ).distinct().all()]
            _overlap = set(_sched_pu_ids) & set(_pu_ids)
            _debug.update({
                "pu_ids_sample": _pu_ids[:10], "pu_count": len(_pu_ids),
                "emp_count": _emp_count,
                "all_schedules_today": _all_scheds,
                "scheduled_status": _sched_status,
                "with_pu": _sched_w_pu,
                "null_pu": _sched_null_pu,
                "distinct_statuses": [s[0] for s in _distinct_statuses],
                "sched_pu_ids": _sched_pu_ids[:10],
                "overlap": list(_overlap)[:10],
            })
        except Exception as de:
            _debug["debug_error"] = str(de)

        import random
        rng = random.Random(date_obj.toordinal() + hash(lob))
        now = datetime.datetime.now()
        cur_mins = now.hour * 60 + now.minute

        entries = []
        for s in shifts:
            emp = s.get("employee", "")
            emp_id = s.get("employee_id", "")
            s_mins = _time_to_mins(s["start"])
            e_mins = _time_to_mins(s["end"])

            if cur_mins < s_mins:
                continue  # shift hasn't started

            # Compute adherence from segments
            segments = s.get("segments", [])
            if not segments:
                segments = [{"type": "on-call", "start": s["start"], "end": s["end"]}]

            if is_demo:
                # Simulate adherence with some variance
                base_adh = rng.uniform(78, 100)
                adh_pct = round(min(100, base_adh), 1)
                ooa_count = 0 if adh_pct >= 98 else rng.randint(1, 3)
                logged_early = rng.random() < 0.3
            else:
                # Real: compute from DB actuals
                actual = _build_db_actuals(emp_id, date_obj, s["start"], s["end"])
                adh_pct = round(_calc_adherence_pct(segments, actual, s["start"], s["end"]), 1)
                ooa_count = len([1 for seg in actual if seg["type"] == "aux"])
                logged_early = False

            # Points: base 100, +/- based on adherence
            points = int(adh_pct)
            if adh_pct >= 100:
                points += 20
            elif adh_pct >= 95:
                points += 10
            if ooa_count == 0:
                points += 5
            if logged_early:
                points += 5

            # Badges
            badges = []
            if adh_pct >= 100:
                badges.append("🏆")
            elif adh_pct >= 95:
                badges.append("⭐")
            elif adh_pct >= 90:
                badges.append("🎯")
            if ooa_count == 0 and adh_pct >= 85:
                badges.append("🛡️")
            if logged_early:
                badges.append("⏰")
            # Streak badge (simulated for demo)
            if is_demo and rng.random() < 0.25 and adh_pct >= 95:
                badges.append("🔥")

            entries.append({
                "employee": emp,
                "employee_id": emp_id,
                "lob": s.get("lob", ""),
                "adherence_pct": adh_pct,
                "points": points,
                "badges": badges,
                "ooa_count": ooa_count,
            })

        # Sort by points descending
        entries.sort(key=lambda e: (-e["points"], -e["adherence_pct"]))

        # Stats
        avg_adh = round(sum(e["adherence_pct"] for e in entries) / max(1, len(entries)), 1)
        perfect = sum(1 for e in entries if e["adherence_pct"] >= 100)
        above_90 = sum(1 for e in entries if e["adherence_pct"] >= 90)

        return jsonify({
            "success": True,
            "entries": entries,
            "stats": {
                "avg_adherence": avg_adh,
                "perfect_count": perfect,
                "above_90_count": above_90,
                "total_agents": len(entries),
            },
            "_debug": _debug,
        })

    except Exception as e:
        log.error(f"Leaderboard error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Net Staffing (API) ─────────────────────────────────────
@realtime_bp.route("/net-staffing", methods=["POST"])
@supervisor_required
def net_staffing():
    """
    POST JSON: {lob, date?}
    Returns per-interval net staffing with projected SL impact.
    If lob=="All", returns per-LOB breakdowns.
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip() or LOB_ALL_LABEL
        date_str = payload.get("date", "")

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()

        if lob == LOB_ALL_LABEL:
            lobs = _all_lobs(user)
        else:
            lobs = [lob]

        from app.realtime.engine import get_intraday_snapshot, _get_actual_statuses
        from app.forecasting.engine import _service_level, _erlang_c

        # Get actual productive agent count for today
        actual_statuses = _get_actual_statuses(date_obj)
        actual_productive = sum(1 for v in actual_statuses.values() if v["is_productive"])

        results = []
        for l in lobs:
            if user and user.get("is_demo"):
                from app.demo_data import get_demo_realtime_snapshot
                snap = get_demo_realtime_snapshot(l, date_obj)
            else:
                sheet = _get_sheet()
                try:
                    snap = get_intraday_snapshot(l, date_obj, sheet)
                except Exception:
                    snap = {"intervals": []}

            intervals = snap.get("intervals", [])
            enriched = []
            for iv in intervals:
                offered = iv.get("forecast_offered", 0)
                aht = iv.get("forecast_aht", 0)
                sched = iv.get("scheduled", 0)
                req = iv.get("required", 0)

                # Compute projected SL with current staffing
                est_sl = None
                if offered > 0 and aht > 0 and sched > 0:
                    traffic = (offered * aht) / 1800  # 30-min interval
                    est_sl = round(_service_level(sched, traffic, 30, aht) * 100, 1)

                enriched.append({
                    "time": iv["time"],
                    "required": iv["required"],
                    "scheduled": iv["scheduled"],
                    "actual": actual_productive,
                    "net": round(iv["gap"], 1),
                    "actual_net": actual_productive - req if req else 0,
                    "coverage_pct": iv["coverage_pct"],
                    "est_sl": est_sl,
                    "forecast_offered": offered,
                    "status": iv["status"],
                    "actual_offered": iv.get("actual_offered"),
                    "actual_answered": iv.get("actual_answered"),
                    "actual_aht": iv.get("actual_aht"),
                    "actual_sl": iv.get("actual_sl"),
                })

            results.append({
                "lob": l,
                "intervals": enriched,
                "summary": snap.get("summary", {}),
            })

        return jsonify({
            "success": True,
            "lobs": results,
            "current_interval": snap.get("current_interval", ""),
        })

    except Exception as e:
        log.error(f"Net staffing error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Service level tracker (API) ────────────────────────────
@realtime_bp.route("/service-level", methods=["POST"])
@supervisor_required
def service_level():
    """
    POST JSON: {lob, date?}
    Returns estimated SL per interval.
    """
    from app.realtime.engine import get_service_level_intraday

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip() or LOB_ALL_LABEL
        date_str = payload.get("date", "")

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()

        if lob == LOB_ALL_LABEL:
            result = _aggregate_service_level(user, date_obj)
        elif user and user.get("is_demo"):
            from app.demo_data import get_demo_service_level
            result = get_demo_service_level(lob, date_obj)
        else:
            sheet = _get_sheet()
            result = get_service_level_intraday(lob, date_obj, sheet)
        return jsonify({"success": True, "intervals": result})

    except Exception as e:
        log.error(f"SL tracker error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ═════════════════════════════════════════════════════════════
# INTRADAY OPTIMIZATION ENGINE
# ═════════════════════════════════════════════════════════════

import random as _random

@realtime_bp.route("/optimize", methods=["POST"])
@supervisor_required
def optimize():
    """
    POST JSON: {lob, date?}
    Analyzes intraday staffing gaps and generates optimization
    recommendations: break moves, VTO offers, skill reassignments.
    """
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip() or LOB_ALL_LABEL
        date_str = payload.get("date", "")

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()

        # Get snapshot data (reuse existing infrastructure)
        if lob == LOB_ALL_LABEL:
            snap = _aggregate_snapshots(user, date_obj)
        elif user and user.get("is_demo"):
            from app.demo_data import get_demo_realtime_snapshot
            snap = get_demo_realtime_snapshot(lob, date_obj)
        else:
            from app.realtime.engine import get_intraday_snapshot
            sheet = _get_sheet()
            snap = get_intraday_snapshot(lob, date_obj, sheet)

        intervals = snap.get("intervals", [])
        shifts = snap.get("shifts", [])
        current_iv = snap.get("current_interval", "")

        recommendations = _generate_optimization_recs(
            intervals, shifts, current_iv, lob, user
        )

        # Compute savings summary
        total_savings_fte = sum(r.get("fte_impact", 0) for r in recommendations)
        total_sl_lift = sum(r.get("sl_impact", 0) for r in recommendations
                           if r.get("sl_impact", 0) > 0)

        return jsonify({
            "success": True,
            "recommendations": recommendations,
            "summary": {
                "total_recs": len(recommendations),
                "break_moves": sum(1 for r in recommendations if r["type"] == "break_move"),
                "vto_offers": sum(1 for r in recommendations if r["type"] == "vto"),
                "skill_reassign": sum(1 for r in recommendations if r["type"] == "skill_reassign"),
                "est_fte_savings": round(total_savings_fte, 1),
                "est_sl_lift": round(total_sl_lift, 1),
            },
            "current_interval": current_iv,
        })

    except Exception as e:
        log.error(f"Optimize error: {e}")
        return jsonify({"success": False, "error": str(e)})


def _generate_optimization_recs(intervals, shifts, current_iv, lob, user):
    """
    Analyze intervals for staffing gaps and generate actionable
    recommendations: break shifts, VTO for overstaffed periods,
    skill reassignment for understaffed ones.
    """
    from app.forecasting.engine import _service_level

    recs = []
    rec_id = 0

    # Classify intervals
    understaffed = []
    overstaffed = []
    for iv in intervals:
        if iv["time"] < current_iv:
            continue  # Only future/current intervals
        req = iv.get("required", 0)
        sched = iv.get("scheduled", 0)
        gap = iv.get("gap", 0)
        if req <= 0:
            continue
        if gap < -1:  # understaffed by more than 1
            understaffed.append(iv)
        elif gap > 2:  # overstaffed by more than 2
            overstaffed.append(iv)

    # ── 1. Break moves: shift breaks FROM understaffed TO overstaffed periods ──
    # Find pairs where moving a break improves both intervals
    for u_iv in understaffed[:8]:
        for o_iv in overstaffed[:8]:
            if abs(intervals.index(u_iv) - intervals.index(o_iv)) > 6:
                continue  # Too far apart for a break move
            deficit = abs(u_iv["gap"])
            surplus = o_iv["gap"]
            agents_to_move = min(int(min(deficit, surplus)), 3)
            if agents_to_move < 1:
                continue

            # Estimate SL improvement
            sl_lift = 0
            offered = u_iv.get("forecast_offered", 0)
            aht = u_iv.get("forecast_aht", 0)
            sched = u_iv.get("scheduled", 0)
            if offered > 0 and aht > 0 and sched > 0:
                traffic = (offered * aht) / 1800
                sl_before = _service_level(sched, traffic, 30, aht) * 100
                sl_after = _service_level(sched + agents_to_move, traffic, 30, aht) * 100
                sl_lift = round(sl_after - sl_before, 1)

            rec_id += 1
            recs.append({
                "id": rec_id,
                "type": "break_move",
                "priority": "high" if deficit >= 3 else "medium",
                "title": f"Move {agents_to_move} break(s) from {u_iv['time']} → {o_iv['time']}",
                "description": (
                    f"{u_iv['time']} is short {abs(u_iv['gap']):.0f} agents while "
                    f"{o_iv['time']} has {o_iv['gap']:.0f} surplus. "
                    f"Shifting {agents_to_move} break(s) adds coverage where needed."
                ),
                "from_interval": u_iv["time"],
                "to_interval": o_iv["time"],
                "agents": agents_to_move,
                "fte_impact": round(agents_to_move * 0.5, 1),
                "sl_impact": sl_lift,
            })
            break  # One rec per understaffed interval

    # ── 2. VTO offers for sustained overstaffing ──
    consecutive_over = []
    run = []
    for iv in intervals:
        if iv["time"] < current_iv:
            continue
        if iv.get("gap", 0) > 2 and iv.get("required", 0) > 0:
            run.append(iv)
        else:
            if len(run) >= 2:
                consecutive_over.append(run)
            run = []
    if len(run) >= 2:
        consecutive_over.append(run)

    for block in consecutive_over[:4]:
        surplus = min(iv["gap"] for iv in block)
        vto_agents = min(int(surplus), 4)
        if vto_agents < 1:
            continue
        start_t = block[0]["time"]
        end_t = block[-1]["time"]
        hours = len(block) * 0.5  # 30-min intervals

        rec_id += 1
        recs.append({
            "id": rec_id,
            "type": "vto",
            "priority": "medium" if vto_agents <= 2 else "low",
            "title": f"Offer VTO to {vto_agents} agent(s) for {start_t}–{end_t}",
            "description": (
                f"Overstaffed by {surplus:.0f}+ for {len(block)} intervals "
                f"({hours:.1f} hrs). VTO saves ~${vto_agents * hours * 18:.0f} "
                f"without impacting service level."
            ),
            "from_interval": start_t,
            "to_interval": end_t,
            "agents": vto_agents,
            "fte_impact": round(vto_agents * hours / 8, 1),
            "sl_impact": 0,
            "est_savings_usd": round(vto_agents * hours * 18, 0),
        })

    # ── 3. Skill reassignment for critical understaffing ──
    # Suggest pulling cross-trained agents from overstaffed LOBs
    is_demo = user and user.get("is_demo")
    if lob != LOB_ALL_LABEL and is_demo:
        # In demo mode, simulate cross-skill agents
        from app.demo_data import DEMO_LOBS
        other_lobs = [l for l in DEMO_LOBS if l != lob]
        for u_iv in understaffed[:4]:
            if u_iv.get("gap", 0) >= -1:
                continue
            deficit = abs(u_iv["gap"])
            reassign = min(int(deficit * 0.5), 2)
            if reassign < 1:
                reassign = 1
            source_lob = other_lobs[rec_id % len(other_lobs)] if other_lobs else "Other"

            # Estimate SL improvement
            sl_lift = 0
            offered = u_iv.get("forecast_offered", 0)
            aht = u_iv.get("forecast_aht", 0)
            sched = u_iv.get("scheduled", 0)
            if offered > 0 and aht > 0 and sched > 0:
                traffic = (offered * aht) / 1800
                sl_before = _service_level(sched, traffic, 30, aht) * 100
                sl_after = _service_level(sched + reassign, traffic, 30, aht) * 100
                sl_lift = round(sl_after - sl_before, 1)

            rec_id += 1
            recs.append({
                "id": rec_id,
                "type": "skill_reassign",
                "priority": "high" if deficit >= 4 else "medium",
                "title": f"Reassign {reassign} agent(s) from {source_lob} at {u_iv['time']}",
                "description": (
                    f"{lob} is short {deficit:.0f} agents at {u_iv['time']}. "
                    f"Pull {reassign} cross-trained agent(s) from {source_lob} "
                    f"to cover the gap (est. +{sl_lift:.1f}% SL)."
                ),
                "from_interval": u_iv["time"],
                "to_interval": u_iv["time"],
                "agents": reassign,
                "source_lob": source_lob,
                "target_lob": lob,
                "fte_impact": round(reassign * 0.5, 1),
                "sl_impact": sl_lift,
            })

    # Sort by priority then SL impact
    prio_order = {"high": 0, "medium": 1, "low": 2}
    recs.sort(key=lambda r: (prio_order.get(r["priority"], 9), -(r.get("sl_impact", 0))))

    return recs


# ═════════════════════════════════════════════════════════════
# NUMERIC RTM REPORTS (Forecast/OTF, Interval, SVL, Absenteeism,
# Agent Status, Efficiency, Combined Dashboard)
# ═════════════════════════════════════════════════════════════

@realtime_bp.route("/reports")
@supervisor_required
def reports():
    from flask import redirect, url_for
    return redirect(url_for("realtime.index"))


def _report_args():
    """Parse {lob | lobs, date} from JSON body. lob='All' → every LOB."""
    payload = request.get_json(silent=True) or {}
    user = get_current_user()
    all_lobs = _all_lobs(user)
    sel = payload.get("lobs") or payload.get("lob") or LOB_ALL_LABEL
    if isinstance(sel, str):
        sel = [sel]
    sel = [s.strip() for s in sel if s and s.strip()]
    if not sel or LOB_ALL_LABEL in sel:
        lobs = all_lobs
    else:
        lobs = [l for l in all_lobs if l in sel] or sel
    date_str = payload.get("date", "")
    date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                if date_str else datetime.date.today())
    return user, lobs, date_obj


def _run_report(fn):
    try:
        user, lobs, date_obj = _report_args()
        sheet = None if (user and user.get("is_demo")) else _get_sheet()
        result = fn(lobs, date_obj, user, sheet)
        result["success"] = True
        return jsonify(result)
    except Exception as e:
        try:
            from app.models import db
            db.session.rollback()
        except Exception:
            pass
        log.exception("RTM report error")
        return jsonify({"success": False, "error": str(e)})


@realtime_bp.route("/reports/forecast", methods=["POST"])
@supervisor_required
def report_forecast():
    from app.realtime.reports import forecast_otf_report
    return _run_report(forecast_otf_report)


@realtime_bp.route("/reports/interval", methods=["POST"])
@supervisor_required
def report_interval():
    from app.realtime.reports import interval_report
    return _run_report(interval_report)


@realtime_bp.route("/reports/svl", methods=["POST"])
@supervisor_required
def report_svl():
    from app.realtime.reports import service_level_report
    return _run_report(service_level_report)


@realtime_bp.route("/reports/absenteeism", methods=["POST"])
@supervisor_required
def report_absenteeism():
    from app.realtime.reports import absenteeism_report
    return _run_report(absenteeism_report)


@realtime_bp.route("/reports/agent-status", methods=["POST"])
@supervisor_required
def report_agent_status():
    from app.realtime.reports import agent_status_report
    return _run_report(agent_status_report)


@realtime_bp.route("/reports/efficiency", methods=["POST"])
@supervisor_required
def report_efficiency():
    from app.realtime.reports import efficiency_report
    return _run_report(efficiency_report)


@realtime_bp.route("/reports/dashboard", methods=["POST"])
@supervisor_required
def report_dashboard():
    from app.realtime.reports import combined_dashboard
    return _run_report(combined_dashboard)


# ═══════════════════════════════════════════════════════════════
# DIAGNOSTICS
# ═══════════════════════════════════════════════════════════════

@realtime_bp.route("/diagnostics/unmapped-queues", methods=["GET", "POST"])
@supervisor_required
def unmapped_queues():
    """Show queue IDs from recent actuals that have no CallRoute mapping."""
    from app.models import db, IntervalActual, CallRoute, PlanningUnit, org_scope_pu
    from datetime import date, datetime, timedelta
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(error="Forbidden"), 403

    payload = request.get_json(silent=True) or {}
    days_back = int(payload.get("days", 7))
    cutoff = datetime.combine(date.today() - timedelta(days=days_back), datetime.min.time())

    # Get all distinct route_ids from recent actuals
    actual_routes = db.session.query(
        IntervalActual.route_id
    ).filter(
        IntervalActual.timestamp >= cutoff,
        IntervalActual.route_id.isnot(None),
        IntervalActual.route_id != "",
    ).distinct().all()
    actual_route_ids = {r[0] for r in actual_routes}

    # Get all mapped route_ids
    mapped = db.session.query(CallRoute.route_id).filter(
        CallRoute.is_active == True
    ).distinct().all()
    mapped_ids = {r[0] for r in mapped}

    # Find unmapped
    unmapped = sorted(actual_route_ids - mapped_ids)

    # Also get the full mapping for reference
    mappings = []
    from app.models import org_scope as _os
    for cr in _os(CallRoute.query, CallRoute).filter(CallRoute.is_active == True).order_by(CallRoute.route_id).all():
        pu = cr.planning_unit
        mappings.append({
            "route_id": cr.route_id,
            "route_name": cr.name,
            "planning_unit": pu.name if pu else "NONE",
        })

    # Count calls per unmapped route
    unmapped_detail = []
    for rid in unmapped:
        from app.models import org_scope_by_pu as _osp
        count = _osp(IntervalActual.query, IntervalActual).filter(
            IntervalActual.route_id == rid,
            IntervalActual.timestamp >= cutoff,
        ).count()
        unmapped_detail.append({"route_id": rid, "recent_records": count})

    return jsonify(success=True,
                   unmapped=unmapped_detail,
                   mapped=mappings,
                   total_route_ids_in_data=len(actual_route_ids),
                   total_mapped=len(mapped_ids),
                   total_unmapped=len(unmapped))


# ═══════════════════════════════════════════════════════════════
# VTO / OT MANAGEMENT (supervisors & admins)
# ═══════════════════════════════════════════════════════════════

@realtime_bp.route("/vto-ot")
@supervisor_required
def vto_ot_page():
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(error="Forbidden"), 403
    from app.models import PlanningUnit, org_scope_pu
    lobs = [pu.name for pu in PlanningUnit.get_all_active()]
    return render_template("realtime/vto_ot.html", user=user, lobs=lobs)


@realtime_bp.route("/vto-ot/list", methods=["POST"])
@supervisor_required
def vto_ot_list():
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(error="Forbidden"), 403
    from app.models import VTOOTPost, VTOOTSignup, Employee, org_scope_emp
    from datetime import date, timedelta

    payload = request.get_json(silent=True) or {}
    status_filter = payload.get("status", "all")
    type_filter = payload.get("type", "all")

    q = VTOOTPost.query.order_by(VTOOTPost.schedule_date.desc(), VTOOTPost.created_at.desc())
    if status_filter != "all":
        q = q.filter_by(status=status_filter)
    if type_filter != "all":
        q = q.filter_by(post_type=type_filter)

    posts = q.limit(100).all()
    result = []
    for p in posts:
        signups = VTOOTSignup.query.filter_by(post_id=p.id, status="confirmed").all()
        signup_names = []
        for s in signups:
            emp = Employee.query.get(s.employee_id)
            signup_names.append(emp.full_name if emp else f"Emp #{s.employee_id}")
        d = p.to_dict()
        d["signups"] = signup_names
        d["posted_by"] = p.posted_by
        result.append(d)

    return jsonify(success=True, posts=result)


@realtime_bp.route("/vto-ot/save", methods=["POST"])
@supervisor_required
def vto_ot_save():
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(error="Forbidden"), 403
    if user.get("is_demo"):
        return jsonify(success=True, message="Demo mode")
    from app.models import db, VTOOTPost, PlanningUnit, org_scope_pu
    from datetime import datetime as dt

    payload = request.get_json(silent=True) or {}
    post_type = payload.get("post_type", "vto")
    schedule_date = payload.get("schedule_date")
    start_time = payload.get("start_time")
    end_time = payload.get("end_time")
    hours = payload.get("hours", 0)
    slots = payload.get("slots", 1)
    lob = payload.get("lob", "")
    notes = payload.get("notes", "")
    post_id = payload.get("id")

    if not schedule_date:
        return jsonify(success=False, error="Date is required")

    pu_id = None
    if lob:
        pu = org_scope_pu().filter_by(name=lob).first()
        if pu:
            pu_id = pu.id

    try:
        sdate = dt.strptime(schedule_date, "%Y-%m-%d").date()
        stime = dt.strptime(start_time, "%H:%M").time() if start_time else None
        etime = dt.strptime(end_time, "%H:%M").time() if end_time else None
    except (ValueError, TypeError):
        return jsonify(success=False, error="Invalid date/time format")

    if post_id:
        post = VTOOTPost.query.get(post_id)
        if not post:
            return jsonify(success=False, error="Post not found")
        post.post_type = post_type
        post.schedule_date = sdate
        post.start_time = stime
        post.end_time = etime
        post.hours = hours
        post.slots = max(1, int(slots))
        post.planning_unit_id = pu_id
        post.notes = notes
    else:
        post = VTOOTPost(
            post_type=post_type,
            schedule_date=sdate,
            start_time=stime,
            end_time=etime,
            hours=hours,
            slots=max(1, int(slots)),
            planning_unit_id=pu_id,
            status="open",
            posted_by=user.get("id"),
            notes=notes,
        )
        db.session.add(post)

    db.session.commit()
    return jsonify(success=True, id=post.id)


@realtime_bp.route("/vto-ot/cancel", methods=["POST"])
@supervisor_required
def vto_ot_cancel():
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(error="Forbidden"), 403
    if user.get("is_demo"):
        return jsonify(success=True, message="Demo mode")
    from app.models import db, VTOOTPost

    payload = request.get_json(silent=True) or {}
    post_id = payload.get("id")
    post = VTOOTPost.query.get(post_id)
    if not post:
        return jsonify(success=False, error="Post not found")

    post.status = "cancelled"
    db.session.commit()
    return jsonify(success=True)


# ── Live Agents API ──────────────────────────────────────────

@realtime_bp.route("/api/live-agents", methods=["POST"])
@supervisor_required
def api_live_agents():
    """Return live agent status data grouped by LOB."""
    user = get_current_user()
    if not user:
        return jsonify(error="Not authenticated"), 401

    if user.get("is_demo"):
        from app.demo_data import get_demo_live_agents
        data = get_demo_live_agents()
        return jsonify(data)

    # Real data: read directly from Google Sheets for near-real-time status
    # Check response-level cache first (shared across all users)
    with _live_agents_cache_lock:
        _la_entry = _live_agents_cache.get("result")
        if _la_entry:
            _la_ts, _la_data = _la_entry
            if time.time() - _la_ts < _LIVE_AGENTS_CACHE_TTL:
                return jsonify(_la_data)

    try:
        from app.models import db, Employee, Schedule, ShiftSegment, org_scope_emp, org_scope_schedule

        agent_now, now_est = _get_live_agents_from_sheet()

        if not agent_now:
            log.warning("No agent status data from sheet — returning empty")
            return jsonify({"by_lob": {}, "pre_shift": []})

        log.debug(f"Sheet returned {len(agent_now)} unique agents with activity today")

        # Load active employees and build lookup by all ID fields
        # (CP user_id can match external_id_1, external_id_2, or employee_id)
        employees = org_scope_emp().filter_by(status="Active").all()
        ext_id_map = {}   # external id → Employee
        emp_id_set = set() # all employee IDs for schedule query
        for emp in employees:
            emp_id_set.add(emp.id)
            if emp.external_id_1:
                ext_id_map[emp.external_id_1.strip()] = emp
            if getattr(emp, "external_id_2", None):
                ext_id_map[emp.external_id_2.strip()] = emp
            if emp.employee_id:
                ext_id_map[str(emp.employee_id).strip()] = emp

        # ── Load today's schedules ─────────────────────────────
        today = now_est.date()
        now_time = now_est.time()
        schedules = org_scope_schedule().filter(
            Schedule.schedule_date == today,
            Schedule.status == "scheduled",
        ).all()  # segments are eager-loaded (lazy="joined" on model)

        # Build schedule lookup: employee_id → Schedule
        sched_by_emp = {}
        for s in schedules:
            sched_by_emp[s.employee_id] = s

        # Helper: what activity should the agent be doing right now?
        def _sched_now(sched):
            """Return 'break', 'lunch', or '' based on current segment."""
            if not sched or not sched.segments:
                return ""
            for seg in sched.segments:
                if seg.start_time <= now_time < seg.end_time:
                    if seg.activity_type == "break":
                        return "break"
                    if seg.activity_type == "lunch":
                        return "lunch"
            return ""

        # ── Build response ─────────────────────────────────────
        LATE_GRACE_MINS = 2  # don't flag as late/absent within this window
        by_lob = {}
        pre_shift = []
        matched = 0
        unmatched_uids = []
        logged_in_emp_ids = set()  # track who IS logged in
        dismissed_uids = _get_dismissed_today()

        for uid, ag in agent_now.items():
            emp = ext_id_map.get(uid)
            if not emp:
                unmatched_uids.append(uid)
                continue
            matched += 1
            logged_in_emp_ids.add(emp.id)

            pu = emp.planning_unit
            lob = pu.name if pu else "Unassigned"

            sched = sched_by_emp.get(emp.id)
            shift_start = sched.shift_start.strftime("%H:%M") if sched and sched.shift_start else ""
            shift_end = sched.shift_end.strftime("%H:%M") if sched and sched.shift_end else ""

            # Determine schedule flags
            not_scheduled = sched is None
            # Overnight shift detection: shift_end < shift_start means crosses midnight
            _overnight = bool(sched and sched.shift_start and sched.shift_end and sched.shift_end < sched.shift_start)
            if _overnight:
                # Pre-shift: before start and after end (e.g. 14:00 is before 19:00 start and after 02:00 end)
                is_pre_shift = bool(sched.shift_end <= now_time < sched.shift_start)
                # Shift done: after midnight and past end time (e.g. 03:00 > 02:00)
                is_shift_done = bool(now_time >= sched.shift_end and now_time < sched.shift_start)
            else:
                is_pre_shift = bool(sched and sched.shift_start and now_time < sched.shift_start)
                is_shift_done = bool(sched and sched.shift_end and now_time > sched.shift_end)
            sched_now_val = _sched_now(sched)

            # ── Attendance flags ──────────────────────────────
            attendance = ""       # live view: "", "left_early"
            was_late = False      # for schedule coloring only
            _status_lower = (ag["status"] or "").strip().lower()
            from app.realtime.actuals import _get_status_sets as _gss
            _, _, _offline_set = _gss()
            is_offline = _status_lower in _offline_set
            if sched and sched.shift_start and sched.shift_end:
                # Left Early: agent's current status is offline/logged-out
                # before their shift end.  The flag is live — if the next
                # feed update shows any new status the agent is back and the
                # flag disappears automatically.
                if is_offline and not is_shift_done and not is_pre_shift:
                    attendance = "left_early"
                # Late detection: agent's first activity was after shift start + grace
                if not is_pre_shift:
                    first_seen = ag.get("first_seen")
                    if first_seen:
                        grace_start = (datetime.datetime.combine(today, sched.shift_start)
                                       + datetime.timedelta(minutes=LATE_GRACE_MINS)).time()
                        if first_seen.time() > grace_start:
                            was_late = True

            # ── Hide agents who have left for the day ────────────
            # 1) Explicitly offline + shift done → gone
            if is_offline and is_shift_done:
                continue
            # 2) Shift ended 30+ min ago and no new status events since
            #    (ACD may not write a logout event, so agent looks stuck)
            STALE_AFTER_SHIFT_MINS = 30
            if is_shift_done and sched and sched.shift_end:
                shift_end_dt = datetime.datetime.combine(today, sched.shift_end)
                mins_past_shift = (now_est - shift_end_dt).total_seconds() / 60
                if mins_past_shift >= STALE_AFTER_SHIFT_MINS and ag["minutes_in_status"] >= STALE_AFTER_SHIFT_MINS:
                    continue  # no activity since well past shift end — treat as gone
            # 3) Offline + not scheduled + stale (30+ min) → gone
            #    Agents with no schedule who logged out long ago shouldn't linger
            if is_offline and not_scheduled and ag["minutes_in_status"] >= STALE_AFTER_SHIFT_MINS:
                continue
            # 4) Not scheduled + stale or phantom feed data
            #    The real-time feed can report phantom status events for agents
            #    who haven't actually logged in today.
            if not_scheduled:
                # 4a) Manually dismissed by user for today
                if uid in dismissed_uids:
                    continue
                first_seen = ag.get("first_seen")
                # 4b) Any status stuck for 2+ hours → stale
                STALE_UNSCHED_HOURS = 2
                if first_seen and (now_est - first_seen).total_seconds() / 3600 >= STALE_UNSCHED_HOURS:
                    continue
                # 4c) Only activity is from yesterday
                if first_seen and first_seen.date() < today:
                    continue
                # 4d) Never had a productive status (Ready, On-call, etc.)
                had_productive = ag.get("had_productive", False)
                if not had_productive:
                    continue
                # 4e) Phantom detection: unscheduled agent stuck in same status
                #     for 30+ min — no schedule means they shouldn't be here,
                #     and a real login would show schedule or status changes
                mins_stuck = ag.get("minutes_in_status", 0)
                if mins_stuck >= 30:
                    continue

            agent = {
                "name": emp.full_name,
                "user_id": uid,
                "status": ag["status"],
                "minutes_in_status": round(ag["minutes_in_status"]),
                "current_since": ag["current_since"],
                "lob": lob,
                "shift_start": shift_start,
                "shift_end": shift_end,
                "shift_done": is_shift_done,
                "sched_now": sched_now_val,
                "not_scheduled": not_scheduled,
                "pre_shift": is_pre_shift,
                "attendance": attendance,
                "was_late": was_late,
            }

            by_lob.setdefault(lob, []).append(agent)

        # ── Build "Scheduled — Not Logged In" list ─────────────
        PRE_SHIFT_LOOKAHEAD_MINS = 60  # show agents up to 60 min before shift
        for s in schedules:
            if s.employee_id in logged_in_emp_ids:
                continue  # already logged in, skip
            if not s.shift_start:
                continue
            emp = s.employee
            if not emp or emp.status != "Active":
                continue
            pu = emp.planning_unit
            lob = pu.name if pu else "Unassigned"

            start_dt = datetime.datetime.combine(today, s.shift_start)
            mins_until = (start_dt - now_est).total_seconds() / 60

            grace_dt = start_dt + datetime.timedelta(minutes=LATE_GRACE_MINS)
            if now_est > grace_dt:
                # Past start time + grace — absent
                mins_late = round((now_est - start_dt).total_seconds() / 60)
                if s.shift_end and now_time > s.shift_end:
                    continue  # shift is over, don't show
                pre_shift.append({
                    "name": emp.full_name,
                    "lob": lob,
                    "shift_start": s.shift_start.strftime("%H:%M"),
                    "indicator": "absent",
                    "mins_late": mins_late,
                })
            elif mins_until <= PRE_SHIFT_LOOKAHEAD_MINS:
                # Upcoming within lookahead window — not yet started
                pre_shift.append({
                    "name": emp.full_name,
                    "lob": lob,
                    "shift_start": s.shift_start.strftime("%H:%M"),
                    "indicator": "not_yet_started",
                    "mins_late": 0,
                })

        # Sort pre_shift: absent first (by mins_late desc), then not_yet_started (by shift_start asc)
        pre_shift.sort(key=lambda x: (0 if x["indicator"] == "absent" else 1, -x.get("mins_late", 0), x["shift_start"]))

        if unmatched_uids:
            log.warning(f"Live agents: {matched} matched, {len(unmatched_uids)} unmatched UIDs: {unmatched_uids[:10]}")
        else:
            log.debug(f"Live agents: {matched} matched, 0 unmatched")

        # Build status metadata from DB for frontend
        status_meta = {}
        try:
            from app.models import SegmentCode as _SC
            for sc in _SC.query.filter_by(is_active=True).all():
                meta = {
                    "color": sc.color or "#78909c",
                    "is_productive": sc.is_productive,
                    "activity_type": sc.activity_type or "presence",
                }
                status_meta[sc.label] = meta
        except Exception:
            pass

        result = {"by_lob": by_lob, "pre_shift": pre_shift, "status_meta": status_meta}
        with _live_agents_cache_lock:
            _live_agents_cache["result"] = (time.time(), result)
        return jsonify(result)

    except Exception as e:
        log.exception("live-agents error")
        try:
            from app.models import db
            db.session.rollback()
        except Exception:
            pass
        return jsonify(error="Failed to load live agent data. Please refresh."), 500


@realtime_bp.route("/api/dismiss-unsched", methods=["POST"])
@supervisor_required
def api_dismiss_unsched():
    """Dismiss an unscheduled agent from the live view for today."""
    user = get_current_user()
    if not user:
        return jsonify(error="Not authenticated"), 401
    if user.get("is_demo"):
        return jsonify(success=True, message="Demo mode")
    uid = (request.json or {}).get("uid", "").strip()
    if not uid:
        return jsonify(error="Missing uid"), 400
    _dismiss_uid(uid)
    log.info("Dismissed unscheduled agent uid=%s for today", uid)
    return jsonify(success=True)


@realtime_bp.route("/api/agent-detail", methods=["POST"])
@supervisor_required
def api_agent_detail():
    """Return detailed schedule + timeline for one agent."""
    user = get_current_user()
    if not user:
        return jsonify(error="Not authenticated"), 401

    payload = request.get_json(silent=True) or {}
    uid = payload.get("uid") or request.args.get("uid", "")
    if not uid:
        return jsonify(error="Missing uid"), 400

    if user.get("is_demo"):
        from app.demo_data import get_demo_agent_detail
        return jsonify(get_demo_agent_detail(uid))

    # Real data: look up agent's schedule + current status from sheet
    try:
        from app.models import db, Employee, Schedule, org_scope_emp
        from zoneinfo import ZoneInfo
        tz = get_app_timezone()
        now_est = datetime.datetime.now(tz).replace(tzinfo=None)
        today = now_est.date()

        # Find the employee by uid — match against all external ID fields
        emp = None
        employees = org_scope_emp().filter_by(status="Active").all()
        for e in employees:
            if (e.external_id_1 and e.external_id_1.strip() == uid) or \
               (getattr(e, "external_id_2", None) and e.external_id_2.strip() == uid) or \
               (e.employee_id and str(e.employee_id).strip() == uid):
                emp = e
                break

        if not emp:
            return jsonify(error="Agent not found"), 404

        now_time = now_est.time()
        sched = Schedule.query.filter_by(
            employee_id=emp.id, schedule_date=today, status="scheduled"
        ).first()

        # Build segment code → display label map
        from app.models import SegmentCode as _SC
        _seg_labels = {sc.code: sc.label for sc in _SC.query.all()}

        segments = []
        if sched and sched.segments:
            for seg in sched.segments:
                # Determine adherence class
                if seg.end_time and now_time > seg.end_time:
                    adh_class = "ok"
                    adherence = "✓ Done"
                elif seg.start_time and seg.end_time and seg.start_time <= now_time < seg.end_time:
                    adh_class = "active"
                    adherence = "● Now"
                else:
                    adh_class = "upcoming"
                    adherence = "Upcoming"
                segments.append({
                    "activity": _seg_labels.get(seg.activity_type, seg.activity_type),
                    "start": seg.start_time.strftime("%H:%M") if seg.start_time else "",
                    "end": seg.end_time.strftime("%H:%M") if seg.end_time else "",
                    "duration_mins": seg.duration_mins,
                    "adh_class": adh_class,
                    "adherence": adherence,
                })

        # Get status timeline from sheet
        agent_now, _ = _get_live_agents_from_sheet()
        rows = _read_agent_status_sheet()
        today_str = now_est.strftime("%Y-%m-%d")
        yesterday_str = (now_est.date() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        timeline = []
        for r in rows:
            r_uid = str(r.get("user_id", "") or "").strip()
            if r_uid != uid:
                continue
            st = str(r.get("start_time", "") or "").strip()
            sid = str(r.get("c_activity_sid", "") or "").strip()
            if not st.startswith(today_str) and not st.startswith(yesterday_str):
                continue
            dt_cst = _parse_datetime_str(st)
            if not dt_cst:
                continue
            dt_est = dt_cst + datetime.timedelta(hours=_cp_tz_offset_hours())
            if dt_est.date() != today:
                continue
            status = _get_status_map().get(sid, sid[:20] if sid else "Unknown")
            timeline.append({
                "time": dt_est.strftime("%H:%M"),
                "status": status,
            })
        timeline.sort(key=lambda x: x["time"])

        current = agent_now.get(uid, {})

        return jsonify({
            "name": emp.full_name,
            "lob": emp.planning_unit.name if emp.planning_unit else "Unassigned",
            "shift_start": sched.shift_start.strftime("%H:%M") if sched and sched.shift_start else "",
            "shift_end": sched.shift_end.strftime("%H:%M") if sched and sched.shift_end else "",
            "segments": segments,
            "timeline": timeline,
            "current_status": current.get("status", "Offline"),
            "current_since": current.get("current_since", ""),
            "minutes_in_status": round(current.get("minutes_in_status", 0)),
        })
    except Exception as e:
        log.exception("agent-detail error")
        return jsonify(error=str(e)), 500


@realtime_bp.route("/vto-ot/delete", methods=["POST"])
@supervisor_required
def vto_ot_delete():
    user = get_current_user()
    if not user or user.get("role") not in ("admin", "supervisor"):
        return jsonify(error="Forbidden"), 403
    if user.get("is_demo"):
        return jsonify(success=True, message="Demo mode")
    from app.models import db, VTOOTPost, VTOOTSignup

    payload = request.get_json(silent=True) or {}
    post_id = payload.get("id")
    post = VTOOTPost.query.get(post_id)
    if not post:
        return jsonify(success=False, error="Post not found")

    VTOOTSignup.query.filter_by(post_id=post_id).delete()
    db.session.delete(post)
    db.session.commit()
    return jsonify(success=True)


# ═════════════════════════════════════════════════════════════
# SMART VTO / OT SUGGESTIONS
# ═════════════════════════════════════════════════════════════

@realtime_bp.route("/api/vto-ot-suggestions", methods=["POST"])
@supervisor_required
def vto_ot_suggestions():
    """Compare scheduled agents vs forecast requirements for the next 4 hours
    and return actionable VTO (overstaffed) / OT (understaffed) suggestions.

    POST JSON: {lob?, date?}
    """
    try:
        from app.models import (db, Schedule, ForecastInterval,
                                RequirementInterval, PlanningUnit,
                                EmployeePlanningUnit, Employee,
                                org_scope_emp, org_scope_pu)

        payload = request.get_json(silent=True) or {}
        lob = (payload.get("lob") or "").strip() or LOB_ALL_LABEL
        date_str = payload.get("date", "")
        date_obj = (datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                    if date_str else datetime.date.today())

        user = get_current_user()
        if user and user.get("is_demo"):
            return _demo_vto_ot_suggestions(date_obj)

        # Resolve PU ids
        pu_ids = []
        if lob and lob != LOB_ALL_LABEL:
            for lname in lob.split(","):
                lname = lname.strip()
                if not lname or lname == LOB_ALL_LABEL:
                    continue
                pu = org_scope_pu().filter(
                    db.func.lower(PlanningUnit.name) == lname.lower()
                ).first()
                if pu:
                    pu_ids.append(pu.id)
        if not pu_ids:
            # All LOBs
            pu_ids = [p.id for p in org_scope_pu().filter_by(is_active=True).all()]

        # Determine time window: now → +4 hours in 30-min intervals
        tz = get_app_timezone()
        now = datetime.datetime.now(tz) if tz else datetime.datetime.now()
        now_naive = now.replace(tzinfo=None) if now.tzinfo else now

        # Round to current 30-min interval
        base_min = (now_naive.minute // 30) * 30
        interval_start = now_naive.replace(minute=base_min, second=0, microsecond=0)

        suggestions = []
        total_vto = 0
        total_ot = 0
        interval_count = 0

        for i in range(8):  # 8 × 30 min = 4 hours
            iv_time = interval_start + datetime.timedelta(minutes=i * 30)
            iv_label = iv_time.strftime("%H:%M")
            iv_dt = datetime.datetime.combine(date_obj, iv_time.time())

            # Count scheduled agents whose shift covers this interval
            iv_time_obj = iv_time.time()
            scheduled = Schedule.query.filter(
                Schedule.planning_unit_id.in_(pu_ids),
                Schedule.schedule_date == date_obj,
                Schedule.shift_start <= iv_time_obj,
                Schedule.shift_end > iv_time_obj,
                Schedule.status == "scheduled",
            ).count()

            # Also count null-PU schedules for employees in these PUs
            direct_emp_ids = {e.id for e in org_scope_emp().filter(
                Employee.planning_unit_id.in_(pu_ids), Employee.status == "Active"
            ).all()}
            assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
                EmployeePlanningUnit.planning_unit_id.in_(pu_ids)
            ).all()}
            all_emp_ids = list(direct_emp_ids | assigned_emp_ids)
            if all_emp_ids:
                null_pu = Schedule.query.filter(
                    Schedule.planning_unit_id.is_(None),
                    Schedule.employee_id.in_(all_emp_ids),
                    Schedule.schedule_date == date_obj,
                    Schedule.shift_start <= iv_time_obj,
                    Schedule.shift_end > iv_time_obj,
                    Schedule.status == "scheduled",
                ).count()
                scheduled += null_pu

            # Get requirement (Erlang-C based) for this interval
            req_row = RequirementInterval.query.filter(
                RequirementInterval.planning_unit_id.in_(pu_ids),
                RequirementInterval.timestamp >= iv_dt,
                RequirementInterval.timestamp < iv_dt + datetime.timedelta(minutes=30),
            ).first()
            required = int(req_row.agents_required) if req_row else 0

            # Fallback: estimate from forecast if no requirement exists
            if not required:
                fc = ForecastInterval.query.filter(
                    ForecastInterval.planning_unit_id.in_(pu_ids),
                    ForecastInterval.timestamp >= iv_dt,
                    ForecastInterval.timestamp < iv_dt + datetime.timedelta(minutes=30),
                ).first()
                if fc and fc.offered and fc.aht:
                    # Simple Erlang approximation: traffic / (1 - occupancy)
                    traffic = (fc.offered * fc.aht) / 1800
                    required = max(int(traffic / 0.80) + 1, 1)  # ~80% occupancy

            interval_count += 1

            if scheduled == 0 and required == 0:
                continue

            gap = scheduled - required
            if gap >= 2:
                count = gap
                total_vto += count
                suggestions.append({
                    "interval": iv_label,
                    "type": "VTO",
                    "count": count,
                    "scheduled": scheduled,
                    "required": required,
                    "reason": f"{count} agent{'s' if count != 1 else ''} over requirement",
                })
            elif gap <= -1 and required > 0:
                count = abs(gap)
                total_ot += count
                suggestions.append({
                    "interval": iv_label,
                    "type": "OT",
                    "count": count,
                    "scheduled": scheduled,
                    "required": required,
                    "reason": f"{count} agent{'s' if count != 1 else ''} under requirement",
                })

        return jsonify({
            "success": True,
            "suggestions": suggestions,
            "summary": {
                "total_vto": total_vto,
                "total_ot": total_ot,
                "next_4h_intervals": interval_count,
            },
        })

    except Exception as e:
        log.exception("VTO/OT suggestions error")
        return jsonify({"success": False, "error": str(e)})


def _demo_vto_ot_suggestions(date_obj):
    """Return realistic demo VTO/OT suggestions."""
    now = datetime.datetime.now()
    base_min = (now.minute // 30) * 30
    start = now.replace(minute=base_min, second=0, microsecond=0)

    suggestions = []
    import random
    random.seed(date_obj.toordinal())
    for i in range(8):
        iv = start + datetime.timedelta(minutes=i * 30)
        label = iv.strftime("%H:%M")
        sched = random.randint(10, 20)
        req = random.randint(8, 18)
        gap = sched - req
        if gap >= 2:
            suggestions.append({
                "interval": label, "type": "VTO", "count": gap,
                "scheduled": sched, "required": req,
                "reason": f"{gap} agents over requirement",
            })
        elif gap <= -1:
            suggestions.append({
                "interval": label, "type": "OT", "count": abs(gap),
                "scheduled": sched, "required": req,
                "reason": f"{abs(gap)} agents under requirement",
            })

    total_vto = sum(s["count"] for s in suggestions if s["type"] == "VTO")
    total_ot = sum(s["count"] for s in suggestions if s["type"] == "OT")
    return jsonify({
        "success": True,
        "suggestions": suggestions,
        "summary": {"total_vto": total_vto, "total_ot": total_ot, "next_4h_intervals": 8},
    })
