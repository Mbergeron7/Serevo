"""
forecasting/engine.py — Forecast analysis, generation & Erlang C
================================================================
Provides:
  - Historical forecast data retrieval (volume, AHT, requirements)
  - Forecast generation via moving average & weighted trends
  - Erlang C staffing calculations
  - What-if scenario modelling
  - Accuracy tracking (forecast vs actuals)
"""

import math
import logging
import datetime
from collections import defaultdict

log = logging.getLogger("serevo.forecasting")

def _org_pu():
    from app.models import org_scope_pu
    return org_scope_pu()

DEFAULT_INTERVAL_MINS = 30
DEFAULT_SERVICE_LEVEL_TARGET = 0.80   # 80 %
DEFAULT_TARGET_ASA = 30               # 30 seconds
DEFAULT_OCCUPANCY = 0.51
DEFAULT_SHRINKAGE = 0.30


# ═══════════════════════════════════════════════════════════════
# ROUTE-BASED PU RESOLUTION
# ═══════════════════════════════════════════════════════════════

def _resolve_pu_by_name(lob):
    """Resolve a LOB/PU name to a PlanningUnit, exact match first."""
    from app.models import PlanningUnit
    from app.data_source import normalize_lob
    lob_stripped = str(lob).strip()
    unit = _org_pu().filter_by(name=lob_stripped).first()
    if not unit:
        unit = _org_pu().filter_by(name=normalize_lob(lob_stripped)).first()
    return unit


def _get_pu_route_ids(planning_unit_id):
    """Get the list of active route_id strings assigned to a planning unit."""
    from app.models import CallRoute
    routes = CallRoute.query.filter_by(
        planning_unit_id=planning_unit_id, is_active=True
    ).all()
    return [r.route_id for r in routes]


def _build_actuals_query(unit, start_str, end_str):
    """Build an IntervalActual query filtered by the PU's assigned routes.
    Falls back to planning_unit_id when no routes are assigned.

    For PUs WITH routes assigned:
      - Rows with a matching route_id are included
      - Rows with NULL route_id AND the same planning_unit_id are also
        included (legacy data from before route tagging existed)
    """
    from app.models import IntervalActual
    from sqlalchemy import func as sa_func, or_, and_

    route_ids = _get_pu_route_ids(unit.id)

    if route_ids:
        # Route-based: include rows that match assigned route_ids
        # PLUS legacy rows (route_id IS NULL) stored under this PU's id.
        # Legacy data was loaded before route tagging existed and is
        # valid historical data for the planning unit.
        return IntervalActual.query.filter(
            or_(
                IntervalActual.route_id.in_(route_ids),
                and_(
                    IntervalActual.planning_unit_id == unit.id,
                    IntervalActual.route_id.is_(None),
                ),
            ),
            sa_func.date(IntervalActual.timestamp) >= start_str,
            sa_func.date(IntervalActual.timestamp) <= end_str,
        ).order_by(IntervalActual.timestamp)
    else:
        # No routes assigned — fall back to planning_unit_id (legacy/CSV data)
        return IntervalActual.query.filter(
            IntervalActual.planning_unit_id == unit.id,
            sa_func.date(IntervalActual.timestamp) >= start_str,
            sa_func.date(IntervalActual.timestamp) <= end_str,
        ).order_by(IntervalActual.timestamp)


# ═══════════════════════════════════════════════════════════════
# LOB OPERATING-HOURS HELPERS
# ═══════════════════════════════════════════════════════════════

def _get_lob_setting(lob):
    """Look up LOBSetting for a given LOB name (via its PlanningUnit).
    Returns (lob_setting_or_None, planning_unit_or_None)."""
    try:
        from app.models import PlanningUnit, LOBSetting
        from app.data_source import normalize_lob
        lob_stripped = str(lob).strip()
        pu = _org_pu().filter_by(name=lob_stripped).first()
        if not pu:
            pu = _org_pu().filter_by(name=normalize_lob(lob_stripped)).first()
        if pu:
            return pu.lob_setting, pu
    except Exception as e:
        log.warning("Could not load LOB setting for '%s': %s", lob, e)
    return None, None


def _operating_slots(lob_setting, target_date, planning_unit=None):
    """
    Return sorted list of time-slot strings (e.g. '08:00', '08:30', …)
    covering every interval within the LOB's operating hours for a given date.

    Checks per-day PlanningUnitBusinessHours first (from the planning unit's
    Business Hours tab), then falls back to the LOBSetting weekday/sat/sun
    columns.

    Returns None if no hours can be determined (caller uses history as-is).
    """
    dow = target_date.weekday()
    day_names = ["monday", "tuesday", "wednesday", "thursday",
                 "friday", "saturday", "sunday"]
    start_str = None
    end_str = None

    # Resolve the planning unit
    pu = planning_unit
    if not pu and lob_setting:
        try:
            pu = lob_setting.planning_unit
        except Exception:
            pass

    # Try per-day business hours from the planning unit first
    pu_has_any_hours = False
    if pu:
        try:
            bh_list = pu.business_hours
            if bh_list:
                pu_has_any_hours = len(bh_list) > 0
                day_name = day_names[dow]
                for bh in bh_list:
                    if bh.day_type.lower() == day_name:
                        # Check validity dates
                        if bh.valid_from and target_date < bh.valid_from:
                            continue
                        if bh.valid_to and target_date > bh.valid_to:
                            continue
                        start_str = bh.open_time
                        end_str = bh.close_time
                        break
        except Exception as e:
            log.warning("Could not check business hours: %s", e)

    # If the PU has business hours for some days but NOT this day,
    # treat this day as closed (return empty list).
    if pu_has_any_hours and not start_str:
        return []

    # Fall back to LOBSetting weekday/sat/sun columns only when
    # the PU has NO business hours configured at all.
    if (not start_str or not end_str) and lob_setting:
        start_str, end_str = lob_setting.get_hours_for_day(dow)

    if not start_str or not end_str:
        return None

    interval = (lob_setting.interval_minutes if lob_setting else None) or DEFAULT_INTERVAL_MINS

    try:
        sh, sm = int(start_str.split(":")[0]), int(start_str.split(":")[1])
        eh, em = int(end_str.split(":")[0]), int(end_str.split(":")[1])
    except (ValueError, IndexError):
        return None

    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em
    if end_mins <= start_mins:
        # Overnight wrap-around (e.g., 22:00-06:00)
        slots = []
        m = start_mins
        while m < 24 * 60:
            slots.append(f"{m // 60:02d}:{m % 60:02d}")
            m += interval
        m = 0
        while m < end_mins:
            slots.append(f"{m // 60:02d}:{m % 60:02d}")
            m += interval
        return slots if slots else None

    slots = []
    m = start_mins
    while m < end_mins:
        slots.append(f"{m // 60:02d}:{m % 60:02d}")
        m += interval
    return slots


def _fill_operating_hours(forecast_rows, lob_setting, fc_date, planning_unit=None):
    """
    Given forecast rows for a single date (from historical averages) and the
    LOB's operating hours, ensure every operating interval is represented.

    For intervals with no historical data, volume is distributed proportionally
    based on neighboring known intervals, or evenly if no history at all.
    AHT for missing slots uses the day's average AHT.

    Returns the complete list of rows for that date.
    """
    slots = _operating_slots(lob_setting, fc_date, planning_unit=planning_unit)
    if slots is None:
        return forecast_rows  # no LOB setting — return as-is
    if len(slots) == 0:
        return []  # PU is closed on this day — no forecast rows

    date_str = fc_date.strftime("%Y-%m-%d")

    # Build lookup of existing forecast data by time
    existing = {}
    for row in forecast_rows:
        existing[row["time"]] = row

    # If we have no historical data at all, return zero-volume rows
    # (Erlang C will produce 0 agents required — better than nothing)
    if not existing:
        return [{"date": date_str, "time": t, "offered": 0, "aht": 0}
                for t in slots]

    # Compute average AHT from known intervals (volume-weighted)
    total_vol = sum(r["offered"] for r in existing.values())
    if total_vol > 0:
        avg_aht = sum(r["offered"] * r["aht"] for r in existing.values()) / total_vol
    else:
        avg_aht = sum(r["aht"] for r in existing.values()) / len(existing) if existing else 0

    # For missing slots, distribute volume proportionally.
    # Strategy: use the average volume across known slots.
    known_count = len(existing)
    avg_vol = total_vol / known_count if known_count > 0 else 0

    result = []
    for t in slots:
        if t in existing:
            result.append(existing[t])
        else:
            # Fill with average volume and AHT from known intervals
            result.append({
                "date": date_str,
                "time": t,
                "offered": round(avg_vol, 2),
                "aht": round(avg_aht, 1),
            })

    return result


# ═══════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════

def _get_val(row, *keys):
    """Case-insensitive column lookup — try each key as-is, title-case, and lower."""
    for k in keys:
        for variant in (k, k.title(), k.lower(), k.upper()):
            v = row.get(variant)
            if v is not None and str(v).strip():
                return str(v).strip()
    return ""


# ═══════════════════════════════════════════════════════════════
# DATA RETRIEVAL
# ═══════════════════════════════════════════════════════════════

def _get_sheet():
    """Return the Google Sheet object, or None."""
    try:
        from app.data_source import _open_capacity_sheet
        sheet, err = _open_capacity_sheet()
        return None if err else sheet
    except Exception:
        return None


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


def get_forecast_data(lob, start_date, end_date, sheet=None):
    """
    Retrieve stored forecast data for a LOB across a date range.
    Returns list of {date, time, offered, aht} sorted by timestamp.
    """
    import os
    # When using Postgres, read from ForecastInterval table
    if os.environ.get("DATA_SOURCE", "").strip().lower() == "postgres":
        try:
            from app.data_source import normalize_lob
            from app.models import ForecastInterval, PlanningUnit
            from sqlalchemy import func as sa_func
            lob_stripped = str(lob).strip()
            # Exact match first — so "PS Care FR" finds that PU, not the parent
            unit = _org_pu().filter_by(name=lob_stripped).first()
            if not unit:
                normalized = normalize_lob(lob_stripped)
                unit = _org_pu().filter_by(name=normalized).first()
            if not unit:
                return [], f"No planning unit found for '{lob}'"
            start_str = start_date.strftime("%Y-%m-%d")
            end_str = end_date.strftime("%Y-%m-%d")
            rows = ForecastInterval.query.filter(
                ForecastInterval.planning_unit_id == unit.id,
                sa_func.date(ForecastInterval.timestamp) >= start_str,
                sa_func.date(ForecastInterval.timestamp) <= end_str,
            ).order_by(ForecastInterval.timestamp).all()
            results = []
            for r in rows:
                ts = r.timestamp
                results.append({
                    "date": ts.strftime("%Y-%m-%d"),
                    "time": ts.strftime("%H:%M"),
                    "offered": float(r.offered or 0),
                    "aht": float(r.aht or 0),
                })
            if results:
                return results, None
            # DB had the unit but no rows — fall through to sheets
        except Exception as e:
            log.info(f"DB forecast lookup failed for '{lob}': {e}")

    # Fallback: try Google Sheets
    try:
        from app.data_source import SheetSource
        src = SheetSource()
        rows, err = src._records("FORECAST RAW")
        if err or not rows:
            return [], "No forecast data available"

        start_str = start_date.strftime("%Y-%m-%d")
        end_str = end_date.strftime("%Y-%m-%d")
        results = []

        for r in rows:
            row_lob = _get_val(r, "LOB")
            if row_lob.lower() != lob.strip().lower():
                continue
            # Support separate Date + Timestamp columns, or combined Timestamp
            date_col = _get_val(r, "Date")
            ts_col = _get_val(r, "Timestamp")
            if date_col and len(date_col) >= 10:
                date_part = date_col[:10]
                time_part = ts_col[:5] if ts_col else "00:00"
            elif len(ts_col) > 10:
                date_part = ts_col[:10]
                time_part = ts_col[11:16]
            else:
                continue
            if date_part < start_str or date_part > end_str:
                continue
            offered_raw = _get_val(r, "Offered", "offered") or "0"
            aht_raw = _get_val(r, "AHT", "aht") or "0"
            results.append({
                "date": date_part,
                "time": time_part,
                "offered": float(offered_raw),
                "aht": float(aht_raw),
            })

        results.sort(key=lambda x: (x["date"], x["time"]))
        return results, None
    except Exception as e:
        return [], str(e)


