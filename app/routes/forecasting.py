"""
routes/forecasting.py — Forecasting blueprint
===============================================
View forecasts, generate new ones, Erlang C, what-if, accuracy.
"""

import logging
import datetime
from datetime import date

from flask import (Blueprint, render_template, request, jsonify)
from app.auth import login_required, supervisor_required, get_current_user

log = logging.getLogger("serevo.forecasting")

forecasting_bp = Blueprint("forecasting", __name__, url_prefix="/forecasting")

from app.utils.timezone import get_app_timezone_name as _get_tz


def _demo_guard():
    """Return a mock-success JSON response if the current user is a demo user, else None."""
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify(success=True, demo=True, message="Changes are not saved in demo mode.")
    return None


from app.routes._utils import get_sheet as _get_sheet


# ── Main view (forecast dashboard) ───────────────────────────
@forecasting_bp.route("/")
@supervisor_required
def index():
    from datetime import datetime as dt
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo

    user = get_current_user()
    now = dt.now(ZoneInfo(_get_tz()))
    year = int(request.args.get("year", now.year))
    years = list(range(2024, now.year + 3))

    if user and user.get("is_demo"):
        from app.demo_data import DEMO_LOBS, get_demo_planning_units_config
        all_lobs = sorted(DEMO_LOBS)
        pu_config = get_demo_planning_units_config()
        lob_activities = {}
        for pu in pu_config:
            # Filter to LOB activities only (exclude status activities like Break/Lunch)
            acts = [a for a in pu.get("assigned_activities", [])]
            lob_activities[pu["name"]] = acts
    else:
        from app.models import PlanningUnit
        units = PlanningUnit.get_all_active()
        all_lobs = sorted([pu.name for pu in units])
        archived_lobs = PlanningUnit.get_archived_lob_names()
        lob_activities = {}
        for pu in units:
            acts = []
            for pa in pu.assigned_activities:
                sc = pa.segment_code
                if sc:
                    acts.append({"id": sc.id, "name": sc.label, "color": sc.color or "#6b7280"})
            lob_activities[pu.name] = acts

    return render_template("forecasting/index.html",
        user=user, year=year, years=years, all_lobs=all_lobs,
        archived_lobs=archived_lobs if not (user and user.get("is_demo")) else [],
        lob_activities=lob_activities)