def get_requirements_data(lob, start_date, end_date, sheet=None):
    """
    Retrieve stored requirements data for a LOB across a date range.
    Returns list of {date, time, agents_required} sorted by timestamp.
    """
    import os
    # When using Postgres, read from RequirementInterval table
    if os.environ.get("DATA_SOURCE", "").strip().lower() == "postgres":
        try:
            from app.data_source import normalize_lob
            from app.models import RequirementInterval, PlanningUnit
            from sqlalchemy import func as sa_func
            lob_stripped = str(lob).strip()
            unit = _org_pu().filter_by(name=lob_stripped).first()
            if not unit:
                normalized = normalize_lob(lob_stripped)
                unit = _org_pu().filter_by(name=normalized).first()
            if not unit:
                return [], None  # No requirements yet, not an error
            start_str = start_date.strftime("%Y-%m-%d")
            end_str = end_date.strftime("%Y-%m-%d")
            rows = RequirementInterval.query.filter(
                RequirementInterval.planning_unit_id == unit.id,
                sa_func.date(RequirementInterval.timestamp) >= start_str,
                sa_func.date(RequirementInterval.timestamp) <= end_str,
            ).order_by(RequirementInterval.timestamp).all()
            results = []
            for r in rows:
                ts = r.timestamp
                results.append({
                    "date": ts.strftime("%Y-%m-%d"),
                    "time": ts.strftime("%H:%M"),
                    "agents_required": float(r.agents_required or 0),
                })
            return results, None
        except Exception as e:
            return [], str(e)

    try:
        from app.data_source import SheetSource
        src = SheetSource()
        rows, err = src._records("REQUIREMENTS RAW")
        if err or not rows:
            return [], "No requirements data available"

        start_str = start_date.strftime("%Y-%m-%d")
        end_str = end_date.strftime("%Y-%m-%d")
        results = []

        for r in rows:
            row_lob = _get_val(r, "LOB")
            if row_lob.lower() != lob.strip().lower():
                continue
            date_col = _get_val(r, "Date")
            ts_col = _get_val(r, "Timestamp")
            if date_col and len(date_col) >= 10:
                date_part = date_col[:10]
                time_part = ts_col[:5] if ts_col else "00:00"
            elif len(ts_col) > 10:
                date_part = ts_col[:10]
                time_part = ts_col[11:16]
            else:
                continue
            if date_part < start_str or date_part > end_str:
                continue
            req_raw = _get_val(r, "Agents Required", "agents_required") or "0"
            results.append({
                "date": date_part,
                "time": time_part,
                "agents_required": float(req_raw),
            })

        results.sort(key=lambda x: (x["date"], x["time"]))
        return results, None
    except Exception as e:
        return [], str(e)


def get_historical_actuals(lob, start_date, end_date):
    """
    Retrieve actual call volume from IntervalActual for a LOB across a date range.
    Returns list of {date, time, offered, aht} sorted by timestamp.
    Uses route-based filtering: only pulls data from routes assigned to the PU.
    """
    import os
    if os.environ.get("DATA_SOURCE", "").strip().lower() != "postgres":
        return [], None
    try:
        unit = _resolve_pu_by_name(lob)
        if not unit:
            return [], f"No planning unit found for '{lob}'"
        start_str = start_date.strftime("%Y-%m-%d")
        end_str = end_date.strftime("%Y-%m-%d")
        rows = _build_actuals_query(unit, start_str, end_str).all()

        # Aggregate across routes: a PU with multiple routes will have
        # separate rows per route for the same interval.  SUM volume
        # metrics (offered, answered, abandoned) and weighted-average
        # rate metrics (AHT, ASA) so the forecast sees the full volume.
        #
        # Legacy duplicates (same data with route_id=NULL *and* a real
        # route_id) are handled by grouping per route_id first: for each
        # (date, time) we keep the best value per route_id (covering the
        # NULL-route legacy copy vs the tagged copy), then sum across
        # distinct routes.
        from collections import defaultdict

        # Step 1: per (date, time, route_id) — max to dedup legacy copies
        per_route = defaultdict(lambda: {"offered": 0, "answered": 0,
                                          "abandoned": 0, "aht": 0, "asa": 0})
        for r in rows:
            ts = r.timestamp
            route = r.route_id or "__none__"
            key = (ts.strftime("%Y-%m-%d"), ts.strftime("%H:%M"), route)
            b = per_route[key]
            b["offered"]   = max(b["offered"],   float(r.offered or 0))
            b["answered"]  = max(b["answered"],  float(r.answered or 0))
            b["abandoned"] = max(b["abandoned"], float(r.abandoned or 0))
            b["aht"]       = max(b["aht"],       float(r.aht_secs or 0))
            b["asa"]       = max(b["asa"],       float(r.asa_secs or 0))

        # Step 2: sum across routes per (date, time)
        buckets = defaultdict(lambda: {"offered": 0, "answered": 0,
                                        "abandoned": 0,
                                        "aht_w": 0.0, "aht_n": 0,
                                        "asa_w": 0.0, "asa_n": 0})
        for (date_s, time_s, _route), vals in per_route.items():
            b = buckets[(date_s, time_s)]
            b["offered"]   += vals["offered"]
            b["answered"]  += vals["answered"]
            b["abandoned"] += vals["abandoned"]
            if vals["aht"] > 0:
                # Weight by answered if available, otherwise by offered
                weight = vals["answered"] if vals["answered"] > 0 else vals["offered"]
                if weight > 0:
                    b["aht_w"] += vals["aht"] * weight
                    b["aht_n"] += weight
            if vals["asa"] > 0:
                weight = vals["answered"] if vals["answered"] > 0 else vals["offered"]
                if weight > 0:
                    b["asa_w"] += vals["asa"] * weight
                    b["asa_n"] += weight

        results = []
        for (date_s, time_s), b in sorted(buckets.items()):
            results.append({
                "date": date_s, "time": time_s,
                "offered": b["offered"], "answered": b["answered"],
                "abandoned": b["abandoned"],
                "aht": round(b["aht_w"] / b["aht_n"], 1) if b["aht_n"] else 0,
                "asa": round(b["asa_w"] / b["asa_n"], 1) if b["asa_n"] else 0,
            })

        return results, None
    except Exception as e:
        return [], str(e)


def get_available_dates(lob, sheet=None):
    """Return sorted list of distinct dates with forecast data for a LOB."""
    try:
        from app.data_source import SheetSource
        src = SheetSource()
        rows, err = src._records("FORECAST RAW")
        if err or not rows:
            return []
        dates = set()
        for r in rows:
            row_lob = _get_val(r, "LOB")
            if row_lob.lower() != lob.strip().lower():
                continue
            date_col = _get_val(r, "Date")
            ts = _get_val(r, "Timestamp")
            if date_col and len(date_col) >= 10:
                dates.add(date_col[:10])
            elif len(ts) >= 10:
                dates.add(ts[:10])
        return sorted(dates)
    except Exception:
        return []


# ═══════════════════════════════════════════════════════════════
# DAILY AGGREGATION HELPERS
# ═══════════════════════════════════════════════════════════════

def aggregate_daily(intervals):
    """
    Aggregate interval data into daily summaries.
    Input: list of dicts with 'date', 'offered', 'aht' keys.
    Returns: dict keyed by date → {total_offered, avg_aht, intervals, peak_offered}
    """
    by_date = defaultdict(list)
    for row in intervals:
        by_date[row["date"]].append(row)

    daily = {}
    for date_str, rows in sorted(by_date.items()):
        total_offered = sum(r["offered"] for r in rows)
        total_aht_weighted = sum(r["offered"] * r["aht"] for r in rows)
        avg_aht = total_aht_weighted / total_offered if total_offered > 0 else 0
        peak_offered = max(r["offered"] for r in rows) if rows else 0

        daily[date_str] = {
            "date": date_str,
            "total_offered": round(total_offered, 1),
            "avg_aht": round(avg_aht, 1),
            "intervals": len(rows),
            "peak_offered": round(peak_offered, 1),
        }
    return daily


# ═══════════════════════════════════════════════════════════════
# FORECAST GENERATION
# ═══════════════════════════════════════════════════════════════

def generate_forecast_moving_avg(lob, historical_days, forecast_days,
                                  window=7, sheet=None):
    """
    Generate a forecast using Simple Moving Average.

    Looks back `historical_days` from today, computes a `window`-day
    moving average for each interval time slot, then projects forward
    `forecast_days` into the future.

    Returns {
        method: "moving_average",
        window: int,
        historical: [{date, time, offered, aht}],
        forecast: [{date, time, offered, aht}],
    }
    """
    today = datetime.date.today()
    hist_start = today - datetime.timedelta(days=historical_days)
    hist_end = today - datetime.timedelta(days=1)

    # Try actuals first (from IntervalActual / realtime sync),
    # then fall back to stored forecast data
    historical, err = get_historical_actuals(lob, hist_start, hist_end)
    if not historical:
        historical, err = get_forecast_data(lob, hist_start, hist_end, sheet)
    if err or not historical:
        return {
            "method": "moving_average",
            "window": window,
            "historical": [],
            "forecast": [],
            "error": err or "No historical data found",
        }

    # Group by (day_of_week, time) for DOW-aware pattern recognition
    by_dow_time = defaultdict(list)
    for row in historical:
        try:
            d = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
            dow = d.weekday()
            by_dow_time[(dow, row["time"])].append((row, d))
        except Exception:
            continue

    # Look up LOB operating hours
    lob_setting, _pu = _get_lob_setting(lob)

    # Project forward using DOW-matched averages over the last `window` same-DOW days
    forecast = []
    all_times = set(ts for (_, ts) in by_dow_time.keys())
    for d in range(1, forecast_days + 1):
        fc_date = today + datetime.timedelta(days=d - 1)
        date_str = fc_date.strftime("%Y-%m-%d")
        dow = fc_date.weekday()

        day_rows = []
        for time_str in sorted(all_times):
            entries = by_dow_time.get((dow, time_str), [])
            if not entries:
                # Fall back to any DOW for that time
                for dw in range(7):
                    entries = by_dow_time.get((dw, time_str), [])
                    if entries:
                        break
            if not entries:
                continue

            # Use most recent `window` entries for this DOW + time
            recent = sorted(entries, key=lambda x: x[1], reverse=True)[:window]
            avg_offered = sum(r[0]["offered"] for r in recent) / len(recent)
            total_weight = sum(r[0]["offered"] for r in recent)
            avg_aht = (sum(r[0]["offered"] * r[0]["aht"] for r in recent) / total_weight
                       if total_weight > 0 else 0)

            day_rows.append({
                "date": date_str,
                "time": time_str,
                "offered": round(avg_offered, 2),
                "aht": round(avg_aht, 1),
            })
        # Fill all operating-hour intervals
        day_rows = _fill_operating_hours(day_rows, lob_setting, fc_date, planning_unit=_pu)
        forecast.extend(day_rows)

    return {
        "method": "moving_average",
        "window": window,
        "historical_days_used": len(set(r["date"] for r in historical)),
        "historical": historical,
        "forecast": forecast,
    }


def generate_forecast_weighted(lob, historical_days, forecast_days,
                                sheet=None):
    """
    Generate a forecast using Weighted Moving Average.

    More recent days get higher weight. Same-day-of-week matching
    is applied where possible (e.g., Mondays weighted by past Mondays).

    Returns same shape as moving_avg.
    """
    today = datetime.date.today()
    hist_start = today - datetime.timedelta(days=historical_days)
    hist_end = today - datetime.timedelta(days=1)

    historical, err = get_historical_actuals(lob, hist_start, hist_end)
    if not historical:
        historical, err = get_forecast_data(lob, hist_start, hist_end, sheet)
    if err or not historical:
        return {
            "method": "weighted_trend",
            "historical": [],
            "forecast": [],
            "error": err or "No historical data found",
        }

    # Group by day-of-week + time
    by_dow_time = defaultdict(list)
    for row in historical:
        try:
            d = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
            dow = d.weekday()
            by_dow_time[(dow, row["time"])].append((row, d))
        except Exception:
            continue

    # Weight function: more recent = higher weight
    # Use slower decay for long windows (>180 days) so older data still contributes
    decay_rate = 0.01 if historical_days > 180 else 0.1

    def calc_weight(row_date, ref_date):
        delta = (ref_date - row_date).days
        if delta <= 0:
            return 1.0
        return 1.0 / (1.0 + decay_rate * delta)

    # Look up LOB operating hours
    lob_setting, _pu = _get_lob_setting(lob)

    forecast = []
    for d_offset in range(forecast_days):
        fc_date = today + datetime.timedelta(days=d_offset)
        date_str = fc_date.strftime("%Y-%m-%d")
        dow = fc_date.weekday()

        # For each time slot, compute weighted average
        # First try same-DOW data, fall back to all data for that time
        time_slots = set()
        for (dw, ts) in by_dow_time.keys():
            time_slots.add(ts)

        day_rows = []
        for time_str in sorted(time_slots):
            entries = by_dow_time.get((dow, time_str), [])
            if not entries:
                # Fall back to any DOW
                for dw in range(7):
                    entries = by_dow_time.get((dw, time_str), [])
                    if entries:
                        break
            if not entries:
                continue

            total_w = 0
            w_offered = 0
            w_aht_num = 0

            for row, row_date in entries:
                w = calc_weight(row_date, today)
                total_w += w
                w_offered += w * row["offered"]
                w_aht_num += w * row["offered"] * row["aht"]

            if total_w > 0:
                avg_offered = w_offered / total_w
                avg_aht = w_aht_num / w_offered if w_offered > 0 else 0
            else:
                avg_offered = 0
                avg_aht = 0

            day_rows.append({
                "date": date_str,
                "time": time_str,
                "offered": round(avg_offered, 2),
                "aht": round(avg_aht, 1),
            })

        # Fill all operating-hour intervals
        day_rows = _fill_operating_hours(day_rows, lob_setting, fc_date, planning_unit=_pu)
        forecast.extend(day_rows)

    return {
        "method": "weighted_trend",
        "historical_days_used": historical_days,
        "historical": historical,
        "forecast": forecast,
    }


# ═══════════════════════════════════════════════════════════════
# HOLT-WINTERS (TRIPLE EXPONENTIAL SMOOTHING)
# ═══════════════════════════════════════════════════════════════

def _holt_winters_forecast(series, season_length=7, forecast_steps=7,
                            alpha=0.3, beta=0.05, gamma=0.15):
    """
    Multiplicative Holt-Winters triple exponential smoothing.

    Args:
        series: list of numeric values (daily totals), at least 2*season_length
        season_length: seasonal period (7 for weekly pattern)
        forecast_steps: how many steps ahead to forecast
        alpha: level smoothing (0-1)
        beta: trend smoothing (0-1)
        gamma: seasonal smoothing (0-1)

    Returns list of forecast_steps values.
    """
    n = len(series)
    if n < season_length * 2:
        # Not enough data — fall back to simple average
        avg = sum(series) / n if n > 0 else 0
        return [avg] * forecast_steps

    # Initialise level as average of first season
    first_season = series[:season_length]
    level = sum(first_season) / season_length

    # Initialise trend from first two seasons
    second_season = series[season_length:season_length * 2]
    trend = (sum(second_season) - sum(first_season)) / (season_length ** 2)

    # Initialise seasonal indices (multiplicative)
    seasonals = []
    for i in range(season_length):
        avg_s = sum(first_season) / season_length
        seasonals.append(first_season[i] / avg_s if avg_s > 0 else 1.0)

    # Smooth through the observed data
    for i in range(n):
        val = series[i]
        s_idx = i % season_length
        prev_seasonal = seasonals[s_idx]

        # Guard against zero seasonal
        if prev_seasonal == 0:
            prev_seasonal = 0.001

        new_level = alpha * (val / prev_seasonal) + (1 - alpha) * (level + trend)
        new_trend = beta * (new_level - level) + (1 - beta) * trend
        new_seasonal = gamma * (val / new_level if new_level > 0 else 1.0) + (1 - gamma) * prev_seasonal

        level = new_level
        trend = new_trend
        seasonals[s_idx] = new_seasonal

    # Forecast
    forecasts = []
    for step in range(1, forecast_steps + 1):
        s_idx = (n + step - 1) % season_length
        fc = (level + step * trend) * seasonals[s_idx]
        forecasts.append(max(0, fc))

    return forecasts


def generate_forecast_holt_winters(lob, historical_days, forecast_days,
                                    sheet=None):
    """
    Generate a forecast using Holt-Winters triple exponential smoothing.

    Uses multiplicative seasonality with a 7-day seasonal cycle.
    Decomposes each day into intraday patterns (by time slot) and
    applies Holt-Winters to the daily totals, then distributes
    across intervals using the average intraday shape.
    """
    today = datetime.date.today()
    hist_start = today - datetime.timedelta(days=historical_days)
    hist_end = today - datetime.timedelta(days=1)

    historical, err = get_historical_actuals(lob, hist_start, hist_end)
    if not historical:
        historical, err = get_forecast_data(lob, hist_start, hist_end, sheet)
    if err or not historical:
        return {
            "method": "holt_winters",
            "historical": [],
            "forecast": [],
            "error": err or "No historical data found",
        }

    # Aggregate historical to daily totals
    daily_totals = defaultdict(lambda: {"offered": 0, "aht_sum": 0, "count": 0})
    for row in historical:
        d = row["date"]
        daily_totals[d]["offered"] += row["offered"]
        daily_totals[d]["aht_sum"] += row["offered"] * row["aht"]
        daily_totals[d]["count"] += 1

    # Sort by date to get an ordered series
    sorted_dates = sorted(daily_totals.keys())
    if len(sorted_dates) < 14:
        return {
            "method": "holt_winters",
            "historical": historical,
            "forecast": [],
            "error": "Need at least 14 days of history for Holt-Winters",
        }

    daily_offered = [daily_totals[d]["offered"] for d in sorted_dates]
    daily_aht = [
        daily_totals[d]["aht_sum"] / daily_totals[d]["offered"]
        if daily_totals[d]["offered"] > 0 else 0
        for d in sorted_dates
    ]

    # Auto-tune Holt-Winters parameters via holdout grid search
    alpha, beta, gamma = _auto_tune_holt_winters(daily_offered, season_length=7)

    # Run Holt-Winters on daily offered volumes with tuned params
    hw_offered = _holt_winters_forecast(daily_offered, season_length=7,
                                         forecast_steps=forecast_days,
                                         alpha=alpha, beta=beta, gamma=gamma)
    hw_aht = _holt_winters_forecast(daily_aht, season_length=7,
                                     forecast_steps=forecast_days,
                                     alpha=alpha, beta=beta, gamma=gamma)

    # Build intraday distribution shape by DOW
    # (average fraction of daily volume in each time slot)
    dow_shape = defaultdict(lambda: defaultdict(list))  # dow -> time -> [fractions]
    for row in historical:
        try:
            d = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
            dow = d.weekday()
            day_total = daily_totals[row["date"]]["offered"]
            if day_total > 0:
                dow_shape[dow][row["time"]].append(row["offered"] / day_total)
        except Exception:
            continue

    avg_shape = {}  # (dow, time) -> fraction
    all_times = set()
    for dow in range(7):
        for time_str, fracs in dow_shape[dow].items():
            avg_shape[(dow, time_str)] = sum(fracs) / len(fracs)
            all_times.add(time_str)

    # Look up LOB operating hours
    lob_setting, _pu = _get_lob_setting(lob)

    # Distribute daily forecasts across time slots
    forecast = []
    for d_offset in range(forecast_days):
        fc_date = today + datetime.timedelta(days=d_offset)
        date_str = fc_date.strftime("%Y-%m-%d")
        dow = fc_date.weekday()

        day_offered = hw_offered[d_offset]
        day_aht = hw_aht[d_offset]

        day_rows = []
        # Get shape for this DOW, normalise
        shape_for_day = {t: avg_shape.get((dow, t), 0) for t in all_times}
        shape_total = sum(shape_for_day.values())

        for time_str in sorted(all_times):
            frac = shape_for_day[time_str] / shape_total if shape_total > 0 else 1.0 / max(1, len(all_times))
            day_rows.append({
                "date": date_str,
                "time": time_str,
                "offered": round(day_offered * frac, 2),
                "aht": round(day_aht, 1),
            })

        day_rows = _fill_operating_hours(day_rows, lob_setting, fc_date, planning_unit=_pu)
        forecast.extend(day_rows)

    return {
        "method": "holt_winters",
        "historical_days_used": len(sorted_dates),
        "historical": historical,
        "forecast": forecast,
    }


# ═══════════════════════════════════════════════════════════════
# FACEBOOK PROPHET
# ═══════════════════════════════════════════════════════════════