# ── View existing forecast data (API) ──────────────────────
@forecasting_bp.route("/data", methods=["POST"])
@supervisor_required
def forecast_data():
    """
    POST JSON: {lob, start_date, end_date}
    Returns interval-level forecast + requirements data.
    """
    from app.forecasting.engine import (get_forecast_data, get_requirements_data,
                                         get_historical_actuals,
                                         compute_requirements_from_forecast,
                                         daily_summary)
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")

        if not lob or not start_str or not end_str:
            return jsonify({"success": False, "error": "LOB and date range are required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            from app.demo_data import get_demo_forecast, get_demo_requirements
            forecast = []
            requirements = []
            d = start_date
            while d <= end_date:
                day_fc, _ = get_demo_forecast(lob, d)
                day_rq, _ = get_demo_requirements(lob, d)
                for row in day_fc:
                    forecast.append({**row, "date": d.isoformat()})
                for row in day_rq:
                    requirements.append({**row, "date": d.isoformat()})
                d += datetime.timedelta(days=1)
            f_err = None
            r_err = None
        else:
            sheet = _get_sheet()
            forecast, f_err = get_forecast_data(lob, start_date, end_date, sheet)
            requirements, r_err = get_requirements_data(lob, start_date, end_date, sheet)
            actuals, _ = get_historical_actuals(lob, start_date, end_date)

        # Compute Erlang C requirements from forecast
        sl_target = float(payload.get("service_level", 0.80))
        asa_target = float(payload.get("target_asa", 30))
        shrinkage = float(payload.get("shrinkage", 0.30))
        # Clamp Erlang C parameters to valid ranges
        sl_target = max(0.01, min(sl_target, 1.0))
        asa_target = max(1, asa_target)
        shrinkage = max(0, min(shrinkage, 0.99))

        erlang_results = compute_requirements_from_forecast(
            forecast,
            service_level_target=sl_target,
            target_asa=asa_target,
            shrinkage=shrinkage,
        )

        resp = {
            "success": True,
            "forecast": forecast,
            "requirements": requirements,
            "erlang": erlang_results,
            "daily_summary": daily_summary(erlang_results),
            "dates_available": sorted(set(r["date"] for r in forecast)),
        }
        if not (user and user.get("is_demo")):
            resp["actuals"] = actuals if actuals else []
        return jsonify(resp)
    except Exception as e:
        log.error(f"Forecast data error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Generate forecast (API) ────────────────────────────────
@forecasting_bp.route("/generate", methods=["POST"])
@supervisor_required
def generate():
    """
    POST JSON: {lob, method, historical_days, forecast_days, window?, service_level?, target_asa?, shrinkage?}
    """
    from app.forecasting.engine import (generate_forecast_moving_avg,
                                         generate_forecast_weighted,
                                         generate_forecast_holt_winters,
                                         auto_select_method,
                                         apply_holiday_adjustments,
                                         compute_requirements_from_forecast,
                                         daily_summary)
    from app.forecasting.ml_engine import generate_forecast_ml
    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        method = payload.get("method", "moving_average")
        hist_days = int(payload.get("historical_days", 30))
        fc_days = int(payload.get("forecast_days", 7))
        window = int(payload.get("window", 7))

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        user = get_current_user()
        if user and user.get("is_demo"):
            # Generate demo forecast for the requested number of days
            from app.demo_data import get_demo_forecast
            today = datetime.date.today()
            forecast_rows = []
            for i in range(fc_days):
                d = today + datetime.timedelta(days=i)
                day_fc, _ = get_demo_forecast(lob, d)
                for row in day_fc:
                    forecast_rows.append({**row, "date": d.isoformat()})
            result = {"forecast": forecast_rows}
        else:
            sheet = _get_sheet()

            # Auto-select best method if requested
            if method == "auto":
                auto_result = auto_select_method(lob, hist_days, sheet)
                method = auto_result["best_method"]
                # Will be included in response

            if method == "ml_gradient_boosting":
                result = generate_forecast_ml(lob, hist_days, fc_days, sheet)
            elif method == "prophet":
                from app.forecasting.engine import generate_forecast_prophet
                result = generate_forecast_prophet(lob, hist_days, fc_days, sheet)
            elif method == "sarima":
                from app.forecasting.engine import generate_forecast_sarima
                result = generate_forecast_sarima(lob, hist_days, fc_days, sheet)
            elif method == "ensemble":
                from app.forecasting.engine import generate_forecast_ensemble
                result = generate_forecast_ensemble(lob, hist_days, fc_days, sheet)
            elif method == "holt_winters":
                result = generate_forecast_holt_winters(lob, hist_days, fc_days, sheet)
            elif method == "weighted_trend":
                result = generate_forecast_weighted(lob, hist_days, fc_days, sheet)
            else:
                result = generate_forecast_moving_avg(lob, hist_days, fc_days, window, sheet)

            # Apply holiday adjustments
            if result.get("forecast"):
                result["forecast"] = apply_holiday_adjustments(
                    result["forecast"], result.get("historical"),
                    planning_unit_name=lob)

        if result.get("error"):
            return jsonify({"success": False, "error": result["error"]})

        # Compute Erlang C on forecast
        sl_target = max(0.01, min(float(payload.get("service_level", 0.80)), 1.0))
        asa_target = max(1, float(payload.get("target_asa", 30)))
        shrinkage = max(0, min(float(payload.get("shrinkage", 0.30)), 0.99))

        erlang_forecast = compute_requirements_from_forecast(
            result["forecast"],
            service_level_target=sl_target,
            target_asa=asa_target,
            shrinkage=shrinkage,
        )

        result["erlang_forecast"] = erlang_forecast
        result["daily_summary"] = daily_summary(erlang_forecast)
        result["success"] = True

        # Save generated forecast + requirements to DB when using Postgres
        import os
        is_demo_user = user and user.get("is_demo")
        if not is_demo_user and os.environ.get("DATA_SOURCE", "").strip().lower() == "postgres":
            try:
                from app.models import db, ForecastInterval, RequirementInterval, PlanningUnit, org_scope_pu
                from app.data_source import normalize_lob
                from sqlalchemy import func as sa_func

                lob_normalized = normalize_lob(lob)
                unit = org_scope_pu().filter_by(name=lob_normalized).first()
                if not unit:
                    unit = PlanningUnit(name=lob_normalized)
                    db.session.add(unit)
                    db.session.flush()

                today = datetime.date.today()

                # Clear existing generated future forecasts for this unit
                import datetime as _dt
                today_start = _dt.datetime.combine(today, _dt.time.min)
                ForecastInterval.query.filter(
                    ForecastInterval.planning_unit_id == unit.id,
                    ForecastInterval.timestamp >= today_start,
                    ForecastInterval.source == "generated",
                ).delete(synchronize_session=False)

                RequirementInterval.query.filter(
                    RequirementInterval.planning_unit_id == unit.id,
                    RequirementInterval.timestamp >= today_start,
                    RequirementInterval.source == "generated",
                ).delete(synchronize_session=False)

                # Bulk-insert forecast intervals
                fc_objects = []
                for row in result.get("forecast", []):
                    try:
                        ts = datetime.datetime.strptime(
                            f"{row['date']} {row['time']}", "%Y-%m-%d %H:%M")
                    except (ValueError, KeyError):
                        continue
                    fc_objects.append(ForecastInterval(
                        planning_unit_id=unit.id,
                        timestamp=ts,
                        offered=row["offered"],
                        aht=row["aht"],
                        source="generated",
                    ))
                db.session.bulk_save_objects(fc_objects)

                # Bulk-insert requirement intervals
                req_objects = []
                for row in erlang_forecast:
                    try:
                        ts = datetime.datetime.strptime(
                            f"{row['date']} {row['time']}", "%Y-%m-%d %H:%M")
                    except (ValueError, KeyError):
                        continue
                    req_objects.append(RequirementInterval(
                        planning_unit_id=unit.id,
                        timestamp=ts,
                        agents_required=row.get("agents_required", 0),
                        source="generated",
                    ))
                db.session.bulk_save_objects(req_objects)

                db.session.commit()
                log.info(f"Saved forecast + requirements to DB for '{lob_normalized}'")
            except Exception as e:
                log.warning(f"Failed to save forecast to DB: {e}")
                result["db_warning"] = f"Forecast generated but not saved to DB: {e}"

        return jsonify(result)

    except Exception as e:
        log.error(f"Forecast generation error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── What-if scenario (API) ─────────────────────────────────
@forecasting_bp.route("/what-if", methods=["POST"])
@supervisor_required
def what_if():
    """
    POST JSON: {lob, start_date, end_date, volume_pct, aht_pct, service_level?, target_asa?, shrinkage?}
    """
    from app.forecasting.engine import (get_forecast_data, apply_what_if, daily_summary)

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")
        vol_pct = float(payload.get("volume_pct", 0))
        aht_pct = float(payload.get("aht_pct", 0))

        if not lob or not start_str or not end_str:
            return jsonify({"success": False, "error": "LOB and date range are required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            from app.demo_data import get_demo_forecast
            forecast = []
            d = start_date
            while d <= end_date:
                day_fc, _ = get_demo_forecast(lob, d)
                for row in day_fc:
                    forecast.append({**row, "date": d.isoformat()})
                d += datetime.timedelta(days=1)
            err = None
        else:
            sheet = _get_sheet()
            forecast, err = get_forecast_data(lob, start_date, end_date, sheet)
        if err or not forecast:
            return jsonify({"success": False, "error": err or "No data"})

        sl_target = float(payload.get("service_level", 0.80))
        asa_target = float(payload.get("target_asa", 30))
        shrinkage = float(payload.get("shrinkage", 0.30))

        results = apply_what_if(
            forecast,
            volume_pct=vol_pct,
            aht_pct=aht_pct,
            service_level_target=sl_target,
            target_asa=asa_target,
            shrinkage=shrinkage,
        )

        return jsonify({
            "success": True,
            "scenario": {
                "volume_pct": vol_pct,
                "aht_pct": aht_pct,
            },
            "results": results,
            "daily_summary": daily_summary(results),
        })

    except Exception as e:
        log.error(f"What-if error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Accuracy (API) ─────────────────────────────────────────
@forecasting_bp.route("/accuracy", methods=["POST"])
@supervisor_required
def accuracy():
    """
    POST JSON: {lob, start_date, end_date}
    """
    from app.forecasting.engine import compute_accuracy

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        start_str = payload.get("start_date", "")
        end_str = payload.get("end_date", "")

        if not lob or not start_str or not end_str:
            return jsonify({"success": False, "error": "LOB and date range are required"})

        start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()

        user = get_current_user()
        if user and user.get("is_demo"):
            # For demo, return a plausible accuracy result
            result = {
                "mape": 8.5,
                "bias": -1.2,
                "intervals_compared": 28 * ((end_date - start_date).days + 1),
                "summary": "Demo accuracy — based on sample data",
            }
        else:
            # Prefer accuracy vs actuals (IntervalActual) when available
            import os
            if os.environ.get("DATA_SOURCE", "").strip().lower() == "postgres":
                from app.forecasting.ml_engine import compute_accuracy_vs_actuals
                result = compute_accuracy_vs_actuals(lob, start_date, end_date)
                if result.get("summary", {}).get("matched_intervals", 0) == 0:
                    # Fall back to old method if no actuals exist
                    sheet = _get_sheet()
                    result = compute_accuracy(lob, start_date, end_date, sheet)
            else:
                sheet = _get_sheet()
                result = compute_accuracy(lob, start_date, end_date, sheet)
        result["success"] = True
        return jsonify(result)

    except Exception as e:
        log.error(f"Accuracy error: {e}")
        return jsonify({"success": False, "error": str(e)})


# ── Erlang C calculator (API) ──────────────────────────────
@forecasting_bp.route("/erlang", methods=["POST"])
@supervisor_required
def erlang():
    """
    Standalone Erlang C calculator.
    POST JSON: {offered, aht, interval_seconds?, service_level?, target_asa?, shrinkage?}
    """
    from app.forecasting.engine import erlang_c_staffing

    try:
        payload = request.get_json(silent=True) or {}
        offered = float(payload.get("offered", 0))
        aht = float(payload.get("aht", 0))
        interval = float(payload.get("interval_seconds", 1800))
        sl = float(payload.get("service_level", 0.80))
        asa = float(payload.get("target_asa", 30))
        shrinkage = float(payload.get("shrinkage", 0.30))

        result = erlang_c_staffing(offered, aht, interval, sl, asa, shrinkage)
        result["success"] = True
        return jsonify(result)

    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


# ── Generate & Save forecast from DB historical data ─────────
@forecasting_bp.route("/generate-from-history", methods=["POST"])
@supervisor_required
def generate_from_history():
    """
    Generate a Serevo forecast from historical actuals in the database,
    then run Erlang C to produce requirements. Both are saved to DB.
    Runs in a background thread so the user can navigate away.

    POST JSON:
      lob: string (required)
      method: "weighted" | "moving_average" (default "weighted")
      historical_days: int (default 90)
      forecast_days: int (default 90)
      window: int (default 7, for moving_average only)
    """
    dg = _demo_guard()
    if dg:
        return dg
    from app.forecasting.engine import generate_and_save_forecast
    import threading
    from flask import current_app

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        method = payload.get("method", "weighted")
        hist_days = int(payload.get("historical_days", 90))
        fc_days = int(payload.get("forecast_days", 90))
        window = int(payload.get("window", 7))

        # Erlang C overrides from UI
        sl_raw = payload.get("service_level")
        asa_raw = payload.get("target_asa")
        shrink_raw = payload.get("shrinkage")
        sl_val = float(sl_raw) if sl_raw is not None else None
        asa_val = float(asa_raw) if asa_raw is not None else None
        shrink_val = float(shrink_raw) if shrink_raw is not None else None

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        # For small forecasts (≤90 days), run inline for instant feedback
        if fc_days <= 90:
            result = generate_and_save_forecast(lob, method, hist_days,
                                                 fc_days, window,
                                                 service_level_target=sl_val,
                                                 target_asa=asa_val,
                                                 shrinkage=shrink_val)
            result["success"] = result.get("ok", False)
            return jsonify(result)

        # For large forecasts, run in background thread
        from app.models import db, AppSetting
        job_key = f"forecast_job_{lob}"
        AppSetting.set(job_key, "running")
        AppSetting.set(f"{job_key}_progress", f"Starting forecast for {lob}…")
        AppSetting.set(f"{job_key}_started", datetime.datetime.utcnow().isoformat())
        db.session.commit()

        app = current_app._get_current_object()

        def _run_forecast_bg(app, lob, method, hist_days, fc_days, window,
                              sl_val, asa_val, shrink_val, job_key):
            with app.app_context():
                from app.models import db, AppSetting
                try:
                    result = generate_and_save_forecast(
                        lob, method, hist_days, fc_days, window,
                        service_level_target=sl_val,
                        target_asa=asa_val,
                        shrinkage=shrink_val)
                    if result.get("ok"):
                        AppSetting.set(job_key, "complete")
                        AppSetting.set(f"{job_key}_progress",
                                       f"Done — {result.get('forecast_count', 0)} forecast + "
                                       f"{result.get('requirements_count', 0)} requirement intervals")
                    else:
                        AppSetting.set(job_key, "error")
                        AppSetting.set(f"{job_key}_progress",
                                       result.get("error", "Unknown error"))
                    db.session.commit()
                except Exception as e:
                    try:
                        AppSetting.set(job_key, "error")
                        AppSetting.set(f"{job_key}_progress", str(e)[:500])
                        db.session.commit()
                    except Exception:
                        pass

        t = threading.Thread(target=_run_forecast_bg,
                             args=(app, lob, method, hist_days, fc_days, window,
                                   sl_val, asa_val, shrink_val, job_key))
        t.daemon = True
        t.start()

        return jsonify({
            "success": True,
            "ok": True,
            "background": True,
            "message": f"Forecast generation started for {lob} ({fc_days} days). "
                       f"Running in the background — you can navigate away safely.",
        })

    except Exception as e:
        log.error(f"Generate from history error: {e}")
        return jsonify({"success": False, "error": str(e)})


@forecasting_bp.route("/generate-from-history/status", methods=["POST"])
@supervisor_required
def generate_from_history_status():
    """Poll the status of a background forecast generation job."""
    from app.models import AppSetting
    payload = request.get_json(silent=True) or {}
    lob = payload.get("lob", "").strip()
    if not lob:
        return jsonify({"status": "unknown", "message": "No LOB specified"})

    job_key = f"forecast_job_{lob}"
    status = AppSetting.get(job_key, "none")
    progress = AppSetting.get(f"{job_key}_progress", "")
    started = AppSetting.get(f"{job_key}_started", "")

    return jsonify({
        "status": status,
        "progress": progress,
        "started": started,
    })


# ── Daily aggregated data API (for dashboard charts) ────────
@forecasting_bp.route("/api/data", methods=["POST"])
@supervisor_required
def forecast_api_data():
    """Return daily aggregated forecast + requirements data for a LOB.

    POST JSON: {lob, year, service_level?, target_asa?, shrinkage?}
    Returns: {success, daily: [{date, offered, aht, agents_required, is_historic}], totals: {...}}
    """
    from app.models import (db, ForecastInterval, RequirementInterval,
                            PlanningUnit, IntervalActual, org_scope_pu)
    from app.data_source import normalize_lob
    from sqlalchemy import func as sa_func
    from collections import defaultdict
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        from datetime import datetime as dt
        year = int(payload.get("year", dt.now(ZoneInfo(_get_tz())).year))

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        user = get_current_user()

        # Demo mode
        if user and user.get("is_demo"):
            from app.demo_data import get_demo_forecast, get_demo_requirements
            import calendar
            daily = []
            today = date.today()
            for m in range(1, 13):
                for d_num in range(1, calendar.monthrange(year, m)[1] + 1):
                    d = date(year, m, d_num)
                    fc, _ = get_demo_forecast(lob, d)
                    rq, _ = get_demo_requirements(lob, d)
                    total_off = sum(r["offered"] for r in fc)
                    avg_aht = (sum(r["offered"] * r["aht"] for r in fc) / total_off) if total_off > 0 else 0
                    avg_req = sum(r["agents_required"] for r in rq) / max(1, len(rq)) if rq else 0
                    daily.append({
                        "date": d.isoformat(),
                        "offered": round(total_off),
                        "aht": round(avg_aht),
                        "agents_required": round(avg_req, 1),
                        "is_historic": d < today,
                    })
            total_off_all = sum(d["offered"] for d in daily)
            avg_aht_all = (sum(d["offered"] * d["aht"] for d in daily) / total_off_all) if total_off_all > 0 else 0
            return jsonify({
                "success": True,
                "daily": daily,
                "totals": {
                    "total_offered": total_off_all,
                    "avg_aht": round(avg_aht_all),
                    "total_person_hours": round(sum(d["agents_required"] * 8 for d in daily)),
                    "total_intervals": len(daily) * 28,
                }
            })

        from app.models import CallRoute

        # First try exact name match (finds sub-PUs like "PS Care FR")
        unit = org_scope_pu().filter(
            sa_func.lower(PlanningUnit.name) == lob.lower()
        ).first()
        if not unit:
            lob_normalized = normalize_lob(lob)
            unit = org_scope_pu().filter_by(name=lob_normalized).first()
        if not unit:
            return jsonify({"success": False, "error": f"No planning unit found for '{lob}'"})

        # Sub-PU route filtering: data lives under parent pu_id
        actuals_pu_id = unit.id
        route_id_filter = None
        if unit.parent_id:
            actuals_pu_id = unit.parent_id
            route_ids = [
                cr.route_id for cr in
                CallRoute.query.filter_by(planning_unit_id=unit.id, is_active=True).all()
            ]
            if route_ids:
                route_id_filter = route_ids

        start = date(year, 1, 1)
        end = date(year, 12, 31)
        today = date.today()
        import datetime as _dt
        start_dt = _dt.datetime.combine(start, _dt.time.min)
        end_dt = _dt.datetime.combine(end, _dt.time(23, 59, 59))

        # Get historical actuals (aggregated by day)
        hist_q = IntervalActual.query.filter(
            IntervalActual.planning_unit_id == actuals_pu_id,
            IntervalActual.timestamp >= start_dt,
            IntervalActual.timestamp <= end_dt,
        )
        if route_id_filter:
            hist_q = hist_q.filter(IntervalActual.route_id.in_(route_id_filter))
        hist_rows = (
            hist_q
            .with_entities(
                sa_func.cast(IntervalActual.timestamp, db.Date).label("dt"),
                sa_func.sum(IntervalActual.offered).label("offered"),
                sa_func.sum(IntervalActual.offered * IntervalActual.aht_secs).label("aht_w"),
                sa_func.count().label("cnt"),
            )
            .group_by(sa_func.cast(IntervalActual.timestamp, db.Date))
            .all()
        )
        hist_map = {}
        for row in hist_rows:
            d_str = str(row.dt) if row.dt else None
            if d_str:
                total_off = int(row.offered or 0)
                hist_map[d_str] = {
                    "offered": total_off,
                    "aht": round(float(row.aht_w or 0) / total_off) if total_off > 0 else 0,
                    "intervals": int(row.cnt or 0),
                }

        # Get forecast intervals (aggregated by day)
        fc_rows = (
            ForecastInterval.query
            .filter(
                ForecastInterval.planning_unit_id == unit.id,
                ForecastInterval.timestamp >= start_dt,
                ForecastInterval.timestamp <= end_dt,
            )
            .with_entities(
                sa_func.cast(ForecastInterval.timestamp, db.Date).label("dt"),
                sa_func.sum(ForecastInterval.offered).label("offered"),
                sa_func.avg(ForecastInterval.aht).label("aht"),
                sa_func.count().label("cnt"),
            )
            .group_by(sa_func.cast(ForecastInterval.timestamp, db.Date))
            .all()
        )
        fc_map = {}
        for row in fc_rows:
            d_str = str(row.dt) if row.dt else None
            if d_str:
                fc_map[d_str] = {
                    "offered": round(float(row.offered or 0)),
                    "aht": round(float(row.aht or 0)),
                    "intervals": int(row.cnt or 0),
                }

        # Get requirements (aggregated by day)
        req_rows = (
            RequirementInterval.query
            .filter(
                RequirementInterval.planning_unit_id == unit.id,
                RequirementInterval.timestamp >= start_dt,
                RequirementInterval.timestamp <= end_dt,
            )
            .with_entities(
                sa_func.cast(RequirementInterval.timestamp, db.Date).label("dt"),
                sa_func.avg(RequirementInterval.agents_required).label("avg_req"),
                sa_func.max(RequirementInterval.agents_required).label("peak_req"),
            )
            .group_by(sa_func.cast(RequirementInterval.timestamp, db.Date))
            .all()
        )
        req_map = {}
        for row in req_rows:
            d_str = str(row.dt) if row.dt else None
            if d_str:
                req_map[d_str] = {
                    "avg": round(float(row.avg_req or 0), 1),
                    "peak": round(float(row.peak_req or 0), 1),
                }

        # Merge: prefer actuals for past, forecast for future
        all_dates = sorted(set(list(hist_map.keys()) + list(fc_map.keys()) + list(req_map.keys())))
        daily = []
        total_offered = 0
        total_aht_w = 0
        total_intervals = 0
        total_req_hours = 0

        for d_str in all_dates:
            is_historic = d_str <= today.isoformat()
            h = hist_map.get(d_str)
            f = fc_map.get(d_str)
            r = req_map.get(d_str)

            if is_historic and h:
                offered = h["offered"]
                aht = h["aht"]
                intervals = h["intervals"]
            elif f:
                offered = f["offered"]
                aht = f["aht"]
                intervals = f["intervals"]
            else:
                continue

            agents_req = r["avg"] if r else 0
            daily.append({
                "date": d_str,
                "offered": offered,
                "aht": aht,
                "agents_required": agents_req,
                "is_historic": is_historic,
            })
            total_offered += offered
            total_aht_w += offered * aht
            total_intervals += intervals
            total_req_hours += agents_req * 8

        avg_aht = round(total_aht_w / total_offered) if total_offered > 0 else 0

        return jsonify({
            "success": True,
            "daily": daily,
            "totals": {
                "total_offered": total_offered,
                "avg_aht": avg_aht,
                "total_person_hours": round(total_req_hours),
                "total_intervals": total_intervals,
            }
        })

    except Exception as e:
        log.exception("Forecast API data error")
        return jsonify({"success": False, "error": str(e)})


# ── Interval-level data API (for daily intraday chart) ────────
@forecasting_bp.route("/api/intervals", methods=["POST"])
@supervisor_required
def forecast_api_intervals():
    """Return interval-level forecast + requirements data for a LOB on a single day.

    POST JSON: {lob, date, service_level?, target_asa?, shrinkage?}
    Returns: {success, intervals: [{time, offered, aht, agents_required}]}
    """
    from app.models import (ForecastInterval, RequirementInterval,
                            PlanningUnit, IntervalActual, org_scope_pu)
    from app.data_source import normalize_lob
    from sqlalchemy import func as sa_func

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        date_str = payload.get("date", "")

        if not lob or not date_str:
            return jsonify({"success": False, "error": "LOB and date are required"})

        target_date = datetime.datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        user = get_current_user()

        # Demo mode
        if user and user.get("is_demo"):
            from app.demo_data import get_demo_forecast, get_demo_requirements
            fc, _ = get_demo_forecast(lob, target_date)
            rq, _ = get_demo_requirements(lob, target_date)
            rq_map = {r["time"]: r["agents_required"] for r in rq}
            intervals = []
            for row in fc:
                intervals.append({
                    "time": row["time"].split(" ")[-1] if " " in row["time"] else row["time"],
                    "offered": round(row["offered"], 1),
                    "aht": round(row["aht"], 1),
                    "agents_required": rq_map.get(row["time"], 0),
                })
            return jsonify({"success": True, "intervals": intervals})

        from app.models import CallRoute

        # First try exact name match (finds sub-PUs like "PS Care FR")
        unit = org_scope_pu().filter(
            sa_func.lower(PlanningUnit.name) == lob.lower()
        ).first()

        # Fall back to normalized name if no exact match
        if not unit:
            lob_normalized = normalize_lob(lob)
            unit = org_scope_pu().filter_by(name=lob_normalized).first()

        if not unit:
            return jsonify({"success": False, "error": f"No planning unit found for '{lob}'"})

        # If this is a sub-PU (has a parent), data lives under the parent's
        # pu_id.  Filter by this sub-PU's assigned route_ids so we only
        # return its own call volume, not the whole parent's.
        actuals_pu_id = unit.id
        route_id_filter = None
        if unit.parent_id:
            actuals_pu_id = unit.parent_id
            route_ids = [
                cr.route_id for cr in
                CallRoute.query.filter_by(planning_unit_id=unit.id, is_active=True).all()
            ]
            if route_ids:
                route_id_filter = route_ids

        today = date.today()
        day_start = datetime.datetime.combine(target_date, datetime.time.min)
        day_end = datetime.datetime.combine(target_date, datetime.time.max)

        # Build actuals map for historical dates
        actual_map = {}
        if target_date <= today:
            q = IntervalActual.query.filter(
                IntervalActual.planning_unit_id == actuals_pu_id,
                IntervalActual.timestamp >= day_start,
                IntervalActual.timestamp <= day_end,
            )
            if route_id_filter:
                q = q.filter(IntervalActual.route_id.in_(route_id_filter))
            rows = q.order_by(IntervalActual.timestamp).all()

            for row in rows:
                t = row.timestamp.strftime("%H:%M")
                off = float(row.offered or 0)
                aht = float(row.aht_secs or 0)
                if t in actual_map:
                    # Aggregate across routes: sum offered, weighted-avg AHT
                    prev = actual_map[t]
                    new_off = prev["offered"] + off
                    if new_off > 0:
                        new_aht = (prev["offered"] * prev["aht"] + off * aht) / new_off
                    else:
                        new_aht = 0
                    actual_map[t] = {"offered": round(new_off, 1), "aht": round(new_aht, 1)}
                else:
                    actual_map[t] = {"offered": round(off, 1), "aht": round(aht, 1)}

        # Load forecast intervals
        fc_rows = (
            ForecastInterval.query
            .filter(
                ForecastInterval.planning_unit_id == unit.id,
                ForecastInterval.timestamp >= day_start,
                ForecastInterval.timestamp <= day_end,
            )
            .order_by(ForecastInterval.timestamp)
            .all()
        )
        fc_map = {}
        for row in fc_rows:
            t = row.timestamp.strftime("%H:%M")
            fc_map[t] = {
                "offered": round(float(row.offered or 0), 1),
                "aht": round(float(row.aht or 0), 1),
            }

        rq_rows = (
            RequirementInterval.query
            .filter(
                RequirementInterval.planning_unit_id == unit.id,
                RequirementInterval.timestamp >= day_start,
                RequirementInterval.timestamp <= day_end,
            )
            .order_by(RequirementInterval.timestamp)
            .all()
        )
        rq_map = {r.timestamp.strftime("%H:%M"): round(float(r.agents_required or 0), 1) for r in rq_rows}

        # Filter to operating hours if business hours are configured
        from app.forecasting.engine import _operating_slots
        lob_s = unit.lob_setting
        op_slots = _operating_slots(lob_s, target_date, planning_unit=unit)
        op_set = set(op_slots) if op_slots else None

        # Build scheduled-staffing map: how many agents are scheduled per interval
        sched_map = {}
        try:
            from app.models import db, Schedule, Employee, EmployeePlanningUnit, org_scope_emp
            direct_emp_ids = {e.id for e in org_scope_emp().filter(
                Employee.planning_unit_id == unit.id, Employee.status == "Active").all()}
            assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
                EmployeePlanningUnit.planning_unit_id == unit.id).all()}
            emp_ids_in_pu = list(direct_emp_ids | assigned_emp_ids)
            import datetime as _dt2
            if emp_ids_in_pu:
                scheds = Schedule.query.filter(
                    Schedule.schedule_date == target_date,
                    Schedule.status == "scheduled",
                    db.or_(
                        Schedule.planning_unit_id == unit.id,
                        db.and_(
                            Schedule.planning_unit_id.is_(None),
                            Schedule.employee_id.in_(emp_ids_in_pu),
                        ),
                    ),
                ).all()
                # Count how many agents cover each 30-min interval
                for s in scheds:
                    if not s.shift_start or not s.shift_end:
                        continue
                    t_cur = _dt2.datetime.combine(target_date, s.shift_start)
                    t_end = _dt2.datetime.combine(target_date, s.shift_end)
                    if t_end <= t_cur:
                        t_end += _dt2.timedelta(days=1)  # overnight
                    while t_cur < t_end:
                        slot = t_cur.strftime("%H:%M")
                        sched_map[slot] = sched_map.get(slot, 0) + 1
                        t_cur += _dt2.timedelta(minutes=30)
        except Exception:
            log.warning("Could not load scheduled staffing for forecast intervals", exc_info=True)

        # Merge all time slots — return both historic and forecast values
        all_times = sorted(set(list(actual_map.keys()) + list(fc_map.keys())))
        intervals = []
        for t in all_times:
            # Skip intervals outside operating hours
            if op_set and t not in op_set:
                continue
            actual = actual_map.get(t)
            fc = fc_map.get(t)
            entry = {
                "time": t,
                "agents_required": rq_map.get(t, 0),
                "agents_scheduled": sched_map.get(t, 0),
                # Historical actuals (null when no actuals exist)
                "hist_offered": actual["offered"] if actual else None,
                "hist_aht": actual["aht"] if actual else None,
                # Forecast values (null when no forecast exists)
                "fc_offered": fc["offered"] if fc else None,
                "fc_aht": fc["aht"] if fc else None,
                # Legacy fields for backward compat
                "offered": actual["offered"] if actual else (fc["offered"] if fc else 0),
                "aht": actual["aht"] if actual else (fc["aht"] if fc else 0),
                "is_historic": bool(actual),
            }
            intervals.append(entry)

        return jsonify({"success": True, "intervals": intervals})

    except Exception as e:
        log.exception("Forecast intervals API error")
        return jsonify({"success": False, "error": str(e)})


# ═══════════════════════════════════════════════════════════════
# RETROSPECTIVE FORECAST (backfill past dates for comparison)
# ═══════════════════════════════════════════════════════════════

@forecasting_bp.route("/generate-retrospective", methods=["POST"])
@supervisor_required
def generate_retrospective():
    """Generate forecast data for past dates so the intraday view can
    show forecast-vs-actual comparisons on historical days.

    POST JSON: {lob, start_date?, end_date?, method?, days_back?}
    - lob: required
    - start_date / end_date: optional YYYY-MM-DD (defaults to last 30 days)
    - days_back: alternative to start_date — go back N days from today
    - method: "weighted" (default) or "moving_average"
    """
    from app.forecasting.engine import generate_retrospective_forecast
    import datetime as dt_mod

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        today = date.today()
        days_back = int(payload.get("days_back", 30))
        start_str = payload.get("start_date")
        end_str = payload.get("end_date")

        if start_str:
            start_date = dt_mod.datetime.strptime(start_str[:10], "%Y-%m-%d").date()
        else:
            start_date = today - datetime.timedelta(days=days_back)

        end_date = (dt_mod.datetime.strptime(end_str[:10], "%Y-%m-%d").date()
                    if end_str else today - datetime.timedelta(days=1))

        # Clamp to past only
        if end_date >= today:
            end_date = today - datetime.timedelta(days=1)
        if start_date > end_date:
            return jsonify({"success": False, "error": "start_date must be before end_date"})

        method = payload.get("method", "weighted")
        result = generate_retrospective_forecast(
            lob, start_date, end_date, method=method
        )
        result["success"] = result.get("ok", False)
        return jsonify(result)

    except Exception as e:
        log.exception("Retrospective forecast error")
        return jsonify({"success": False, "error": str(e)})


# ═══════════════════════════════════════════════════════════════
# MID-DAY REFORECASTING
# ═══════════════════════════════════════════════════════════════

@forecasting_bp.route("/reforecast", methods=["POST"])
@supervisor_required
def run_reforecast():
    """
    Generate a mid-day reforecast for a LOB.

    POST JSON:
      lob: string (required)
      strategy: "ratio" | "delta" | "blended" (default "blended")
      date: "YYYY-MM-DD" (default today)

    Returns reforecast with original vs adjusted intervals and
    recomputed staffing requirements.
    """
    from app.forecasting.reforecast import reforecast as do_reforecast

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        strategy = payload.get("strategy", "blended")
        date_str = payload.get("date")

        if not lob:
            return jsonify({"success": False, "error": "LOB is required"})

        if strategy not in ("ratio", "delta", "blended"):
            strategy = "blended"

        target_date = None
        if date_str:
            try:
                target_date = datetime.date.fromisoformat(date_str)
            except (ValueError, TypeError):
                pass

        result = do_reforecast(lob, strategy, target_date)
        return jsonify(result)

    except Exception as e:
        log.exception("Reforecast error")
        return jsonify({"success": False, "error": str(e)})


@forecasting_bp.route("/reforecast/all", methods=["POST"])
@supervisor_required
def run_reforecast_all():
    """
    Run reforecasting for all active LOBs.

    POST JSON:
      strategy: "ratio" | "delta" | "blended" (default "blended")

    Returns results per LOB.
    """
    from app.forecasting.reforecast import reforecast_all_lobs

    try:
        payload = request.get_json(silent=True) or {}
        strategy = payload.get("strategy", "blended")

        results = reforecast_all_lobs(strategy)
        successful = [r for r in results if r.get("success")]
        return jsonify({
            "success": True,
            "results": results,
            "summary": f"{len(successful)} of {len(results)} LOBs reforecast",
        })

    except Exception as e:
        log.exception("Reforecast all error")
        return jsonify({"success": False, "error": str(e)})


@forecasting_bp.route("/reforecast/alerts", methods=["POST"])
@supervisor_required
def reforecast_alerts():
    """
    Check for LOBs where actuals deviate significantly from forecast.

    POST JSON:
      threshold_pct: float (default 10.0)

    Returns list of variance alerts sorted by severity.
    """
    from app.forecasting.reforecast import get_variance_alerts

    try:
        payload = request.get_json(silent=True) or {}
        threshold = float(payload.get("threshold_pct", 10.0))

        alerts = get_variance_alerts(threshold)
        return jsonify({
            "success": True,
            "alerts": alerts,
            "count": len(alerts),
        })

    except Exception as e:
        log.exception("Reforecast alerts error")
        return jsonify({"success": False, "error": str(e)})


@forecasting_bp.route("/reforecast/apply", methods=["POST"])
@supervisor_required
def apply_reforecast():
    """
    Apply a mid-day reforecast to forecast and staffing requirement intervals.

    POST JSON:
      lob: string (required)
      date: "YYYY-MM-DD" (required)
      intervals: list of {time, reforecast_offered, reforecast_aht,
                          reforecast_agents, is_actual}

    Updates both ForecastInterval (volume/AHT) and
    RequirementInterval (agents_required) for future intervals.
    """
    from app.models import db, RequirementInterval, ForecastInterval, PlanningUnit
    from app.forecasting.engine import _resolve_pu_by_name

    try:
        payload = request.get_json(silent=True) or {}
        lob = payload.get("lob", "").strip()
        date_str = payload.get("date", "")
        intervals = payload.get("intervals", [])

        if not lob or not date_str or not intervals:
            return jsonify({"success": False, "error": "Missing lob, date, or intervals"})

        target_date = datetime.date.fromisoformat(date_str)
        unit = _resolve_pu_by_name(lob)
        if not unit:
            return jsonify({"success": False, "error": f"LOB '{lob}' not found"})

        updated = 0
        for iv in intervals:
            if iv.get("is_actual"):
                continue  # Don't overwrite actuals

            slot = iv.get("time", "")
            agents = iv.get("reforecast_agents", 0)
            offered = iv.get("reforecast_offered", 0)
            aht = iv.get("reforecast_aht", 0)
            if not slot:
                continue

            # Build the timestamp for this interval
            ts = datetime.datetime.combine(
                target_date,
                datetime.time(int(slot[:2]), int(slot[3:5]))
            )

            # Update forecast interval (call volume + AHT)
            fc = ForecastInterval.query.filter_by(
                planning_unit_id=unit.id,
                timestamp=ts,
            ).first()
            if fc:
                fc.offered = round(offered, 2)
                fc.aht = round(aht, 2)
                fc.source = "reforecast"

            # Update requirement interval (staffing)
            req = RequirementInterval.query.filter_by(
                planning_unit_id=unit.id,
                timestamp=ts,
            ).first()

            if req:
                req.agents_required = round(agents, 2)
                req.source = "reforecast"
                updated += 1
            else:
                db.session.add(RequirementInterval(
                    planning_unit_id=unit.id,
                    timestamp=ts,
                    agents_required=round(agents, 2),
                    source="reforecast",
                ))
                updated += 1

        db.session.commit()
        log.info("Applied reforecast for %s on %s: %d intervals updated", lob, date_str, updated)

        return jsonify({"success": True, "updated": updated})

    except Exception as e:
        db.session.rollback()
        log.exception("Apply reforecast error")
        return jsonify({"success": False, "error": str(e)})


# ══════════════════════════════════════════════════════════════
# Forecast Scenarios — save, list, delete, push-to-requirements
# ══════════════════════════════════════════════════════════════

@forecasting_bp.route("/scenarios", methods=["POST"])
@supervisor_required
def list_scenarios():
    """List saved forecast scenarios for a LOB + year."""
    from app.models import ForecastScenario, PlanningUnit, org_scope_pu
    user = get_current_user()

    if user and user.get("is_demo"):
        return jsonify(success=True, scenarios=_demo_scenarios())

    payload = request.get_json(silent=True) or {}
    lob = payload.get("lob", "").strip()
    from datetime import datetime as dt
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo
    year = int(payload.get("year", dt.now(ZoneInfo(_get_tz())).year))

    if not lob:
        return jsonify(success=True, scenarios=[])

    from app.data_source import normalize_lob
    lob_n = normalize_lob(lob)
    unit = org_scope_pu().filter_by(name=lob_n).first()
    if not unit:
        return jsonify(success=True, scenarios=[])

    rows = ForecastScenario.query.filter_by(
        planning_unit_id=unit.id, year=year
    ).order_by(ForecastScenario.created_at.desc()).all()

    return jsonify(success=True, scenarios=[s.to_dict() for s in rows])


@forecasting_bp.route("/scenarios/save", methods=["POST"])
@supervisor_required
def save_scenario():
    """Save current forecast settings as a named scenario."""
    from app.models import db, ForecastScenario, PlanningUnit, org_scope_pu
    dg = _demo_guard()
    if dg:
        return dg

    payload = request.get_json(silent=True) or {}
    lob = payload.get("lob", "").strip()
    name = payload.get("name", "").strip()
    scenario_type = payload.get("scenario_type", "regular")
    if not lob or not name:
        return jsonify(success=False, error="LOB and name are required")

    from app.data_source import normalize_lob
    from datetime import datetime as dt
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo

    year = int(payload.get("year", dt.now(ZoneInfo(_get_tz())).year))
    lob_n = normalize_lob(lob)
    unit = org_scope_pu().filter_by(name=lob_n).first()
    if not unit:
        unit = PlanningUnit(name=lob_n)
        db.session.add(unit)
        db.session.flush()

    # Check if scenario with same name + type + year already exists for this LOB
    existing = ForecastScenario.query.filter_by(
        planning_unit_id=unit.id, name=name, year=year
    ).first()

    if existing:
        # Update existing
        existing.scenario_type = scenario_type
        existing.method = payload.get("method", existing.method)
        existing.interval_minutes = int(payload.get("interval_minutes", existing.interval_minutes))
        existing.historical_days = int(payload.get("historical_days", existing.historical_days))
        existing.forecast_days = int(payload.get("forecast_days", existing.forecast_days))
        existing.service_level = float(payload.get("service_level", existing.service_level))
        existing.target_asa = float(payload.get("target_asa", existing.target_asa))
        existing.shrinkage = float(payload.get("shrinkage", existing.shrinkage))
        existing.notes = payload.get("notes", existing.notes)
        db.session.commit()
        return jsonify(success=True, scenario=existing.to_dict(), updated=True)

    scenario = ForecastScenario(
        planning_unit_id=unit.id,
        name=name,
        scenario_type=scenario_type,
        method=payload.get("method", "weighted"),
        interval_minutes=int(payload.get("interval_minutes", 30)),
        historical_days=int(payload.get("historical_days", 90)),
        forecast_days=int(payload.get("forecast_days", 90)),
        service_level=float(payload.get("service_level", 0.80)),
        target_asa=float(payload.get("target_asa", 30)),
        shrinkage=float(payload.get("shrinkage", 0.30)),
        year=year,
        notes=payload.get("notes", ""),
    )
    db.session.add(scenario)
    db.session.commit()
    return jsonify(success=True, scenario=scenario.to_dict(), updated=False)


@forecasting_bp.route("/scenarios/delete", methods=["POST"])
@supervisor_required
def delete_scenario():
    """Delete a saved scenario."""
    from app.models import db, ForecastScenario, org_get
    dg = _demo_guard()
    if dg:
        return dg

    payload = request.get_json(silent=True) or {}
    sid = payload.get("id")
    if not sid:
        return jsonify(success=False, error="Scenario ID required")

    scenario = org_get(ForecastScenario, int(sid), allow_none=True)
    if not scenario:
        return jsonify(success=False, error="Scenario not found")

    db.session.delete(scenario)
    db.session.commit()
    return jsonify(success=True)


@forecasting_bp.route("/scenarios/push", methods=["POST"])
@supervisor_required
def push_scenario():
    """Push a saved scenario to staffing requirements.

    Re-runs generate + Erlang C with the scenario's saved settings,
    then marks it as the active scenario.
    """
    from app.models import db, ForecastScenario, PlanningUnit, org_get
    dg = _demo_guard()
    if dg:
        return dg

    payload = request.get_json(silent=True) or {}
    sid = payload.get("id")
    if not sid:
        return jsonify(success=False, error="Scenario ID required")

    scenario = org_get(ForecastScenario, int(sid), allow_none=True)
    if not scenario:
        return jsonify(success=False, error="Scenario not found")

    unit = org_get(PlanningUnit, scenario.planning_unit_id, allow_none=True)
    if not unit:
        return jsonify(success=False, error="Planning unit not found")

    # Re-generate forecast using scenario settings (including SL/ASA/shrinkage)
    from app.forecasting.engine import generate_and_save_forecast
    result = generate_and_save_forecast(
        unit.name,
        method=scenario.method,
        historical_days=scenario.historical_days,
        forecast_days=scenario.forecast_days,
        service_level_target=scenario.service_level,
        target_asa=scenario.target_asa,
        shrinkage=scenario.shrinkage,
    )

    if not result.get("ok"):
        return jsonify(success=False, error=result.get("error", "Generation failed"))

    # Mark this scenario as active, unmark others for same LOB+year
    ForecastScenario.query.filter_by(
        planning_unit_id=unit.id, year=scenario.year
    ).update({"is_active": False})
    scenario.is_active = True
    db.session.commit()

    return jsonify(success=True, message=f"'{scenario.name}' pushed to requirements",
                   scenario=scenario.to_dict())


def _demo_scenarios():
    """Return demo scenario data."""
    return [
        {"id": 1, "lob_name": "Sales Support", "name": "Regular Forecast",
         "scenario_type": "regular", "method": "weighted", "interval_minutes": 30,
         "historical_days": 90, "forecast_days": 90, "service_level": 0.80,
         "target_asa": 30, "shrinkage": 0.30, "is_active": True, "year": 2026,
         "notes": "", "created_at": "2026-09-15T10:00:00", "updated_at": "2026-09-15T10:00:00"},
        {"id": 2, "lob_name": "Sales Support", "name": "Operational Forecast",
         "scenario_type": "operational", "method": "holt_winters", "interval_minutes": 30,
         "historical_days": 60, "forecast_days": 30, "service_level": 0.85,
         "target_asa": 20, "shrinkage": 0.25, "is_active": False, "year": 2026,
         "notes": "Short-term operational planning", "created_at": "2026-09-20T14:00:00", "updated_at": "2026-09-20T14:00:00"},
        {"id": 3, "lob_name": "Sales Support", "name": "Strategic Forecast",
         "scenario_type": "strategic", "method": "ml_gradient_boosting", "interval_minutes": 30,
         "historical_days": 180, "forecast_days": 365, "service_level": 0.80,
         "target_asa": 30, "shrinkage": 0.30, "is_active": False, "year": 2026,
         "notes": "Long-range strategic planning", "created_at": "2026-09-25T09:00:00", "updated_at": "2026-09-25T09:00:00"},
    ]


# ═══════════════════════════════════════════════════════════════
# EXCEL EXPORT — two-sheet workbook (Daily Summary + Intervals)
# ═══════════════════════════════════════════════════════════════

@forecasting_bp.route("/export", methods=["POST"])
@supervisor_required
def export_forecast():
    """Generate an .xlsx with two sheets:
    1) Daily Summary — date, offered, AHT, agents required (full year or range)
    2) Interval — 30-min intraday breakdown for a selected date
    """
    import io
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    try:
        payload = request.get_json(silent=True) or {}
        lobs = payload.get("lobs", [])
        year = int(payload.get("year", datetime.datetime.now().year))
        interval_date_str = payload.get("date", "")

        if not lobs:
            return jsonify({"success": False, "error": "No LOBs selected"}), 400

        user = get_current_user()
        is_demo = user and user.get("is_demo")

        wb = Workbook()

        # ── Styles ──
        hdr_font = Font(name="Arial", bold=True, size=10, color="FFFFFF")
        hdr_fill = PatternFill(start_color="2E5F8A", end_color="2E5F8A", fill_type="solid")
        hdr_align = Alignment(horizontal="center", vertical="center")
        thin_border = Border(
            bottom=Side(style="thin", color="D9D9D9"),
        )
        num_fmt_int = '#,##0'
        num_fmt_dec = '#,##0.0'

        def style_header(ws, col_count):
            for col in range(1, col_count + 1):
                cell = ws.cell(row=1, column=col)
                cell.font = hdr_font
                cell.fill = hdr_fill
                cell.alignment = hdr_align

        def auto_width(ws):
            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    if cell.value:
                        max_len = max(max_len, len(str(cell.value)))
                ws.column_dimensions[col_letter].width = min(max_len + 3, 25)

        # ══════════════════════════════════════
        # Sheet 1: Daily Summary
        # ══════════════════════════════════════
        ws_daily = wb.active
        ws_daily.title = "Daily Summary"
        ws_daily.append(["Date", "LOB", "Offered", "AHT (sec)", "Agents Required", "Type"])
        style_header(ws_daily, 6)

        from app.models import (db, ForecastInterval, RequirementInterval,
                                PlanningUnit, IntervalActual, org_scope_pu)
        from sqlalchemy import func as sa_func

        start_dt = datetime.datetime(year, 1, 1)
        end_dt = datetime.datetime(year, 12, 31, 23, 59, 59)
        today = date.today()

        for lob_name in lobs:
            unit = org_scope_pu().filter(
                sa_func.lower(PlanningUnit.name) == lob_name.lower()
            ).first()
            if not unit:
                continue

            # Actuals (historical)
            actuals_pu_id = unit.parent_id if unit.parent_id else unit.id
            hist_rows = (
                IntervalActual.query
                .filter(IntervalActual.planning_unit_id == actuals_pu_id,
                        IntervalActual.timestamp >= start_dt,
                        IntervalActual.timestamp <= end_dt)
                .with_entities(
                    sa_func.cast(IntervalActual.timestamp, db.Date).label("dt"),
                    sa_func.sum(IntervalActual.offered).label("offered"),
                    sa_func.sum(IntervalActual.offered * IntervalActual.aht_secs).label("aht_w"),
                )
                .group_by(sa_func.cast(IntervalActual.timestamp, db.Date))
                .all()
            )
            hist_map = {}
            for row in hist_rows:
                d_str = str(row.dt)
                total_off = int(row.offered or 0)
                hist_map[d_str] = {
                    "offered": total_off,
                    "aht": round(float(row.aht_w or 0) / total_off) if total_off > 0 else 0,
                }

            # Forecast
            fc_rows = (
                ForecastInterval.query
                .filter(ForecastInterval.planning_unit_id == unit.id,
                        ForecastInterval.timestamp >= start_dt,
                        ForecastInterval.timestamp <= end_dt)
                .with_entities(
                    sa_func.cast(ForecastInterval.timestamp, db.Date).label("dt"),
                    sa_func.sum(ForecastInterval.offered).label("offered"),
                    sa_func.avg(ForecastInterval.aht).label("aht"),
                )
                .group_by(sa_func.cast(ForecastInterval.timestamp, db.Date))
                .all()
            )
            fc_map = {}
            for row in fc_rows:
                d_str = str(row.dt)
                fc_map[d_str] = {
                    "offered": round(float(row.offered or 0)),
                    "aht": round(float(row.aht or 0)),
                }

            # Requirements
            req_rows = (
                RequirementInterval.query
                .filter(RequirementInterval.planning_unit_id == unit.id,
                        RequirementInterval.timestamp >= start_dt,
                        RequirementInterval.timestamp <= end_dt)
                .with_entities(
                    sa_func.cast(RequirementInterval.timestamp, db.Date).label("dt"),
                    sa_func.avg(RequirementInterval.agents_required).label("avg_req"),
                )
                .group_by(sa_func.cast(RequirementInterval.timestamp, db.Date))
                .all()
            )
            req_map = {str(r.dt): round(float(r.avg_req or 0), 1) for r in req_rows}

            all_dates = sorted(set(list(hist_map.keys()) + list(fc_map.keys())))
            for d_str in all_dates:
                is_hist = d_str <= today.isoformat()
                h = hist_map.get(d_str)
                f = fc_map.get(d_str)
                if is_hist and h:
                    offered, aht = h["offered"], h["aht"]
                    dtype = "Actual"
                elif f:
                    offered, aht = f["offered"], f["aht"]
                    dtype = "Forecast"
                else:
                    continue
                agents_req = req_map.get(d_str, 0)
                ws_daily.append([d_str, lob_name, offered, aht, agents_req, dtype])

        auto_width(ws_daily)
        # Freeze header
        ws_daily.freeze_panes = "A2"

        # ══════════════════════════════════════
        # Sheet 2: Interval Breakdown (all dates in range)
        # ══════════════════════════════════════
        ws_interval = wb.create_sheet("Interval Breakdown")
        ws_interval.append(["Date", "Time", "LOB", "Actual Offered", "Forecast Offered",
                            "Actual AHT", "Forecast AHT", "Agents Required", "Agents Scheduled"])
        style_header(ws_interval, 9)

        # Collect all dates that have data (from the daily summary)
        all_export_dates = sorted(set(
            str(r[2]) for r in ws_daily.iter_rows(min_row=2, values_only=True) if r[0]
        )) if ws_daily.max_row > 1 else []
        # iter_rows gives (date, lob, offered, ...) — column 0 is the date string
        # Actually let's just collect from the daily data we already built
        _daily_dates = set()
        for row_idx in range(2, ws_daily.max_row + 1):
            d_val = ws_daily.cell(row=row_idx, column=1).value
            if d_val:
                _daily_dates.add(str(d_val))
        all_export_dates = sorted(_daily_dates)

        from app.models import Schedule, Employee, EmployeePlanningUnit, org_scope_emp

        for lob_name in lobs:
            unit = org_scope_pu().filter(
                sa_func.lower(PlanningUnit.name) == lob_name.lower()
            ).first()
            if not unit:
                continue

            actuals_pu_id = unit.parent_id if unit.parent_id else unit.id

            # Pre-load employee IDs for schedule lookup (once per LOB)
            emp_ids = []
            try:
                direct_emp_ids = {e.id for e in org_scope_emp().filter(
                    Employee.planning_unit_id == unit.id, Employee.status == "Active").all()}
                assigned_emp_ids = {epu.employee_id for epu in EmployeePlanningUnit.query.filter(
                    EmployeePlanningUnit.planning_unit_id == unit.id).all()}
                emp_ids = list(direct_emp_ids | assigned_emp_ids)
            except Exception:
                pass

            # Bulk-load all interval data for the full date range (much faster than per-day queries)
            all_actuals = {}  # date_str -> {time -> {offered, aht}}
            for row in IntervalActual.query.filter(
                IntervalActual.planning_unit_id == actuals_pu_id,
                IntervalActual.timestamp >= start_dt,
                IntervalActual.timestamp <= end_dt,
            ).all():
                d_str = row.timestamp.strftime("%Y-%m-%d")
                t = row.timestamp.strftime("%H:%M")
                day_map = all_actuals.setdefault(d_str, {})
                off = float(row.offered or 0)
                aht = float(row.aht_secs or 0)
                if t in day_map:
                    prev = day_map[t]
                    new_off = prev["offered"] + off
                    new_aht = (prev["offered"] * prev["aht"] + off * aht) / new_off if new_off > 0 else 0
                    day_map[t] = {"offered": round(new_off, 1), "aht": round(new_aht, 1)}
                else:
                    day_map[t] = {"offered": round(off, 1), "aht": round(aht, 1)}

            all_forecasts = {}  # date_str -> {time -> {offered, aht}}
            for row in ForecastInterval.query.filter(
                ForecastInterval.planning_unit_id == unit.id,
                ForecastInterval.timestamp >= start_dt,
                ForecastInterval.timestamp <= end_dt,
            ).all():
                d_str = row.timestamp.strftime("%Y-%m-%d")
                t = row.timestamp.strftime("%H:%M")
                all_forecasts.setdefault(d_str, {})[t] = {
                    "offered": round(float(row.offered or 0), 1),
                    "aht": round(float(row.aht or 0), 1),
                }

            all_requirements = {}  # date_str -> {time -> agents_required}
            for row in RequirementInterval.query.filter(
                RequirementInterval.planning_unit_id == unit.id,
                RequirementInterval.timestamp >= start_dt,
                RequirementInterval.timestamp <= end_dt,
            ).all():
                d_str = row.timestamp.strftime("%Y-%m-%d")
                t = row.timestamp.strftime("%H:%M")
                all_requirements.setdefault(d_str, {})[t] = round(float(row.agents_required or 0), 1)

            # Bulk-load all schedules for the year
            all_sched_maps = {}  # date_str -> {time -> count}
            if emp_ids:
                try:
                    scheds = Schedule.query.filter(
                        Schedule.schedule_date >= start_dt.date(),
                        Schedule.schedule_date <= end_dt.date(),
                        Schedule.status == "scheduled",
                        db.or_(
                            Schedule.planning_unit_id == unit.id,
                            db.and_(Schedule.planning_unit_id.is_(None),
                                    Schedule.employee_id.in_(emp_ids)),
                        ),
                    ).all()
                    for s in scheds:
                        if not s.shift_start or not s.shift_end:
                            continue
                        d_str = s.schedule_date.isoformat()
                        smap = all_sched_maps.setdefault(d_str, {})
                        t_cur = datetime.datetime.combine(s.schedule_date, s.shift_start)
                        t_end = datetime.datetime.combine(s.schedule_date, s.shift_end)
                        if t_end <= t_cur:
                            t_end += datetime.timedelta(days=1)
                        while t_cur < t_end:
                            slot = t_cur.strftime("%H:%M")
                            smap[slot] = smap.get(slot, 0) + 1
                            t_cur += datetime.timedelta(minutes=30)
                except Exception:
                    pass

            # Write rows for each date
            for d_str in all_export_dates:
                actual_map = all_actuals.get(d_str, {})
                fc_map = all_forecasts.get(d_str, {})
                rq_map = all_requirements.get(d_str, {})
                sched_map = all_sched_maps.get(d_str, {})

                all_times = sorted(set(list(actual_map.keys()) + list(fc_map.keys())))
                if not all_times:
                    continue
                for t in all_times:
                    a = actual_map.get(t)
                    f = fc_map.get(t)
                    ws_interval.append([
                        d_str, t, lob_name,
                        a["offered"] if a else "",
                        f["offered"] if f else "",
                        a["aht"] if a else "",
                        f["aht"] if f else "",
                        rq_map.get(t, ""),
                        sched_map.get(t, ""),
                    ])

        auto_width(ws_interval)
        ws_interval.freeze_panes = "A2"

        # Save to buffer
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        fname = f"forecast_{'+'.join(lobs)}_{year}.xlsx"
        return send_file(buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         as_attachment=True, download_name=fname)

    except Exception as e:
        log.exception("Forecast export error")
        return jsonify({"success": False, "error": str(e)}), 500