def generate_forecast_prophet(lob, historical_days=90, forecast_days=7,
                               sheet=None):
    """
    Generate a forecast using Facebook Prophet.

    Prophet handles holidays natively (via a holiday dataframe from
    SpecialDay), multiple seasonalities, and trend changepoints.
    Runs on daily totals then distributes across intraday intervals
    using DOW-based shape (same as Holt-Winters).
    """
    try:
        from prophet import Prophet
    except ImportError:
        return {
            "method": "prophet",
            "historical": [],
            "forecast": [],
            "error": "Prophet package not installed. Run: pip install prophet",
        }

    today = datetime.date.today()
    hist_start = today - datetime.timedelta(days=historical_days)
    hist_end = today - datetime.timedelta(days=1)

    historical, err = get_historical_actuals(lob, hist_start, hist_end)
    if not historical:
        historical, err = get_forecast_data(lob, hist_start, hist_end, sheet)
    if err or not historical:
        return {
            "method": "prophet",
            "historical": [],
            "forecast": [],
            "error": err or "No historical data found",
        }

    # Aggregate to daily totals
    daily_totals = defaultdict(lambda: {"offered": 0, "aht_sum": 0, "count": 0})
    for row in historical:
        d = row["date"]
        daily_totals[d]["offered"] += row["offered"]
        daily_totals[d]["aht_sum"] += row["offered"] * row["aht"]
        daily_totals[d]["count"] += 1

    sorted_dates = sorted(daily_totals.keys())
    if len(sorted_dates) < 14:
        return {
            "method": "prophet",
            "historical": historical,
            "forecast": [],
            "error": "Need at least 14 days of history for Prophet",
        }

    # Build Prophet dataframe (ds, y)
    import pandas as pd
    df = pd.DataFrame([
        {"ds": d, "y": daily_totals[d]["offered"]}
        for d in sorted_dates
    ])
    df["ds"] = pd.to_datetime(df["ds"])

    # Build AHT series for separate forecast
    df_aht = pd.DataFrame([
        {"ds": d, "y": daily_totals[d]["aht_sum"] / daily_totals[d]["offered"]
         if daily_totals[d]["offered"] > 0 else 0}
        for d in sorted_dates
    ])
    df_aht["ds"] = pd.to_datetime(df_aht["ds"])

    # Build holiday dataframe from SpecialDay
    holidays_df = None
    try:
        hol_start = hist_start
        hol_end = today + datetime.timedelta(days=forecast_days)
        holiday_dates = _get_holidays_in_range(hol_start, hol_end)
        if holiday_dates:
            holidays_df = pd.DataFrame([
                {"holiday": "special_day", "ds": pd.Timestamp(d)}
                for d in sorted(holiday_dates)
            ])
    except Exception:
        pass

    # Fit Prophet — offered volume
    try:
        import logging as _logging
        _logging.getLogger("prophet").setLevel(_logging.WARNING)
        _logging.getLogger("cmdstanpy").setLevel(_logging.WARNING)

        model = Prophet(
            yearly_seasonality=len(sorted_dates) >= 60,
            weekly_seasonality=True,
            daily_seasonality=False,
            holidays=holidays_df,
            changepoint_prior_scale=0.05,
        )
        model.fit(df)

        future = model.make_future_dataframe(periods=forecast_days)
        pred = model.predict(future)

        # AHT model
        model_aht = Prophet(
            yearly_seasonality=False,
            weekly_seasonality=True,
            daily_seasonality=False,
            changepoint_prior_scale=0.1,
        )
        model_aht.fit(df_aht)
        pred_aht = model_aht.predict(future)

    except Exception as e:
        return {
            "method": "prophet",
            "historical": historical,
            "forecast": [],
            "error": f"Prophet fitting failed: {e}",
        }

    # Extract forecast values for future dates
    fc_offered = {}
    fc_aht = {}
    for _, row in pred.iterrows():
        d_str = row["ds"].strftime("%Y-%m-%d")
        if d_str >= today.strftime("%Y-%m-%d"):
            fc_offered[d_str] = max(0, float(row["yhat"]))
    for _, row in pred_aht.iterrows():
        d_str = row["ds"].strftime("%Y-%m-%d")
        if d_str >= today.strftime("%Y-%m-%d"):
            fc_aht[d_str] = max(0, float(row["yhat"]))

    # Build intraday distribution shape by DOW (same as Holt-Winters)
    dow_shape = defaultdict(lambda: defaultdict(list))
    for row in historical:
        try:
            d = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
            dow = d.weekday()
            day_total = daily_totals[row["date"]]["offered"]
            if day_total > 0:
                dow_shape[dow][row["time"]].append(row["offered"] / day_total)
        except Exception:
            continue

    avg_shape = {}
    all_times = set()
    for dow in range(7):
        for time_str, fracs in dow_shape[dow].items():
            avg_shape[(dow, time_str)] = sum(fracs) / len(fracs)
            all_times.add(time_str)

    lob_setting, _pu = _get_lob_setting(lob)

    # Distribute daily forecasts across time slots
    forecast = []
    for d_offset in range(forecast_days):
        fc_date = today + datetime.timedelta(days=d_offset)
        date_str = fc_date.strftime("%Y-%m-%d")
        dow = fc_date.weekday()

        day_offered = fc_offered.get(date_str, 0)
        day_aht = fc_aht.get(date_str, 0)

        day_rows = []
        shape_for_day = {t: avg_shape.get((dow, t), 0) for t in all_times}
        shape_total = sum(shape_for_day.values())

        for time_str in sorted(all_times):
            frac = shape_for_day[time_str] / shape_total if shape_total > 0 else 1.0 / max(1, len(all_times))
            day_rows.append({
                "date": date_str,
                "time": time_str,
                "offered": round(day_offered * frac, 2),
                "aht": round(day_aht, 1),
            })

        day_rows = _fill_operating_hours(day_rows, lob_setting, fc_date, planning_unit=_pu)
        forecast.extend(day_rows)

    return {
        "method": "prophet",
        "historical_days_used": len(sorted_dates),
        "historical": historical,
        "forecast": forecast,
    }


# ═══════════════════════════════════════════════════════════════
# SARIMA (Seasonal ARIMA)
# ═══════════════════════════════════════════════════════════════

def generate_forecast_sarima(lob, historical_days=90, forecast_days=7,
                              sheet=None):
    """
    Generate a forecast using SARIMA (Seasonal ARIMA).

    Uses order (1,1,1) x (1,1,1,7) for weekly seasonality on daily totals,
    then distributes across intraday intervals using DOW-based shape.
    """
    try:
        from statsmodels.tsa.statespace.sarimax import SARIMAX
    except ImportError:
        return {
            "method": "sarima",
            "historical": [],
            "forecast": [],
            "error": "statsmodels not installed. Run: pip install statsmodels",
        }

    today = datetime.date.today()
    hist_start = today - datetime.timedelta(days=historical_days)
    hist_end = today - datetime.timedelta(days=1)

    historical, err = get_historical_actuals(lob, hist_start, hist_end)
    if not historical:
        historical, err = get_forecast_data(lob, hist_start, hist_end, sheet)
    if err or not historical:
        return {
            "method": "sarima",
            "historical": [],
            "forecast": [],
            "error": err or "No historical data found",
        }

    # Aggregate to daily totals
    daily_totals = defaultdict(lambda: {"offered": 0, "aht_sum": 0, "count": 0})
    for row in historical:
        d = row["date"]
        daily_totals[d]["offered"] += row["offered"]
        daily_totals[d]["aht_sum"] += row["offered"] * row["aht"]
        daily_totals[d]["count"] += 1

    sorted_dates = sorted(daily_totals.keys())
    if len(sorted_dates) < 21:
        return {
            "method": "sarima",
            "historical": historical,
            "forecast": [],
            "error": "Need at least 21 days of history for SARIMA (3 full weeks)",
        }

    import pandas as pd
    import numpy as np

    daily_offered = [daily_totals[d]["offered"] for d in sorted_dates]
    daily_aht = [
        daily_totals[d]["aht_sum"] / daily_totals[d]["offered"]
        if daily_totals[d]["offered"] > 0 else 0
        for d in sorted_dates
    ]

    # Fit SARIMA on offered volumes
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            model = SARIMAX(
                daily_offered,
                order=(1, 1, 1),
                seasonal_order=(1, 1, 1, 7),
                enforce_stationarity=False,
                enforce_invertibility=False,
            )
            fit = model.fit(disp=False, maxiter=200)
            fc_offered = fit.forecast(steps=forecast_days)
            fc_offered = [max(0, float(v)) for v in fc_offered]

            # AHT model — simpler, no seasonal differencing
            model_aht = SARIMAX(
                daily_aht,
                order=(1, 0, 1),
                seasonal_order=(0, 0, 0, 0),
                enforce_stationarity=False,
                enforce_invertibility=False,
            )
            fit_aht = model_aht.fit(disp=False, maxiter=100)
            fc_aht_vals = fit_aht.forecast(steps=forecast_days)
            fc_aht_vals = [max(0, float(v)) for v in fc_aht_vals]

    except Exception as e:
        return {
            "method": "sarima",
            "historical": historical,
            "forecast": [],
            "error": f"SARIMA fitting failed: {e}",
        }

    # Build intraday distribution shape by DOW
    dow_shape = defaultdict(lambda: defaultdict(list))
    for row in historical:
        try:
            d = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
            dow = d.weekday()
            day_total = daily_totals[row["date"]]["offered"]
            if day_total > 0:
                dow_shape[dow][row["time"]].append(row["offered"] / day_total)
        except Exception:
            continue

    avg_shape = {}
    all_times = set()
    for dow in range(7):
        for time_str, fracs in dow_shape[dow].items():
            avg_shape[(dow, time_str)] = sum(fracs) / len(fracs)
            all_times.add(time_str)

    lob_setting, _pu = _get_lob_setting(lob)

    # Distribute daily forecasts across time slots
    forecast = []
    for d_offset in range(forecast_days):
        fc_date = today + datetime.timedelta(days=d_offset)
        date_str = fc_date.strftime("%Y-%m-%d")
        dow = fc_date.weekday()

        day_offered = fc_offered[d_offset]
        day_aht = fc_aht_vals[d_offset]

        day_rows = []
        shape_for_day = {t: avg_shape.get((dow, t), 0) for t in all_times}
        shape_total = sum(shape_for_day.values())

        for time_str in sorted(all_times):
            frac = shape_for_day[time_str] / shape_total if shape_total > 0 else 1.0 / max(1, len(all_times))
            day_rows.append({
                "date": date_str,
                "time": time_str,
                "offered": round(day_offered * frac, 2),
                "aht": round(day_aht, 1),
            })

        day_rows = _fill_operating_hours(day_rows, lob_setting, fc_date, planning_unit=_pu)
        forecast.extend(day_rows)

    return {
        "method": "sarima",
        "historical_days_used": len(sorted_dates),
        "historical": historical,
        "forecast": forecast,
    }


# ═══════════════════════════════════════════════════════════════
# ENSEMBLE BLENDING
# ═══════════════════════════════════════════════════════════════

def generate_forecast_ensemble(lob, historical_days=90, forecast_days=7,
                                sheet=None):
    """
    Generate an ensemble forecast by blending multiple methods weighted
    by their recent accuracy (inverse MAPE).

    Uses a 7-day holdout to compute weights, then generates full forecasts
    from each method and blends them.
    """
    holdout_days = 7
    train_days = historical_days - holdout_days

    # Methods to blend (excluding ensemble itself to avoid recursion)
    method_fns = {
        "weighted_trend": lambda d: generate_forecast_weighted(lob, d, forecast_days, sheet),
        "holt_winters": lambda d: generate_forecast_holt_winters(lob, d, forecast_days, sheet),
        "moving_average": lambda d: generate_forecast_moving_avg(lob, d, forecast_days, 7, sheet),
    }

    # Try to add ML
    try:
        from app.forecasting.ml_engine import generate_forecast_ml
        method_fns["ml_gradient_boosting"] = lambda d: generate_forecast_ml(lob, d, forecast_days, sheet)
    except ImportError:
        pass

    # Try to add Prophet
    try:
        from prophet import Prophet as _P
        method_fns["prophet"] = lambda d: generate_forecast_prophet(lob, d, forecast_days, sheet)
    except ImportError:
        pass

    # Try to add SARIMA
    try:
        from statsmodels.tsa.statespace.sarimax import SARIMAX as _S
        method_fns["sarima"] = lambda d: generate_forecast_sarima(lob, d, forecast_days, sheet)
    except ImportError:
        pass

    # Compute weights from holdout accuracy
    weights = {}
    if train_days >= 14:
        today = datetime.date.today()
        holdout_start = today - datetime.timedelta(days=holdout_days)
        holdout_end = today - datetime.timedelta(days=1)

        actual_data, _ = get_historical_actuals(lob, holdout_start, holdout_end)
        if not actual_data:
            actual_data, _ = get_forecast_data(lob, holdout_start, holdout_end, sheet)

        if actual_data:
            # Build interval-level actuals: (date, time) -> offered
            actual_intervals = {}
            for row in actual_data:
                actual_intervals[(row["date"], row["time"])] = row["offered"]

            for name, fn in method_fns.items():
                try:
                    result = fn(train_days)
                    fc = result.get("forecast", [])
                    if not fc:
                        continue
                    # Compare at interval level
                    actual_vals = []
                    predicted_vals = []
                    for row in fc:
                        key = (row["date"], row["time"])
                        if key in actual_intervals:
                            actual_vals.append(actual_intervals[key])
                            predicted_vals.append(row["offered"])
                    if not actual_vals:
                        continue
                    mape = _mape(actual_vals, predicted_vals)
                    if mape < float('inf') and mape > 0:
                        weights[name] = 1.0 / mape  # Inverse MAPE = weight
                except Exception as e:
                    log.warning(f"Ensemble holdout for {name} failed: {e}")

    # If no weights computed, use equal weights
    if not weights:
        weights = {name: 1.0 for name in method_fns}

    # Normalize weights
    total_w = sum(weights.values())
    if total_w > 0:
        weights = {k: v / total_w for k, v in weights.items()}

    # Generate full forecasts from each method and blend
    all_forecasts = {}
    historical_out = []
    for name in weights:
        try:
            result = method_fns[name](historical_days)
            fc = result.get("forecast", [])
            if fc:
                all_forecasts[name] = fc
            if not historical_out and result.get("historical"):
                historical_out = result["historical"]
        except Exception as e:
            log.warning(f"Ensemble generation for {name} failed: {e}")

    if not all_forecasts:
        return {
            "method": "ensemble",
            "historical": [],
            "forecast": [],
            "error": "No methods produced forecasts for ensemble",
        }

    # Recalculate weights for only the methods that succeeded
    active_weights = {k: weights.get(k, 0) for k in all_forecasts}
    total_w = sum(active_weights.values())
    if total_w > 0:
        active_weights = {k: v / total_w for k, v in active_weights.items()}
    else:
        active_weights = {k: 1.0 / len(all_forecasts) for k in all_forecasts}

    # Build blended forecast — index by (date, time)
    blended = defaultdict(lambda: {"offered": 0, "aht": 0})
    for name, fc in all_forecasts.items():
        w = active_weights[name]
        for row in fc:
            key = (row["date"], row["time"])
            blended[key]["offered"] += w * row["offered"]
            blended[key]["aht"] += w * row["aht"]

    forecast = []
    for (date_str, time_str), vals in sorted(blended.items()):
        forecast.append({
            "date": date_str,
            "time": time_str,
            "offered": round(vals["offered"], 2),
            "aht": round(vals["aht"], 1),
        })

    return {
        "method": "ensemble",
        "historical_days_used": historical_days,
        "weights": {k: round(v, 3) for k, v in active_weights.items()},
        "historical": historical_out,
        "forecast": forecast,
    }


# ═══════════════════════════════════════════════════════════════
# AUTO-TUNED HOLT-WINTERS
# ═══════════════════════════════════════════════════════════════

def _auto_tune_holt_winters(series, season_length=7):
    """
    Grid search for best Holt-Winters parameters using a holdout of the
    last `season_length` observations.

    Returns (alpha, beta, gamma) with the lowest MAPE on the holdout.
    """
    if len(series) < season_length * 3:
        return 0.3, 0.05, 0.15  # Default if not enough data

    train = series[:-season_length]
    holdout = series[-season_length:]

    best_params = (0.3, 0.05, 0.15)
    best_mape = float('inf')

    # Coarse grid search
    for alpha in [0.1, 0.2, 0.3, 0.4, 0.5]:
        for beta in [0.01, 0.05, 0.1, 0.15]:
            for gamma in [0.05, 0.1, 0.15, 0.2, 0.3]:
                try:
                    pred = _holt_winters_forecast(
                        train, season_length=season_length,
                        forecast_steps=season_length,
                        alpha=alpha, beta=beta, gamma=gamma,
                    )
                    mape = _mape(holdout, pred)
                    if mape < best_mape:
                        best_mape = mape
                        best_params = (alpha, beta, gamma)
                except Exception:
                    continue

    return best_params


# ═══════════════════════════════════════════════════════════════
# HOLIDAY / SPECIAL DAY ADJUSTMENTS
# ═══════════════════════════════════════════════════════════════

def _get_holidays_in_range(start_date, end_date, planning_unit_name=None):
    """Return set of date strings that are holidays.

    Primary source: SpecialDay table (day_type='holiday' or 'half_day').
    Falls back to legacy PlanningCalendar → Holiday table chain for
    backward compatibility during migration.
    """
    try:
        # ── Primary: SpecialDay table ──
        from app.models import SpecialDay
        query = SpecialDay.query.filter(
            SpecialDay.date >= start_date,
            SpecialDay.date <= end_date,
        )
        all_special = query.all()
        if all_special:
            result = set()
            for sd in all_special:
                if sd.applies_to_all:
                    result.add(sd.date.isoformat() if hasattr(sd.date, 'isoformat') else str(sd.date))
                elif planning_unit_name:
                    from app.models import PlanningUnit
                    pu = _org_pu().filter_by(name=planning_unit_name).first()
                    if pu and pu in sd.planning_units:
                        result.add(sd.date.isoformat() if hasattr(sd.date, 'isoformat') else str(sd.date))
            if result:
                return result

        # ── Fallback: legacy PlanningCalendar system ──
        if planning_unit_name:
            from app.models import PlanningUnit, CalendarEntry, DayType
            pu = _org_pu().filter_by(name=planning_unit_name).first()
            if pu and pu.calendar_id:
                entries = (
                    CalendarEntry.query
                    .join(DayType)
                    .filter(
                        CalendarEntry.calendar_id == pu.calendar_id,
                        CalendarEntry.date >= start_date,
                        CalendarEntry.date <= end_date,
                        DayType.is_holiday.is_(True),
                    )
                    .all()
                )
                return {e.date.isoformat() if hasattr(e.date, 'isoformat') else str(e.date)
                        for e in entries}

        # ── Fallback: legacy Holiday table ──
        from app.models import Holiday
        holidays = Holiday.query.filter(
            Holiday.date >= start_date,
            Holiday.date <= end_date,
        ).all()
        return {h.date.isoformat() if hasattr(h.date, 'isoformat') else str(h.date)
                for h in holidays}
    except Exception:
        return set()


def _compute_holiday_factor(historical, holidays_set):
    """
    Compute the average ratio of holiday volume to same-DOW non-holiday volume.

    Returns a multiplier (e.g. 0.6 means holidays have 60% of normal volume).
    Returns 1.0 if insufficient data.
    """
    if not holidays_set:
        return 1.0

    daily = defaultdict(lambda: {"offered": 0})
    for row in historical:
        daily[row["date"]]["offered"] += row["offered"]

    # Split into holiday vs non-holiday by DOW
    dow_non_holiday = defaultdict(list)
    holiday_volumes = []

    for date_str, data in daily.items():
        try:
            d = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
            dow = d.weekday()
        except Exception:
            continue

        if date_str in holidays_set:
            holiday_volumes.append(data["offered"])
        else:
            dow_non_holiday[dow].append(data["offered"])

    if not holiday_volumes:
        return 1.0

    avg_holiday = sum(holiday_volumes) / len(holiday_volumes)

    # Average of all non-holiday daily volumes
    all_non_holiday = []
    for volumes in dow_non_holiday.values():
        all_non_holiday.extend(volumes)
    if not all_non_holiday:
        return 1.0

    avg_normal = sum(all_non_holiday) / len(all_non_holiday)
    if avg_normal == 0:
        return 1.0

    return avg_holiday / avg_normal


def apply_holiday_adjustments(forecast, historical=None, planning_unit_name=None):
    """
    Adjust forecast intervals for known holidays.

    If historical data is provided, computes a data-driven holiday factor.
    Otherwise uses a default 0.5 factor (50% of normal volume).
    When planning_unit_name is given, uses the unit's PlanningCalendar
    (if assigned) instead of the legacy Holiday table.
    """
    if not forecast:
        return forecast

    # Get date range of forecast
    dates = [row["date"] for row in forecast]
    try:
        start = datetime.datetime.strptime(min(dates), "%Y-%m-%d").date()
        end = datetime.datetime.strptime(max(dates), "%Y-%m-%d").date()
    except Exception:
        return forecast

    holidays_set = _get_holidays_in_range(start, end, planning_unit_name=planning_unit_name)
    if not holidays_set:
        return forecast

    # Try to get per-date volume factors from SpecialDay table.
    # Only treat a volume_factor as an explicit user override when it is
    # greater than 0.  A value of 0.0 (the default for holidays) means
    # "use historical data" — many operations are open 365 days and still
    # receive volume on stat holidays.
    volume_factor_overrides = {}
    try:
        from app.models import SpecialDay
        specials = SpecialDay.query.filter(
            SpecialDay.date >= start,
            SpecialDay.date <= end,
        ).all()
        for sd in specials:
            ds = sd.date.isoformat()
            if ds in holidays_set and sd.volume_factor is not None and sd.volume_factor > 0:
                volume_factor_overrides[ds] = sd.volume_factor
    except Exception:
        pass

    # Compute a data-driven factor from historical holiday vs non-holiday volume.
    # This is the primary signal — if historical data shows volume on holidays
    # (e.g. Christmas Day calls), the forecast should reflect that.
    if historical:
        hist_dates = [r["date"] for r in historical]
        try:
            hist_start = datetime.datetime.strptime(min(hist_dates), "%Y-%m-%d").date()
            hist_end = datetime.datetime.strptime(max(hist_dates), "%Y-%m-%d").date()
        except Exception:
            hist_start = start - datetime.timedelta(days=90)
            hist_end = start - datetime.timedelta(days=1)
        hist_holidays = _get_holidays_in_range(hist_start, hist_end, planning_unit_name=planning_unit_name)
        historical_factor = _compute_holiday_factor(historical, hist_holidays)
    else:
        historical_factor = 0.5  # default: holidays get ~50% of normal volume

    # Apply factor to forecast intervals on holiday dates.
    # Priority: explicit user override (volume_factor > 0) → historical factor.
    adjusted = []
    for row in forecast:
        if row["date"] in holidays_set:
            row = dict(row)
            factor = volume_factor_overrides.get(row["date"], historical_factor)
            row["offered"] = round(row["offered"] * factor, 2)
            row["is_holiday"] = True
        adjusted.append(row)

    return adjusted


# ═══════════════════════════════════════════════════════════════
# AUTO-METHOD SELECTION
# ═══════════════════════════════════════════════════════════════

def _mape(actual, predicted):
    """Mean Absolute Percentage Error."""
    if not actual or not predicted or len(actual) != len(predicted):
        return float('inf')

    errors = []
    for a, p in zip(actual, predicted):
        if a > 0:
            errors.append(abs(a - p) / a)

    return (sum(errors) / len(errors) * 100) if errors else float('inf')


def auto_select_method(lob, historical_days=90, sheet=None):
    """
    Try all forecast methods on a holdout set and return the method
    with the lowest MAPE.

    Uses the last 7 days of historical data as the holdout set and
    trains on everything before that.

    Returns: {best_method, results: {method: mape, ...}}
    """
    holdout_days = 7
    train_days = historical_days - holdout_days

    if train_days < 14:
        return {"best_method": "weighted_trend",
                "results": {"note": "Not enough history for auto-select"}}

    today = datetime.date.today()
    holdout_start = today - datetime.timedelta(days=holdout_days)
    holdout_end = today - datetime.timedelta(days=1)

    # Get holdout actuals — use real actuals (IntervalActual), not stored forecasts
    actual_data, err = get_historical_actuals(lob, holdout_start, holdout_end)
    if not actual_data:
        # Fall back to forecast data if no actuals available
        actual_data, err = get_forecast_data(lob, holdout_start, holdout_end, sheet)
    if err or not actual_data:
        return {"best_method": "weighted_trend",
                "results": {"note": f"No holdout data: {err}"}}

    # Build interval-level actuals lookup: (date, time) -> offered
    actual_intervals = {}
    for row in actual_data:
        actual_intervals[(row["date"], row["time"])] = row["offered"]

    if not actual_intervals:
        return {"best_method": "weighted_trend",
                "results": {"note": "No interval-level holdout data"}}

    methods = {
        "moving_average": lambda: generate_forecast_moving_avg(
            lob, train_days, holdout_days, 7, sheet),
        "weighted_trend": lambda: generate_forecast_weighted(
            lob, train_days, holdout_days, sheet),
        "holt_winters": lambda: generate_forecast_holt_winters(
            lob, train_days, holdout_days, sheet),
    }
    # Include ML method if actuals data exists
    try:
        from app.forecasting.ml_engine import generate_forecast_ml
        methods["ml_gradient_boosting"] = lambda: generate_forecast_ml(
            lob, train_days, holdout_days, sheet)
    except ImportError:
        pass

    # Include Prophet if available
    try:
        from prophet import Prophet as _P
        methods["prophet"] = lambda: generate_forecast_prophet(
            lob, train_days, holdout_days, sheet)
    except ImportError:
        pass

    # Include SARIMA if available
    try:
        from statsmodels.tsa.statespace.sarimax import SARIMAX as _S
        methods["sarima"] = lambda: generate_forecast_sarima(
            lob, train_days, holdout_days, sheet)
    except ImportError:
        pass

    results = {}
    for method_name, gen_fn in methods.items():
        try:
            result = gen_fn()
            fc = result.get("forecast", [])
            if not fc:
                results[method_name] = float('inf')
                continue

            # Compare at interval level: match each (date, time) pair
            actual_vals = []
            predicted_vals = []
            for row in fc:
                key = (row["date"], row["time"])
                if key in actual_intervals:
                    actual_vals.append(actual_intervals[key])
                    predicted_vals.append(row["offered"])

            results[method_name] = round(_mape(actual_vals, predicted_vals), 2)
        except Exception as e:
            log.warning(f"Auto-select {method_name} failed: {e}")
            results[method_name] = float('inf')

    best = min(results, key=results.get) if results else "weighted_trend"

    return {
        "best_method": best,
        "results": results,
    }


# ═══════════════════════════════════════════════════════════════
# ERLANG C
# ═══════════════════════════════════════════════════════════════

def _erlang_c(agents, traffic_intensity):
    """
    Compute Erlang C probability — the probability a call waits.
    agents (N): number of agents (integer >= 1)
    traffic_intensity (A): offered load in Erlangs = (volume * AHT) / interval_seconds
    Returns P(wait) between 0 and 1.
    """
    N = int(agents)
    A = float(traffic_intensity)

    if N <= 0 or A <= 0:
        return 0.0
    if A >= N:
        return 1.0  # overloaded

    # Compute Erlang C using the iterative method for numerical stability
    # P(wait) = (A^N / N!) * (N / (N - A)) / (sum_{k=0}^{N-1} A^k/k! + A^N/N! * N/(N-A))

    # Build A^k / k! iteratively
    powers = [1.0]  # A^0 / 0! = 1
    for k in range(1, N + 1):
        powers.append(powers[-1] * A / k)

    sum_terms = sum(powers[:-1])  # sum_{k=0}^{N-1}
    last_term = powers[N] * N / (N - A)

    ec = last_term / (sum_terms + last_term)
    return min(max(ec, 0.0), 1.0)


def _service_level(agents, traffic_intensity, target_asa, aht):
    """
    Compute service level: P(answer within target_asa seconds).
    SL = 1 - Ec * exp(-(N - A) * target_asa / AHT)
    """
    N = int(agents)
    A = float(traffic_intensity)
    if N <= 0 or aht <= 0:
        return 0.0
    if A >= N:
        return 0.0

    ec = _erlang_c(N, A)
    sl = 1.0 - ec * math.exp(-(N - A) * target_asa / aht)
    return min(max(sl, 0.0), 1.0)


def erlang_c_staffing(offered, aht, interval_seconds=1800,
                       service_level_target=None, target_asa=None,
                       shrinkage=None, occupancy=None):
    """
    Calculate required agents using Erlang C.

    Parameters:
        offered: number of contacts offered in the interval
        aht: average handle time in seconds
        interval_seconds: length of the interval in seconds (default 1800 = 30 min)
        service_level_target: target SL (default 0.80 = 80%)
        target_asa: target average speed of answer in seconds (default 30)
        shrinkage: shrinkage factor (default 0.30)
        occupancy: max occupancy (not used in base Erlang C but reported)

    Returns dict with: agents_raw, agents_with_shrinkage, service_level,
                        erlang_c_prob, traffic_intensity, occupancy
    """
    if service_level_target is None:
        service_level_target = DEFAULT_SERVICE_LEVEL_TARGET
    if target_asa is None:
        target_asa = DEFAULT_TARGET_ASA
    if shrinkage is None:
        shrinkage = DEFAULT_SHRINKAGE
    if occupancy is None:
        occupancy = DEFAULT_OCCUPANCY

    # Validate inputs
    if shrinkage < 0:
        shrinkage = 0
    elif shrinkage >= 1.0:
        shrinkage = 0.99
    if service_level_target <= 0 or service_level_target > 1.0:
        service_level_target = 0.80
    if target_asa <= 0:
        target_asa = 20
    if aht <= 0:
        return {"agents_raw": 0, "agents_with_shrinkage": 0, "service_level": 0,
                "erlang_c_prob": 0, "traffic_intensity": 0, "occupancy": 0}
    if offered <= 0:
        return {"agents_raw": 0, "agents_with_shrinkage": 0, "service_level": 1.0,
                "erlang_c_prob": 0, "traffic_intensity": 0, "occupancy": 0}

    # Traffic intensity (Erlangs)
    traffic = (offered * aht) / interval_seconds

    # Find minimum agents to meet SL target
    agents = max(1, math.ceil(traffic))  # start at traffic intensity
    max_agents = agents + 500  # safety cap

    while agents < max_agents:
        sl = _service_level(agents, traffic, target_asa, aht)
        if sl >= service_level_target:
            break
        agents += 1

    actual_occupancy = traffic / agents if agents > 0 else 0
    sl_achieved = _service_level(agents, traffic, target_asa, aht)
    ec_prob = _erlang_c(agents, traffic)

    # Apply shrinkage
    agents_shrinkage = math.ceil(agents / (1.0 - shrinkage)) if shrinkage < 1.0 else agents

    return {
        "agents_raw": agents,
        "agents_with_shrinkage": agents_shrinkage,
        "service_level": round(sl_achieved, 4),
        "erlang_c_prob": round(ec_prob, 4),
        "traffic_intensity": round(traffic, 2),
        "occupancy": round(actual_occupancy, 4),
    }


def compute_requirements_from_forecast(forecast_intervals,
                                        service_level_target=None,
                                        target_asa=None,
                                        shrinkage=None):
    """
    Run Erlang C on every interval in a forecast to produce staffing requirements.

    Input: list of {date, time, offered, aht}
    Returns: list of {date, time, offered, aht, agents_required, agents_with_shrinkage,
                       service_level, traffic_intensity}
    """
    results = []
    for row in forecast_intervals:
        ec = erlang_c_staffing(
            offered=row["offered"],
            aht=row["aht"],
            service_level_target=service_level_target,
            target_asa=target_asa,
            shrinkage=shrinkage,
        )
        results.append({
            **row,
            "agents_required": ec["agents_raw"],
            "agents_with_shrinkage": ec["agents_with_shrinkage"],
            "service_level": ec["service_level"],
            "traffic_intensity": ec["traffic_intensity"],
            "occupancy": ec["occupancy"],
        })
    return results


# ═══════════════════════════════════════════════════════════════
# WHAT-IF SCENARIOS
# ═══════════════════════════════════════════════════════════════

def apply_what_if(forecast_intervals, volume_pct=0, aht_pct=0,
                   service_level_target=None, target_asa=None,
                   shrinkage=None):
    """
    Apply what-if adjustments to forecast data and recompute Erlang C.

    volume_pct: percentage change to offered volume (e.g. +10 = 10% increase)
    aht_pct: percentage change to AHT (e.g. -5 = 5% decrease)

    Returns same shape as compute_requirements_from_forecast.
    """
    vol_mult = 1.0 + (volume_pct / 100.0)
    aht_mult = 1.0 + (aht_pct / 100.0)

    adjusted = []
    for row in forecast_intervals:
        adjusted.append({
            **row,
            "offered": round(row["offered"] * vol_mult, 2),
            "aht": round(row["aht"] * aht_mult, 1),
        })

    return compute_requirements_from_forecast(
        adjusted,
        service_level_target=service_level_target,
        target_asa=target_asa,
        shrinkage=shrinkage,
    )


# ═══════════════════════════════════════════════════════════════
# ACCURACY TRACKING
# ═══════════════════════════════════════════════════════════════

def compute_accuracy(lob, start_date, end_date, sheet=None):
    """
    Compare forecast call volume against actual call volume for accuracy.

    Matches intervals by date + time between FORECAST and ACTUALS (IntervalActual).
    Returns {
        intervals: [{date, time, forecast_offered, actual_offered, variance_pct}],
        summary: {mape, wmape, bias, total_intervals, matched_intervals}
    }
    """
    forecast, f_err = get_forecast_data(lob, start_date, end_date, sheet)

    if f_err:
        return {
            "intervals": [],
            "summary": {"mape": 0, "wmape": 0, "bias": 0,
                        "total_intervals": 0, "matched_intervals": 0},
            "error": f_err,
        }

    # Get actual call volume from IntervalActual (same units as forecast: call count)
    actual_map = {}
    try:
        import os
        if os.environ.get("DATA_SOURCE", "").strip().lower() == "postgres":
            from app.models import IntervalActual, PlanningUnit
            from app.data_source import normalize_lob
            from sqlalchemy import func as sa_func
            lob_stripped = str(lob).strip()
            unit = _org_pu().filter_by(name=lob_stripped).first()
            if not unit:
                normalized = normalize_lob(lob_stripped)
                unit = _org_pu().filter_by(name=normalized).first()
            if unit:
                start_str = start_date.strftime("%Y-%m-%d")
                end_str = end_date.strftime("%Y-%m-%d")
                rows = IntervalActual.query.filter(
                    IntervalActual.planning_unit_id == unit.id,
                    sa_func.date(IntervalActual.timestamp) >= start_str,
                    sa_func.date(IntervalActual.timestamp) <= end_str,
                ).all()
                for r in rows:
                    ts = r.timestamp
                    key = (ts.strftime("%Y-%m-%d"), ts.strftime("%H:%M"))
                    # Aggregate across routes for the same interval
                    if key in actual_map:
                        actual_map[key] += (r.offered or 0)
                    else:
                        actual_map[key] = (r.offered or 0)
    except Exception as e:
        log.warning(f"Could not load actuals for accuracy: {e}")

    # If no actuals found, return empty accuracy rather than comparing
    # forecast volume against agents_required (different units)
    if not actual_map:
        return {
            "intervals": [],
            "mape": None,
            "wmape": None,
            "bias": None,
            "warning": "No actual data available for accuracy calculation",
        }

    intervals = []
    abs_errors = []
    weighted_errors = []
    biases = []

    for fc in forecast:
        key = (fc["date"], fc["time"])
        if key not in actual_map:
            continue

        actual = actual_map[key]
        forecast_val = fc["offered"]

        if actual > 0:
            variance_pct = round(((forecast_val - actual) / actual) * 100, 1)
            abs_pct = abs(variance_pct)
        elif forecast_val > 0:
            variance_pct = 100.0
            abs_pct = 100.0
        else:
            variance_pct = 0.0
            abs_pct = 0.0

        intervals.append({
            "date": fc["date"],
            "time": fc["time"],
            "forecast_offered": round(forecast_val, 1),
            "forecast_aht": round(fc["aht"], 1),
            "actual_offered": round(actual, 1),
            "variance_pct": variance_pct,
        })
        abs_errors.append(abs_pct)
        weighted_errors.append(abs(forecast_val - actual))
        biases.append(forecast_val - actual)

    # Summary stats
    n = len(intervals)
    total_actual = sum(actual_map.get((fc["date"], fc["time"]), 0)
                       for fc in forecast if (fc["date"], fc["time"]) in actual_map)

    mape = round(sum(abs_errors) / n, 1) if n > 0 else 0
    wmape = round((sum(weighted_errors) / total_actual) * 100, 1) if total_actual > 0 else 0
    bias = round(sum(biases) / n, 2) if n > 0 else 0

    return {
        "intervals": intervals,
        "summary": {
            "mape": mape,
            "wmape": wmape,
            "bias": bias,
            "total_intervals": len(forecast),
            "matched_intervals": n,
        },
    }


# ═══════════════════════════════════════════════════════════════
# SUMMARY VIEWS
# ═══════════════════════════════════════════════════════════════

def daily_summary(intervals):
    """
    Aggregate interval-level forecast+requirements into daily summaries.
    Input: list of dicts with date, time, offered, aht, and optionally agents_required/agents_with_shrinkage.
    Returns: list of {date, total_offered, avg_aht, peak_offered, agents_required, agents_with_shrinkage, intervals}
    """
    by_date = defaultdict(list)
    for row in intervals:
        by_date[row["date"]].append(row)

    summaries = []
    for date_str in sorted(by_date.keys()):
        rows = by_date[date_str]
        total_offered = sum(r["offered"] for r in rows)
        total_weight = sum(r["offered"] for r in rows)
        avg_aht = (sum(r["offered"] * r["aht"] for r in rows) / total_weight
                   if total_weight > 0 else 0)
        peak = max(r["offered"] for r in rows) if rows else 0
        agents = max((r.get("agents_required", 0) for r in rows), default=0)
        agents_shrink = max((r.get("agents_with_shrinkage", 0) for r in rows), default=0)

        summaries.append({
            "date": date_str,
            "total_offered": round(total_offered, 1),
            "avg_aht": round(avg_aht, 1),
            "peak_offered": round(peak, 1),
            "peak_agents_required": agents,
            "peak_agents_with_shrinkage": agents_shrink,
            "intervals": len(rows),
        })
    return summaries


# ═══════════════════════════════════════════════════════════════
# GENERATE & SAVE TO DATABASE
# ═══════════════════════════════════════════════════════════════

def _get_db_historical(lob, historical_days):
    """
    Pull historical forecast intervals — tries DB first, then any other
    configured source (Google Sheets, etc.) as a fallback.
    Returns (list of {date, time, offered, aht}, error_or_None).
    """
    today = datetime.date.today()
    hist_start = today - datetime.timedelta(days=historical_days)

    # --- Try IntervalActual (real actuals) first ---
    hist_end = today - datetime.timedelta(days=1)
    actuals, _ = get_historical_actuals(lob, hist_start, hist_end)
    if actuals:
        log.info(f"Found {len(actuals)} actual intervals in DB for '{lob}'")
        return actuals, None

    # --- Fall back to ForecastInterval ---
    try:
        from app.models import ForecastInterval
        from sqlalchemy import func as sa_func

        unit = _resolve_pu_by_name(lob)
        if unit:
            rows = ForecastInterval.query.filter(
                ForecastInterval.planning_unit_id == unit.id,
                sa_func.date(ForecastInterval.timestamp) >= hist_start,
                sa_func.date(ForecastInterval.timestamp) < today,
            ).order_by(ForecastInterval.timestamp).all()

            if rows:
                results = []
                for r in rows:
                    results.append({
                        "date": r.timestamp.strftime("%Y-%m-%d"),
                        "time": r.timestamp.strftime("%H:%M"),
                        "offered": float(r.offered or 0),
                        "aht": float(r.aht or 0),
                    })
                log.info(f"Found {len(results)} historical forecast intervals in DB for '{lob}'")
                return results, None
    except Exception as e:
        log.info(f"DB historical lookup failed for '{lob}': {e}")

    # --- Fallback: try Google Sheets or other configured source ---
    try:
        historical, err = get_forecast_data(lob, hist_start,
                                             today - datetime.timedelta(days=1))
        if not err and historical:
            log.info(f"Found {len(historical)} historical intervals from "
                     f"sheets/source for '{lob}'")
            return historical, None
        if err:
            log.info(f"Sheets/source fallback also failed for '{lob}': {err}")
    except Exception as e:
        log.info(f"Sheets/source fallback error for '{lob}': {e}")

    return [], f"No historical forecast data for '{lob}' in any source"


def _generate_from_db_history(lob, method, historical_days, forecast_days,
                               window=7):
    """
    Generate forecast intervals from DB historical data.
    Returns same shape as generate_forecast_weighted / generate_forecast_moving_avg.
    """
    historical, err = _get_db_historical(lob, historical_days)
    if err or not historical:
        return {
            "method": method,
            "historical": [],
            "forecast": [],
            "error": err or "No historical data found",
        }

    # Group by day-of-week + time
    by_dow_time = defaultdict(list)
    for row in historical:
        try:
            d = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
            dow = d.weekday()
            by_dow_time[(dow, row["time"])].append((row, d))
        except Exception:
            continue

    today = datetime.date.today()

    # Look up LOB operating hours
    lob_setting, _pu = _get_lob_setting(lob)

    if method == "holt_winters":
        # Use the standalone Holt-Winters generator (it handles its own data)
        hw_result = generate_forecast_holt_winters(lob, historical_days, forecast_days)
        if hw_result.get("error"):
            return hw_result
        forecast = hw_result.get("forecast", [])
        forecast = apply_holiday_adjustments(forecast, historical, planning_unit_name=lob)
        return {
            "method": "holt_winters",
            "historical_days_used": historical_days,
            "historical": historical,
            "forecast": forecast,
        }

    if method == "prophet":
        pr_result = generate_forecast_prophet(lob, historical_days, forecast_days)
        if pr_result.get("error"):
            return pr_result
        forecast = pr_result.get("forecast", [])
        forecast = apply_holiday_adjustments(forecast, historical, planning_unit_name=lob)
        return {
            "method": "prophet",
            "historical_days_used": historical_days,
            "historical": historical,
            "forecast": forecast,
        }

    if method == "sarima":
        sa_result = generate_forecast_sarima(lob, historical_days, forecast_days)
        if sa_result.get("error"):
            return sa_result
        forecast = sa_result.get("forecast", [])
        forecast = apply_holiday_adjustments(forecast, historical, planning_unit_name=lob)
        return {
            "method": "sarima",
            "historical_days_used": historical_days,
            "historical": historical,
            "forecast": forecast,
        }

    if method == "ensemble":
        en_result = generate_forecast_ensemble(lob, historical_days, forecast_days)
        if en_result.get("error"):
            return en_result
        forecast = en_result.get("forecast", [])
        forecast = apply_holiday_adjustments(forecast, historical, planning_unit_name=lob)
        return {
            "method": "ensemble",
            "historical_days_used": historical_days,
            "historical": historical,
            "forecast": forecast,
        }

    # Pre-sort and cap historical entries per slot for performance
    # With 365 days of history × 30 slots = ~10K entries; cap to most recent 52 per slot
    MAX_HIST_PER_SLOT = 52
    for key in by_dow_time:
        if len(by_dow_time[key]) > MAX_HIST_PER_SLOT:
            by_dow_time[key] = sorted(by_dow_time[key], key=lambda x: x[1], reverse=True)[:MAX_HIST_PER_SLOT]

    # Pre-compute time_slots once
    all_time_slots = sorted(set(ts for (_, ts) in by_dow_time.keys()))

    if method == "moving_average":
        # Simple moving average over the last `window` entries per timeslot
        forecast = []
        for d_offset in range(forecast_days):
            fc_date = today + datetime.timedelta(days=d_offset)
            date_str = fc_date.strftime("%Y-%m-%d")
            dow = fc_date.weekday()

            day_rows = []
            for time_str in all_time_slots:
                entries = by_dow_time.get((dow, time_str), [])
                if not entries:
                    for dw in range(7):
                        entries = by_dow_time.get((dw, time_str), [])
                        if entries:
                            break
                if not entries:
                    continue
                recent = entries[:window]  # already sorted by date desc
                avg_offered = sum(r[0]["offered"] for r in recent) / len(recent)
                total_w = sum(r[0]["offered"] for r in recent)
                avg_aht = (sum(r[0]["offered"] * r[0]["aht"] for r in recent) / total_w
                           if total_w > 0 else 0)
                day_rows.append({
                    "date": date_str,
                    "time": time_str,
                    "offered": round(avg_offered, 2),
                    "aht": round(avg_aht, 1),
                })
            # Fill all operating-hour intervals
            day_rows = _fill_operating_hours(day_rows, lob_setting, fc_date, planning_unit=_pu)
            forecast.extend(day_rows)
    else:
        # Weighted trend (default) — same logic as generate_forecast_weighted
        # Use slower decay for long windows (>180 days)
        decay_rate = 0.01 if historical_days > 180 else 0.1

        def calc_weight(row_date, ref_date):
            delta = (ref_date - row_date).days
            return 1.0 / (1.0 + decay_rate * max(delta, 0))

        forecast = []
        for d_offset in range(forecast_days):
            fc_date = today + datetime.timedelta(days=d_offset)
            date_str = fc_date.strftime("%Y-%m-%d")
            dow = fc_date.weekday()

            day_rows = []
            for time_str in all_time_slots:
                entries = by_dow_time.get((dow, time_str), [])
                if not entries:
                    for dw in range(7):
                        entries = by_dow_time.get((dw, time_str), [])
                        if entries:
                            break
                if not entries:
                    continue
                total_w = 0
                w_offered = 0
                w_aht_num = 0
                for row, row_date in entries:
                    w = calc_weight(row_date, today)
                    total_w += w
                    w_offered += w * row["offered"]
                    w_aht_num += w * row["offered"] * row["aht"]
                if total_w > 0:
                    avg_offered = w_offered / total_w
                    avg_aht = w_aht_num / w_offered if w_offered > 0 else 0
                else:
                    avg_offered = 0
                    avg_aht = 0
                day_rows.append({
                    "date": date_str,
                    "time": time_str,
                    "offered": round(avg_offered, 2),
                    "aht": round(avg_aht, 1),
                })
            # Fill all operating-hour intervals
            day_rows = _fill_operating_hours(day_rows, lob_setting, fc_date, planning_unit=_pu)
            forecast.extend(day_rows)

    # Apply holiday adjustments to all methods (not just Holt-Winters)
    forecast = apply_holiday_adjustments(forecast, historical, planning_unit_name=lob)

    return {
        "method": method,
        "historical_days_used": historical_days,
        "historical": historical,
        "forecast": forecast,
    }


def generate_and_save_forecast(lob, method="weighted", historical_days=90,
                                forecast_days=90, window=7,
                                service_level_target=None, target_asa=None,
                                shrinkage=None):
    """
    Generate a forecast from DB historical data, run Erlang C to compute
    staffing requirements, and save both to the database.

    Returns dict with ok, message, forecast_count, requirements_count.
    """
    from app.models import db, ForecastInterval, RequirementInterval, PlanningUnit
    from app.data_source import normalize_lob

    # Exact match first, then normalize — so sub-activities like "PS Care FR"
    # resolve to their own PU rather than the parent "PS Care"
    lob_stripped = str(lob).strip()
    unit = _org_pu().filter_by(name=lob_stripped).first()
    if not unit:
        lob_normalized = normalize_lob(lob_stripped)
        unit = _org_pu().filter_by(name=lob_normalized).first()
    if not unit:
        unit = PlanningUnit(name=lob_normalized)
        db.session.add(unit)
        db.session.flush()

    # Auto-select best method if requested
    if method == "auto":
        auto_result = auto_select_method(lob, historical_days)
        method = auto_result["best_method"]
        log.info(f"Auto-selected method '{method}' for '{lob}': {auto_result['results']}")

    # Generate forecast from DB history
    result = _generate_from_db_history(lob, method, historical_days,
                                        forecast_days, window)
    if result.get("error"):
        return {"ok": False, "error": result["error"]}

    forecast = result.get("forecast", [])
    if not forecast:
        return {"ok": False, "error": f"No forecast generated for '{lob}'"}

    # Use caller-provided Erlang C parameters, falling back to LOB settings
    lob_setting = unit.lob_setting if unit else None
    sl_target = service_level_target if service_level_target is not None else (
        lob_setting.service_level_target if lob_setting else None)
    asa_target = target_asa if target_asa is not None else (
        lob_setting.target_asa if lob_setting else None)
    shrinkage_val = shrinkage if shrinkage is not None else (
        lob_setting.shrinkage_pct if lob_setting else None)

    # Delete existing future forecast + requirement intervals for this unit
    today = datetime.date.today()
    from sqlalchemy import func as sa_func

    ForecastInterval.query.filter(
        ForecastInterval.planning_unit_id == unit.id,
        sa_func.date(ForecastInterval.timestamp) >= today,
        ForecastInterval.source == "generated",
    ).delete(synchronize_session=False)

    RequirementInterval.query.filter(
        RequirementInterval.planning_unit_id == unit.id,
        sa_func.date(RequirementInterval.timestamp) >= today,
        RequirementInterval.source == "generated",
    ).delete(synchronize_session=False)
    db.session.commit()

    # Process and save in monthly chunks to avoid timeouts
    fc_count = 0
    req_count = 0

    # Group forecast rows by month
    from itertools import groupby
    forecast_sorted = sorted(forecast, key=lambda r: r["date"])
    for month_key, month_rows in groupby(forecast_sorted, key=lambda r: r["date"][:7]):
        month_list = list(month_rows)

        # Run Erlang C for this month's intervals
        month_requirements = compute_requirements_from_forecast(
            month_list,
            service_level_target=sl_target,
            target_asa=asa_target,
            shrinkage=shrinkage_val,
        )

        # Bulk-save forecast intervals for this month
        fc_objects = []
        for row in month_list:
            try:
                ts = datetime.datetime.strptime(f"{row['date']} {row['time']}",
                                                 "%Y-%m-%d %H:%M")
            except (ValueError, KeyError):
                continue
            fc_objects.append(ForecastInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                offered=row["offered"],
                aht=row["aht"],
                source="generated",
            ))

        # Bulk-save requirement intervals for this month
        req_objects = []
        for row in month_requirements:
            try:
                ts = datetime.datetime.strptime(f"{row['date']} {row['time']}",
                                                 "%Y-%m-%d %H:%M")
            except (ValueError, KeyError):
                continue
            req_objects.append(RequirementInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                agents_required=row["agents_required"],
                source="generated",
            ))

        db.session.bulk_save_objects(fc_objects)
        db.session.bulk_save_objects(req_objects)
        db.session.commit()
        fc_count += len(fc_objects)
        req_count += len(req_objects)
        log.info(f"Saved month {month_key} for '{lob}': {len(fc_objects)} fc + {len(req_objects)} req")

    return {
        "ok": True,
        "lob": lob,
        "message": f"Generated {fc_count} forecast and {req_count} requirement intervals for '{lob}'",
        "forecast_count": fc_count,
        "requirements_count": req_count,
    }


def generate_retrospective_forecast(lob, start_date, end_date,
                                     method="weighted", historical_days=90,
                                     window=7):
    """
    Generate forecast data for past dates so users can compare forecast
    vs actuals on historical days.  For each target date, uses only
    historical actuals from *before* that date (simulating what the
    forecast would have predicted).

    Saves as ForecastInterval with source='retrospective'.
    Skips dates that already have forecast data.
    """
    from app.models import db, ForecastInterval, RequirementInterval, PlanningUnit
    from app.data_source import normalize_lob
    from sqlalchemy import func as sa_func

    lob_stripped = str(lob).strip()
    unit = _org_pu().filter_by(name=lob_stripped).first()
    if not unit:
        unit = _org_pu().filter_by(name=normalize_lob(lob_stripped)).first()
    if not unit:
        return {"ok": False, "error": f"No planning unit '{lob}'"}

    # Dates that already have forecast records — skip them
    existing = set()
    rows = (
        db.session.query(sa_func.date(ForecastInterval.timestamp))
        .filter(
            ForecastInterval.planning_unit_id == unit.id,
            sa_func.date(ForecastInterval.timestamp) >= start_date,
            sa_func.date(ForecastInterval.timestamp) <= end_date,
        )
        .distinct()
        .all()
    )
    for (d,) in rows:
        existing.add(str(d))

    lob_setting, _pu = _get_lob_setting(lob)

    # Erlang C params from LOB settings
    sl_target = lob_setting.service_level_target if lob_setting else None
    asa_target = lob_setting.target_asa if lob_setting else None
    shrinkage_val = lob_setting.shrinkage_pct if lob_setting else None

    fc_total = 0
    rq_total = 0
    days_generated = 0
    current = start_date

    while current <= end_date:
        date_str = current.strftime("%Y-%m-%d")
        if date_str in existing:
            current += datetime.timedelta(days=1)
            continue

        # Get actuals from BEFORE this date only (simulate real prediction)
        hist_start = current - datetime.timedelta(days=historical_days)
        hist_end = current - datetime.timedelta(days=1)
        actuals, _ = get_historical_actuals(lob, hist_start, hist_end)
        if not actuals:
            current += datetime.timedelta(days=1)
            continue

        # Group actuals by day-of-week + time
        by_dow_time = defaultdict(list)
        for row in actuals:
            try:
                d = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
                dow = d.weekday()
                by_dow_time[(dow, row["time"])].append((row, d))
            except Exception:
                continue

        target_dow = current.weekday()
        day_rows = []
        time_slots = set(ts for (_, ts) in by_dow_time.keys())

        if method == "moving_average":
            for time_str in sorted(time_slots):
                entries = by_dow_time.get((target_dow, time_str), [])
                if not entries:
                    for dw in range(7):
                        entries = by_dow_time.get((dw, time_str), [])
                        if entries:
                            break
                if not entries:
                    continue
                recent = sorted(entries, key=lambda x: x[1], reverse=True)[:window]
                avg_offered = sum(r[0]["offered"] for r in recent) / len(recent)
                total_w = sum(r[0]["offered"] for r in recent)
                avg_aht = (sum(r[0]["offered"] * r[0]["aht"] for r in recent) / total_w
                           if total_w > 0 else 0)
                day_rows.append({
                    "date": date_str,
                    "time": time_str,
                    "offered": round(avg_offered, 2),
                    "aht": round(avg_aht, 1),
                })
        else:
            # Weighted (default)
            def calc_weight(row_date, ref_date):
                delta = (ref_date - row_date).days
                return 1.0 / (1.0 + 0.1 * max(delta, 0))

            for time_str in sorted(time_slots):
                entries = by_dow_time.get((target_dow, time_str), [])
                if not entries:
                    for dw in range(7):
                        entries = by_dow_time.get((dw, time_str), [])
                        if entries:
                            break
                if not entries:
                    continue
                total_w = 0
                w_offered = 0
                w_aht_num = 0
                for row, row_date in entries:
                    w = calc_weight(row_date, current)
                    total_w += w
                    w_offered += w * row["offered"]
                    w_aht_num += w * row["offered"] * row["aht"]
                if total_w > 0:
                    avg_offered = w_offered / total_w
                    avg_aht = w_aht_num / w_offered if w_offered > 0 else 0
                else:
                    avg_offered = 0
                    avg_aht = 0
                day_rows.append({
                    "date": date_str,
                    "time": time_str,
                    "offered": round(avg_offered, 2),
                    "aht": round(avg_aht, 1),
                })

        day_rows = _fill_operating_hours(day_rows, lob_setting, current, planning_unit=_pu)

        if not day_rows:
            current += datetime.timedelta(days=1)
            continue

        # Compute requirements via Erlang C
        requirements = compute_requirements_from_forecast(
            day_rows,
            service_level_target=sl_target,
            target_asa=asa_target,
            shrinkage=shrinkage_val,
        )

        # Save forecast intervals
        for row in day_rows:
            try:
                ts = datetime.datetime.strptime(f"{row['date']} {row['time']}",
                                                 "%Y-%m-%d %H:%M")
            except (ValueError, KeyError):
                continue
            db.session.add(ForecastInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                offered=row["offered"],
                aht=row["aht"],
                source="retrospective",
            ))
            fc_total += 1

        # Save requirement intervals
        for row in requirements:
            try:
                ts = datetime.datetime.strptime(f"{row['date']} {row['time']}",
                                                 "%Y-%m-%d %H:%M")
            except (ValueError, KeyError):
                continue
            db.session.add(RequirementInterval(
                planning_unit_id=unit.id,
                timestamp=ts,
                agents_required=row["agents_required"],
                source="retrospective",
            ))
            rq_total += 1

        days_generated += 1
        current += datetime.timedelta(days=1)

    db.session.commit()
    return {
        "ok": True,
        "lob": lob,
        "days_generated": days_generated,
        "forecast_count": fc_total,
        "requirements_count": rq_total,
        "message": f"Generated retrospective forecast for {days_generated} days ({fc_total} intervals)",
    }


def generate_all_forecasts(method="weighted", historical_days=90,
                            forecast_days=90, window=7):
    """
    Generate and save forecasts for ALL active planning units.
    Returns list of results (one per LOB).
    """
    from app.models import PlanningUnit

    units = _org_pu().filter_by(is_active=True).all()
    results = []
    for unit in units:
        result = generate_and_save_forecast(
            unit.name, method, historical_days, forecast_days, window
        )
        results.append(result)
    return results
