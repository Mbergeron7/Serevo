"""
routes/data_import.py — CSV / Excel bulk upload + Google Sheet sync
===================================================================
Allows admins to upload CSV or Excel files to populate the database
tables (employees, forecast, requirements, accommodations, PTO,
activities, contracts, planning units).

Supports flexible column mapping: each upload type has a set of known
aliases so client files with different header names are auto-matched.
Users can also manually map columns and save the mapping as a reusable
schema profile.
"""

import io
import csv
import json
import os
import logging
import tempfile
import threading
import uuid
from datetime import date, datetime

from flask import (Blueprint, render_template, request, redirect,
                   url_for, jsonify, session)
from app.auth import admin_required, get_current_user

log = logging.getLogger("serevo.data_import")

data_import_bp = Blueprint("data_import", __name__, url_prefix="/data")


# In-memory job store for background imports (safe with 1 worker)
_import_jobs = {}  # job_id -> {"status": "running"|"complete"|"failed", "result": {...}}


# ── Column alias registry ─────────────────────────────────────
# Maps each internal field name to a list of common aliases that
# clients might use in their CSV/Excel headers.
COLUMN_ALIASES = {
    # ── Employees ──
    "Employee ID":      ["employee id", "emp id", "empid", "agent id", "agentid",
                         "employee number", "emp number", "staff id", "badge",
                         "badge number", "id", "person id"],
    "First Name":       ["first name", "firstname", "given name", "prénom", "fname",
                         "first", "forename"],
    "Last Name":        ["last name", "lastname", "surname", "family name", "nom",
                         "lname", "last"],
    "Status":           ["status", "employment status", "emp status", "active",
                         "state"],
    "LOB":              ["lob", "line of business", "business line", "department",
                         "dept", "queue", "skill group", "team"],
    "Planning Unit":    ["planning unit", "pu", "organisational unit", "org unit",
                         "unit", "site", "location", "center", "centre"],
    "All Skills":       ["all skills", "skills", "skill list", "competencies",
                         "qualifications"],
    "All Selections":   ["all selections", "selections", "selection list",
                         "groups", "employee groups"],
    "Email":            ["email", "e-mail", "email address", "mail"],
    "Address Email":    ["address email", "work email", "corporate email",
                         "business email"],
    "Contract Type":    ["contract type", "employment type", "work type",
                         "position type"],
    "External ID 1":    ["external id 1", "ext id 1", "external id", "ext id",
                         "external identifier", "system id",
                         "current id"],
    "External ID 2":    ["external id 2", "ext id 2", "secondary id",
                         "alt id", "alternate id", "personnel #",
                         "personnel number"],
    "Languages":        ["languages", "language", "langs", "spoken languages"],
    "Contract":         ["contract", "contract name", "contract template",
                         "work agreement"],
    "Weekly Hours":     ["weekly hours", "hours per week", "contracted hours",
                         "weekly contracted hours"],
    "Days Per Week":    ["days per week", "work days", "working days",
                         "contracted days"],
    "Hours Per Day":    ["hours per day", "daily hours", "shift length"],
    "Timezone":         ["timezone", "time zone", "tz"],
    "Team Lead":        ["team lead", "team leader", "supervisor", "manager",
                         "tl", "lead"],
    "Schedule Excluded": ["schedule excluded", "excluded", "exclude from schedule",
                          "no schedule"],
    "Start Date":       ["start date", "hire date", "date hired", "join date",
                         "employment start", "start"],
    "End Date":         ["end date", "termination date", "leave date",
                         "separation date", "end"],
    "Title":            ["title", "job title", "position", "role"],

    # ── Forecast / Actuals ──
    "Timestamp":        ["timestamp", "datetime", "date time",
                         "interval", "interval start", "period"],
    "Date":             ["date", "call date", "interval date"],
    "Time":             ["time", "interval time", "start time"],
    "Offered":          ["offered", "calls offered", "contacts offered",
                         "volume", "inbound"],
    "AHT":              ["aht", "average handle time", "avg handle time",
                         "handle time"],

    # ── Requirements ──
    "Agents Required":  ["agents required", "required", "fte required",
                         "headcount required", "staffing requirement", "req"],

    # ── Accommodations ──
    "Employee":         ["employee", "employee name", "name", "agent",
                         "agent name", "staff"],
    "Shift Start":      ["shift start", "start time", "shift begin"],
    "Shift End":        ["shift end", "end time", "shift finish"],
    "Notes":            ["notes", "note", "comments", "remarks"],
    "Mon":              ["mon", "monday"],
    "Tue":              ["tue", "tuesday", "tues"],
    "Wed":              ["wed", "wednesday"],
    "Thu":              ["thu", "thursday", "thur", "thurs"],
    "Fri":              ["fri", "friday"],
    "Sat":              ["sat", "saturday"],
    "Sun":              ["sun", "sunday"],

    # ── PTO ──
    "Type":             ["type", "pto type", "leave type", "absence type",
                         "time off type"],
    "Note":             ["note", "reason", "description"],

    # ── Actuals ──
    "Answered":         ["answered", "calls answered", "handled"],
    "Answered Within":  ["answered within", "answered within sl",
                         "answered wi", "answered_wi",
                         "service level", "sl answered"],
    "Abandoned":        ["abandoned", "calls abandoned", "abn"],
    "Rolled":           ["rolled", "overflowed", "transferred"],
    "ASA":              ["asa", "avg speed answer", "average speed of answer"],
    "Max Queued":       ["max queued", "max in queue", "peak queue"],

    # ── Agent Status ──
    "Start":            ["start", "start time", "event start"],
    "End":              ["end", "end time", "event end"],

    # ── Activities / Segment Codes ──
    "Code":             ["code", "activity code", "segment code", "act code",
                         "id"],
    "Label":            ["label", "name", "activity name", "description",
                         "display name"],
    "Color":            ["color", "colour", "hex color", "display color"],
    "Activity Type":    ["activity type", "type", "act type"],
    "Activity Category":["activity category", "category", "act category"],
    "Is Productive":    ["is productive", "productive"],
    "Is Paid":          ["is paid", "paid"],
    "Official Name":    ["official name", "full name"],
    "Abbreviation":     ["abbreviation", "abbrev", "abbr", "short name"],
    "Shortcut":         ["shortcut", "key", "hotkey"],
    "External IDs":     ["external ids", "ext ids", "external identifiers"],
    "Parent Code":      ["parent code", "parent", "parent activity"],
    "Is Multi-Activity":["is multi-activity", "multi activity", "multi-activity"],
    "Is Replaceable":   ["is replaceable", "replaceable"],
    "Is Plannable":     ["is plannable", "plannable"],
    "Importance":       ["importance", "weight"],
    "Priority":         ["priority", "rank"],
    "Is Requestable":   ["is requestable", "requestable"],
    "Is Exchangeable":  ["is exchangeable", "exchangeable", "swappable"],
    "Allow Full Day":   ["allow full day", "full day"],
    "Can Be Day Status":["can be day status", "day status"],
    "Offset Mins":      ["offset mins", "offset minutes", "offset"],
    "Duration Mins":    ["duration mins", "duration minutes", "duration"],
    "Is Flexible":      ["is flexible", "flexible"],
    "Window Start Mins":["window start mins", "window start"],
    "Window End Mins":  ["window end mins", "window end"],

    # ── Contracts ──
    "Name":             ["name", "contract name", "template name"],
    "Days Per Week":    ["days per week", "work days per week"],
    "Workdays Calculation": ["workdays calculation", "workday calc"],
    "Daily Hours Min":  ["daily hours min", "min daily hours"],
    "Daily Hours Target": ["daily hours target", "target daily hours"],
    "Daily Hours Max":  ["daily hours max", "max daily hours"],
    "Weekly Hours Min": ["weekly hours min", "min weekly hours"],
    "Weekly Hours Target": ["weekly hours target", "target weekly hours"],
    "Weekly Hours Max": ["weekly hours max", "max weekly hours"],
    "Monthly Hours Max": ["monthly hours max", "max monthly hours"],
    "Break Duration Mins": ["break duration mins", "break duration",
                            "break minutes"],
    "Break After Hours": ["break after hours", "break threshold"],
    "Lunch Duration Mins": ["lunch duration mins", "lunch duration",
                            "lunch minutes"],
    "Overtime Eligible": ["overtime eligible", "ot eligible", "overtime"],
    "Min Rest Hours":   ["min rest hours", "rest period", "rest hours"],
    "Max Consecutive Days": ["max consecutive days", "consecutive days"],
    "Min Days Per Week": ["min days per week", "min working days"],
    "Max Days Per Week": ["max days per week", "max working days"],
    "Min Days Off Per Week": ["min days off per week", "days off"],
    "Max Night Shifts Week": ["max night shifts week", "weekly night shifts"],
    "Max Night Shifts Month": ["max night shifts month", "monthly night shifts"],

    # ── Planning Units ──
    "Description":      ["description", "desc"],
    "Is Active":        ["is active", "active", "enabled"],
    "Mon Open":         ["mon open", "monday open"],
    "Mon Close":        ["mon close", "monday close"],
    "Tue Open":         ["tue open", "tuesday open"],
    "Tue Close":        ["tue close", "tuesday close"],
    "Wed Open":         ["wed open", "wednesday open"],
    "Wed Close":        ["wed close", "wednesday close"],
    "Thu Open":         ["thu open", "thursday open"],
    "Thu Close":        ["thu close", "thursday close"],
    "Fri Open":         ["fri open", "friday open"],
    "Fri Close":        ["fri close", "friday close"],
    "Sat Open":         ["sat open", "saturday open"],
    "Sat Close":        ["sat close", "saturday close"],
    "Sun Open":         ["sun open", "sunday open"],
    "Sun Close":        ["sun close", "sunday close"],

    # ── Planning Unit dates ──
    "Planning Unit Start Date": ["planning unit start date", "pu start date",
                                  "pu start", "unit start date"],
    "Planning Unit End Date":   ["planning unit end date", "pu end date",
                                  "pu end", "unit end date"],

    # ── Skill dates ──
    "Skill Start":      ["skill start", "latest skill start", "skill date"],
    "Skill End":        ["skill end", "latest skill end"],
    "Latest Skill Name":["latest skill name", "current skill", "primary skill"],
}


def _auto_match_columns(file_headers, upload_type):
    """Auto-match file headers to internal fields using the alias registry.

    Returns a dict: {file_header: internal_field_or_None}
    """
    type_info = UPLOAD_TYPES[upload_type]
    all_fields = type_info["required"] + type_info["optional"]

    # Build reverse lookup: alias → internal field (only for fields in this type)
    alias_to_field = {}
    for field in all_fields:
        # The field name itself is always an alias
        alias_to_field[field.lower().replace("_", " ")] = field
        if field in COLUMN_ALIASES:
            for alias in COLUMN_ALIASES[field]:
                alias_to_field[alias.lower()] = field

    matched = {}
    used_fields = set()  # prevent two headers mapping to the same field

    for header in file_headers:
        norm = header.strip().lower().replace("_", " ")
        field = alias_to_field.get(norm)
        if field and field not in used_fields:
            matched[header] = field
            used_fields.add(field)
        else:
            matched[header] = None  # unmatched

    return matched


def _demo_guard():
    """Return a mock-success JSON response if the current user is a demo user, else None."""
    from app.auth import get_current_user
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify(success=True, demo=True,
                       message="Changes are not saved in demo mode.",
                       imported=0, total=0, skipped=0, errors=[])
    return None


# ── Column mappings per upload type ──────────────────────────
UPLOAD_TYPES = {
    "employees": {
        "label": "Employees",
        "required": ["Employee ID", "First Name", "Last Name"],
        "optional": ["Status", "LOB", "All Skills", "Skill Start", "Skill End",
                      "Latest Skill Start", "Latest Skill Name", "Latest Skill End",
                      "Start Date", "End Date",
                      "Planning Unit", "Planning Unit Start Date", "Planning Unit End Date",
                      "All Selections",
                      "Contract Type", "Contract", "Contract Start", "Contract End",
                      "Email", "Address Email",
                      "External ID 1", "External ID 2", "Languages",
                      "Weekly Hours", "Days Per Week", "Hours Per Day",
                      "Timezone", "Team Lead", "Schedule Excluded",
                      "Title", "Personnel #", "Current ID",
                      "Auto Shift Assignment", "Deleted", "Color",
                      "Schedule Position", "Birth Place", "Birth Date",
                      "Address Street", "Address City", "Address Zipcode",
                      "Address Country", "Address Phone", "Address Phone Alt",
                      "Address Email Alt"],
    },
    "forecast": {
        "label": "Forecast Data",
        "required": ["LOB", "Offered", "AHT"],
        "optional": ["Timestamp", "Date", "Time"],
    },
    "requirements": {
        "label": "Requirements Data",
        "required": ["Timestamp", "LOB", "Agents Required"],
        "optional": [],
    },
    "accommodations": {
        "label": "Accommodations",
        "required": ["Employee"],
        "optional": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun",
                      "Shift Start", "Shift End", "Notes"],
    },
    "pto": {
        "label": "PTO / Time Off",
        "required": ["Employee", "Start Date", "End Date"],
        "optional": ["Type", "Note"],
    },
    "actuals": {
        "label": "Call Actuals (ACD intervals)",
        "required": ["LOB", "Offered"],
        "optional": ["Timestamp", "Date", "Time", "Answered", "Answered Within",
                      "Abandoned", "Rolled", "ASA", "AHT", "Max Queued"],
    },
    "agent_status": {
        "label": "Agent Status Events",
        "required": ["Employee ID", "Status", "Start"],
        "optional": ["End"],
    },
    "activities": {
        "label": "Activities / Segment Codes",
        "required": ["Code", "Label"],
        "optional": ["Color", "Activity Type", "Activity Category", "Is Productive", "Is Paid",
                      "Official Name", "Abbreviation", "Shortcut", "External IDs",
                      "Parent Code", "Is Multi-Activity",
                      "Is Replaceable", "Is Plannable", "Importance", "Priority",
                      "Is Requestable", "Is Exchangeable", "Allow Full Day",
                      "Can Be Day Status", "Offset Mins", "Duration Mins",
                      "Is Flexible", "Window Start Mins", "Window End Mins"],
    },
    "contracts": {
        "label": "Contracts",
        "required": ["Name"],
        "optional": ["Abbreviation", "Color", "Contract Type", "Days Per Week",
                      "Workdays Calculation",
                      "Daily Hours Min", "Daily Hours Target", "Daily Hours Max",
                      "Weekly Hours Min", "Weekly Hours Target", "Weekly Hours Max",
                      "Monthly Hours Max",
                      "Break Duration Mins", "Break After Hours",
                      "Lunch Duration Mins", "Overtime Eligible",
                      "Min Rest Hours", "Max Consecutive Days",
                      "Min Days Per Week", "Max Days Per Week",
                      "Min Days Off Per Week", "Max Night Shifts Week",
                      "Max Night Shifts Month"],
    },
    "planning_units": {
        "label": "Planning Units",
        "required": ["Name"],
        "optional": ["Description", "Timezone", "Is Active",
                      "Mon Open", "Mon Close", "Tue Open", "Tue Close",
                      "Wed Open", "Wed Close", "Thu Open", "Thu Close",
                      "Fri Open", "Fri Close", "Sat Open", "Sat Close",
                      "Sun Open", "Sun Close"],
    },
}


@data_import_bp.route("/")
@admin_required
def index():
    user = get_current_user()
    if user and user.get("is_demo"):
        return render_template("data_import/index.html",
            user=user, upload_types=UPLOAD_TYPES, recent_uploads=[])
    from app.models import DataUpload, org_scope
    recent = org_scope(DataUpload.query, DataUpload).order_by(DataUpload.created_at.desc()).limit(20).all()
    return render_template("data_import/index.html",
        user=user,
        upload_types=UPLOAD_TYPES,
        recent_uploads=recent,
    )


@data_import_bp.route("/manual")
@admin_required
def manual_entry():
    user = get_current_user()
    return render_template("data_import/manual_entry.html", user=user)


@data_import_bp.route("/bulk-actuals")
@admin_required
def bulk_actuals_page():
    user = get_current_user()
    return render_template("data_import/bulk_actuals.html", user=user)


@data_import_bp.route("/cleanup-upload-dupes", methods=["POST"])
@admin_required
def cleanup_upload_dupes():
    """Remove upload-sourced actuals for dates that also have sheet-sourced data."""
    from app.models import db, IntervalActual
    payload = request.get_json(silent=True) or {}
    start = payload.get("start_date", "2026-11-12")
    end = payload.get("end_date", "2026-11-14")
    deleted = IntervalActual.query.filter(
        IntervalActual.source == "upload",
        IntervalActual.route_id == "",
        IntervalActual.timestamp >= f"{start} 00:00:00",
        IntervalActual.timestamp < f"{end} 00:00:00",
    ).delete(synchronize_session=False)
    db.session.commit()
    return jsonify(success=True, deleted=deleted)


@data_import_bp.route("/upload/bulk-actuals", methods=["POST"])
@admin_required
def upload_bulk_actuals():
    """Step 1: Upload CSV and save raw to disk. Returns a job_id to process chunks."""
    dg = _demo_guard()
    if dg:
        return dg

    file = request.files.get("file")
    if not file:
        return jsonify(success=False, error="No file")

    # Save raw CSV to disk (much smaller than JSON conversion)
    job_id = uuid.uuid4().hex
    tmp_path = os.path.join(tempfile.gettempdir(), f"serevo_bulk_{job_id}.csv")
    file.save(tmp_path)

    mode = request.form.get("mode", "replace")  # "replace" or "add"

    # Count rows
    with open(tmp_path, encoding="utf-8-sig") as f:
        total = sum(1 for _ in f) - 1  # minus header

    _import_jobs[job_id] = {"status": "ready", "path": tmp_path, "total": total,
                            "offset": 0, "imported": 0, "skipped": 0, "mode": mode}
    return jsonify(success=True, job_id=job_id, total=total)


@data_import_bp.route("/upload/bulk-actuals/chunk/<job_id>", methods=["POST"])
@admin_required
def bulk_actuals_chunk(job_id):
    """Process one chunk of a bulk actuals import. Call repeatedly until done."""
    from app.models import db, IntervalActual, PlanningUnit
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    job = _import_jobs.get(job_id)
    if not job:
        return jsonify(success=False, error="Job not found")

    # Load rows from disk on first call
    if "_rows" not in job:
        path = job.get("path")
        if not path or not os.path.exists(path):
            return jsonify(success=False, error="Upload data expired — re-upload")
        with open(path, encoding="utf-8-sig") as f:
            job["_rows"] = list(csv.DictReader(f))
        os.remove(path)
        from app.models import org_scope_pu
        job["_pu_map"] = {pu.name.lower(): pu.id for pu in org_scope_pu().all()}

    rows = job["_rows"]
    pu_map = job["_pu_map"]
    offset = job["offset"]
    total = job["total"]
    CHUNK = 2000

    if offset >= total:
        result = {"success": True, "imported": job["imported"], "skipped": job["skipped"], "total": total}
        _import_jobs.pop(job_id, None)
        return jsonify(done=True, **result)

    def _parse_ts(date_str, time_str):
        date_str, time_str = date_str.strip(), time_str.strip()
        for fmt in ("%Y-%m-%d %I:%M:%S %p", "%Y-%m-%d %I:%M %p"):
            try: return datetime.strptime(f"{date_str} {time_str}", fmt)
            except ValueError: pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try: return datetime.strptime(f"{date_str} {time_str}", fmt)
            except ValueError: pass
        return None

    dedup = {}  # (pu_id, timestamp) → record, to avoid duplicate keys in batch
    chunk_imported = chunk_skipped = 0
    end = min(offset + CHUNK, total)

    for row in rows[offset:end]:
        lob = (row.get("LOB") or "").strip()
        pu_id = pu_map.get(lob.lower())
        if not pu_id:
            chunk_skipped += 1; continue
        ts = _parse_ts(row.get("Date", ""), row.get("Timestamp", ""))
        if not ts:
            chunk_skipped += 1; continue
        offered = int(float((row.get("Offered") or "0").strip() or "0"))
        aht_raw = (row.get("AHT") or "").strip()
        aht = float(aht_raw) if aht_raw else None
        key = (pu_id, ts)
        if key in dedup:
            # Sum duplicates
            dedup[key]["offered"] += offered
            dedup[key]["answered"] += offered
            dedup[key]["answered_within"] += offered
        else:
            dedup[key] = {
                "planning_unit_id": pu_id, "timestamp": ts,
                "offered": offered, "answered": offered, "answered_within": offered,
                "abandoned": 0, "rolled": 0, "aht_secs": aht, "asa_secs": None,
                "route_id": "", "source": "upload", "max_queued": None,
            }

    batch = list(dedup.values())
    import_mode = job.get("mode", "replace")
    # Also check if the chunk request body overrides mode
    chunk_payload = request.get_json(silent=True) or {}
    if chunk_payload.get("mode"):
        import_mode = chunk_payload["mode"]

    if batch:
        try:
            stmt = pg_insert(IntervalActual.__table__).values(batch)
            if import_mode == "add":
                # Add to existing: sum offered/answered, weighted-average AHT
                tbl = IntervalActual.__table__
                stmt = stmt.on_conflict_do_update(
                    constraint="uq_actual_unit_route_ts",
                    set_={
                        "offered": tbl.c.offered + stmt.excluded.offered,
                        "answered": tbl.c.answered + stmt.excluded.answered,
                        "answered_within": tbl.c.answered_within + stmt.excluded.answered_within,
                        # Weighted average AHT: (old_offered * old_aht + new_offered * new_aht) / total_offered
                        "aht_secs": db.case(
                            (tbl.c.offered + stmt.excluded.offered > 0,
                             (tbl.c.offered * db.func.coalesce(tbl.c.aht_secs, 0) +
                              stmt.excluded.offered * db.func.coalesce(stmt.excluded.aht_secs, 0)) /
                             (tbl.c.offered + stmt.excluded.offered)),
                            else_=stmt.excluded.aht_secs,
                        ),
                        "source": stmt.excluded.source,
                    })
            else:
                # Replace existing
                stmt = stmt.on_conflict_do_update(
                    constraint="uq_actual_unit_route_ts",
                    set_={"offered": stmt.excluded.offered, "answered": stmt.excluded.answered,
                           "answered_within": stmt.excluded.answered_within,
                           "aht_secs": stmt.excluded.aht_secs, "source": stmt.excluded.source})
            db.session.execute(stmt)
            db.session.commit()
            chunk_imported = len(batch)
        except Exception as e:
            db.session.rollback()
            log.exception("Bulk actuals chunk error")
            return jsonify(success=False, error=str(e))

    job["offset"] = end
    job["imported"] += chunk_imported
    job["skipped"] += chunk_skipped

    done = end >= total
    if done:
        _import_jobs.pop(job_id, None)

    return jsonify(success=True, done=done, imported=job["imported"],
                   skipped=job["skipped"], total=total, offset=end)


@data_import_bp.route("/upload", methods=["POST"])
@admin_required
def upload():
    """Legacy direct-import endpoint (backwards compatible).

    If the file headers match our expected columns exactly, imports
    immediately. Otherwise returns a mapping preview for the two-step
    flow.
    """
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    upload_type = request.form.get("upload_type", "")
    if upload_type not in UPLOAD_TYPES:
        return jsonify({"success": False, "error": f"Unknown upload type: {upload_type}"})

    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"success": False, "error": "No file selected"})

    filename = file.filename.lower()
    try:
        if filename.endswith(".xls") and not filename.endswith(".xlsx"):
            return jsonify({"success": False, "error": "Legacy .xls format is not supported. Please save as .xlsx or .csv."})
        if filename.endswith(".xlsx"):
            rows = _parse_excel(file)
        elif filename.endswith(".csv"):
            rows = _parse_csv(file)
        else:
            return jsonify({"success": False, "error": "Unsupported file type. Use .csv or .xlsx"})
    except Exception as e:
        return jsonify({"success": False, "error": f"Could not parse file: {e}"})

    if not rows:
        return jsonify({"success": False, "error": "File is empty or has no data rows"})

    # Check if a saved schema profile was selected
    schema_id = request.form.get("schema_id")
    if schema_id:
        rows = _apply_schema_mapping(rows, int(schema_id))

    # Validate required columns using alias matching
    type_info = UPLOAD_TYPES[upload_type]
    headers = [h.strip() for h in rows[0].keys()]
    auto_map = _auto_match_columns(headers, upload_type)

    # Check required fields are covered
    matched_fields = {v for v in auto_map.values() if v}
    missing = [c for c in type_info["required"] if c not in matched_fields]
    if missing:
        return jsonify({
            "success": False,
            "error": f"Missing required columns: {', '.join(missing)}. Found: {', '.join(headers)}"
        })

    # Apply the auto-matched aliases: rename headers so import functions work
    rows = _remap_rows(rows, auto_map)

    # Process rows in a background thread to avoid worker timeout
    try:
        row_count = len(rows)
    except (TypeError, AttributeError):
        row_count = 0

    job_id = uuid.uuid4().hex
    user_email = user.get("email", "")
    filename_for_log = file.filename
    import_mode = request.form.get("import_mode", "replace")  # "replace" or "add"

    # Run import synchronously — background thread was not persisting changes
    log.info("Upload started: type=%s rows=%s file=%s user=%s mode=%s",
             upload_type, row_count or "streaming", filename_for_log, user_email, import_mode)
    result = _import_rows(upload_type, rows, user_email, import_mode=import_mode)
    if result.get("success"):
        log.info("Upload complete: type=%s imported=%d skipped=%d",
                 upload_type, result.get("imported", 0), result.get("skipped", 0))
    else:
        log.error("Upload failed: type=%s error=%s",
                  upload_type, result.get("error", ""))
    _import_jobs[job_id] = {"status": "complete", "result": result}
    return jsonify({"success": True, "job_id": job_id, "result": result})


@data_import_bp.route("/upload/status/<job_id>")
@admin_required
def upload_status(job_id):
    """Poll endpoint for background import progress."""
    job = _import_jobs.get(job_id)
    if not job:
        return jsonify({"status": "unknown", "error": "Job not found"})
    if job["status"] == "running":
        return jsonify({"status": "running"})
    if job["status"] == "pending_chunks":
        return jsonify({"status": "pending_chunks", "total": job.get("total", 0),
                        "imported": job.get("imported", 0)})
    if job["status"] == "chunking":
        return jsonify({"status": "chunking", "total": job.get("total", 0),
                        "imported": job.get("imported", 0)})
    # Complete — return the result and clean up
    result = job.get("result")
    return jsonify({"status": "complete", "result": result})


@data_import_bp.route("/upload/process-chunk/<job_id>", methods=["POST"])
@admin_required
def process_chunk(job_id):
    """Process the next chunk of a large import. Called repeatedly by frontend."""
    job = _import_jobs.get(job_id)
    if not job:
        return jsonify({"success": False, "error": "Job not found"})

    CHUNK = 2000  # rows per request

    # First call: load from disk
    if job["status"] == "pending_chunks":
        chunk_path = job.get("chunk_path")
        if not chunk_path or not os.path.exists(chunk_path):
            return jsonify({"success": False, "error": "Import data expired"})
        with open(chunk_path, "r") as f:
            stored = json.load(f)
        os.remove(chunk_path)
        job["_rows"] = stored["rows"]
        job["_upload_type"] = stored["upload_type"]
        job["_user_email"] = stored["user_email"]
        job["_offset"] = 0
        job["status"] = "chunking"
        job["total"] = len(stored["rows"])
        job["imported"] = 0
        job["skipped"] = 0
        job["errors"] = []

    if job["status"] != "chunking":
        return jsonify({"success": False, "error": f"Unexpected status: {job['status']}"})

    rows = job["_rows"]
    offset = job["_offset"]
    upload_type = job["_upload_type"]
    total = job["total"]

    if offset >= total:
        # Done
        job["status"] = "complete"
        job["result"] = {"success": True, "imported": job["imported"],
                         "skipped": job["skipped"], "total": total}
        # Clean up
        job.pop("_rows", None)
        job.pop("_upload_type", None)
        job.pop("_user_email", None)
        return jsonify({"success": True, "done": True,
                        "imported": job["imported"], "total": total})

    chunk = rows[offset:offset + CHUNK]
    try:
        result = _import_rows(upload_type, chunk, job["_user_email"])
        job["imported"] += result.get("imported", 0)
        job["skipped"] += result.get("skipped", 0)
    except Exception as e:
        log.exception(f"Chunk import error at offset {offset}")
        job["errors"].append(str(e))

    job["_offset"] = offset + CHUNK
    done = job["_offset"] >= total

    if done:
        job["status"] = "complete"
        job["result"] = {"success": True, "imported": job["imported"],
                         "skipped": job["skipped"], "total": total}
        job.pop("_rows", None)
        job.pop("_upload_type", None)
        job.pop("_user_email", None)

    return jsonify({"success": True, "done": done,
                    "imported": job["imported"], "total": total,
                    "offset": job.get("_offset", total)})


@data_import_bp.route("/debug/employees")
@admin_required
def debug_employees_all():
    """Diagnostic page: show all employees with key fields."""
    from app.models import Employee, org_scope_emp
    emps = org_scope_emp().order_by(Employee.employee_id).all()
    rows = []
    for e in emps:
        rows.append({
            "id": e.id,
            "employee_id": e.employee_id,
            "first_name": e.first_name,
            "last_name": e.last_name,
            "start_date": str(e.start_date) if e.start_date else None,
            "end_date": str(e.end_date) if e.end_date else None,
            "status": e.status if hasattr(e, 'status') else None,
            "planning_unit_id": e.planning_unit_id,
        })
    return jsonify({"total": len(rows), "employees": rows})


@data_import_bp.route("/debug/skills/<emp_id_str>")
@admin_required
def debug_skills(emp_id_str):
    """Minimal skill check — just raw SQL, nothing else."""
    from app.models import db
    try:
        emp_row = db.session.execute(db.text(
            "SELECT id, employee_id, first_name, last_name FROM employees WHERE employee_id = :eid"
        ), {"eid": emp_id_str}).fetchone()
        if not emp_row:
            return jsonify({"error": f"No employee with employee_id={emp_id_str}"})
        eid = emp_row[0]
        skills = db.session.execute(db.text(
            "SELECT sm.id, sg.name, sm.is_active, sm.valid_from, sm.valid_to "
            "FROM skill_mappings sm LEFT JOIN skill_groups sg ON sg.id = sm.skill_group_id "
            "WHERE sm.employee_id = :eid"
        ), {"eid": eid}).fetchall()
        sels = db.session.execute(db.text(
            "SELECT sm.id, s.name, sm.valid_from, sm.valid_to "
            "FROM selection_members sm LEFT JOIN selections s ON s.id = sm.selection_id "
            "WHERE sm.employee_id = :eid"
        ), {"eid": eid}).fetchall()
        return jsonify({
            "employee": {"db_id": eid, "employee_id": emp_row[1],
                         "name": f"{emp_row[2]} {emp_row[3]}"},
            "skill_mappings": [{"id": r[0], "skill": r[1], "active": r[2],
                                "from": str(r[3]) if r[3] else None,
                                "to": str(r[4]) if r[4] else None} for r in skills],
            "selections": [{"id": r[0], "name": r[1],
                            "from": str(r[2]) if r[2] else None,
                            "to": str(r[3]) if r[3] else None} for r in sels],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@data_import_bp.route("/debug/employee/<emp_id_str>")
@admin_required
def debug_employee(emp_id_str):
    """Diagnostic page: show everything we know about an employee by employee_id."""
    from app.models import db, Employee, DataUpload, org_scope, org_scope_emp
    emp = org_scope_emp().filter_by(employee_id=emp_id_str).first()

    # Also try partial matches
    partials = org_scope_emp().filter(
        Employee.employee_id.ilike(f"%{emp_id_str}%")
    ).limit(10).all()

    # Recent uploads
    recent_uploads = org_scope(DataUpload.query, DataUpload).filter_by(upload_type="employees")\
        .order_by(DataUpload.uploaded_at.desc()).limit(5).all()

    # Check temp files for pending imports
    tmp_dir = tempfile.gettempdir()
    pending_files = []
    try:
        for f in os.listdir(tmp_dir):
            if f.startswith("serevo_import_") and f.endswith(".json"):
                fpath = os.path.join(tmp_dir, f)
                try:
                    with open(fpath) as tf:
                        data = json.load(tf)
                    rows = data.get("rows", [])
                    matches = []
                    for ri, r in enumerate(rows):
                        for k, v in r.items():
                            if v and emp_id_str in str(v):
                                matches.append({"row": ri, "field": k, "value": str(v)[:80]})
                                break
                    pending_files.append({
                        "file": f,
                        "type": data.get("upload_type"),
                        "filename": data.get("filename"),
                        "total_rows": len(rows),
                        "matches": matches[:5],
                    })
                except Exception as e:
                    pending_files.append({"file": f, "error": str(e)})
    except Exception:
        pass

    info = {
        "search": emp_id_str,
        "found": None,
        "partial_matches": [],
        "recent_uploads": [],
        "pending_imports": pending_files,
    }

    if emp:
        info["found"] = {
            "id": emp.id,
            "employee_id": emp.employee_id,
            "first_name": emp.first_name,
            "last_name": emp.last_name,
            "start_date": str(emp.start_date) if emp.start_date else None,
            "end_date": str(emp.end_date) if emp.end_date else None,
            "status": getattr(emp, 'status', None),
            "planning_unit_id": emp.planning_unit_id,
        }
        # Use raw SQL to avoid ORM relationship issues
        try:
            skill_rows = db.session.execute(db.text(
                "SELECT sm.id, sm.skill_group_id, sg.name as skill_name, "
                "sm.is_active, sm.valid_from, sm.valid_to "
                "FROM skill_mappings sm "
                "LEFT JOIN skill_groups sg ON sg.id = sm.skill_group_id "
                "WHERE sm.employee_id = :eid"
            ), {"eid": emp.id}).fetchall()
            info["found"]["skill_mappings_count"] = len(skill_rows)
            info["found"]["skill_mappings"] = [
                {"id": r[0], "skill_group_id": r[1], "skill_name": r[2],
                 "is_active": r[3], "valid_from": str(r[4]) if r[4] else None,
                 "valid_to": str(r[5]) if r[5] else None}
                for r in skill_rows
            ]
        except Exception as e:
            db.session.rollback()
            info["found"]["skill_error"] = str(e)
        try:
            sel_rows = db.session.execute(db.text(
                "SELECT sm.id, sm.selection_id, s.name, sm.valid_from, sm.valid_to "
                "FROM selection_members sm "
                "LEFT JOIN selections s ON s.id = sm.selection_id "
                "WHERE sm.employee_id = :eid"
            ), {"eid": emp.id}).fetchall()
            info["found"]["selection_memberships_count"] = len(sel_rows)
            info["found"]["selection_memberships"] = [
                {"id": r[0], "selection_id": r[1], "selection_name": r[2],
                 "valid_from": str(r[3]) if r[3] else None,
                 "valid_to": str(r[4]) if r[4] else None}
                for r in sel_rows
            ]
        except Exception as e:
            db.session.rollback()
            info["found"]["selection_error"] = str(e)

    for p in partials:
        info["partial_matches"].append({
            "id": p.id,
            "employee_id": p.employee_id,
            "first_name": p.first_name,
            "last_name": p.last_name,
            "start_date": str(p.start_date) if p.start_date else None,
        })

    for u in recent_uploads:
        info["recent_uploads"].append({
            "id": u.id,
            "filename": u.filename if hasattr(u, 'filename') else None,
            "uploaded_at": str(u.uploaded_at) if u.uploaded_at else None,
            "row_count": u.row_count if hasattr(u, 'row_count') else None,
        })

    return jsonify(info)


@data_import_bp.route("/debug/capacity-alignment")
@admin_required
def debug_capacity_alignment():
    """Show how LOB names, LOB mappings, planning units, skill groups,
    and employee headcounts all line up for capacity planning."""
    try:
        return _debug_capacity_alignment_inner()
    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "traceback": traceback.format_exc()}), 500


def _debug_capacity_alignment_inner():
    from app.models import (db, Employee, PlanningUnit, SkillGroup,
                            SkillMapping, LobMapping)
    import datetime, calendar

    year = int(request.args.get("year", datetime.date.today().year))
    month = int(request.args.get("month", datetime.date.today().month))

    from app.models import org_scope_pu, org_scope, org_get

    # 1. LOB Mappings (from settings)
    lob_mappings = {m.source_name: m.planning_unit_name
                    for m in org_scope(LobMapping.query, LobMapping).all()}

    # 2. Planning Units
    pus = org_scope_pu().order_by(PlanningUnit.name).all()
    pu_id_to_name = {pu.id: pu.name for pu in pus}
    pu_info = {}
    for pu in pus:
        pu_info[pu.name] = {"id": pu.id, "employees": 0,
                            "active_this_month": 0, "skill_groups": []}

    # 3. Skill Groups — link to PUs via employees who have both
    sg_names = {sg.id: sg.name for sg in org_scope(SkillGroup.query, SkillGroup).all()}
    sg_to_pus = {}  # skill_group_name -> set of PU names
    for sm in org_scope(SkillMapping.query, SkillMapping).filter_by(is_active=True).all():
        sg_name = sg_names.get(sm.skill_group_id)
        if not sg_name:
            continue
        emp = org_get(Employee, sm.employee_id, allow_none=True)
        if emp and emp.planning_unit_id:
            pu_name = pu_id_to_name.get(emp.planning_unit_id)
            if pu_name:
                sg_to_pus.setdefault(sg_name, set()).add(pu_name)
                if pu_name in pu_info and sg_name not in pu_info[pu_name]["skill_groups"]:
                    pu_info[pu_name]["skill_groups"].append(sg_name)

    # 4. Employee counts per PU for the requested month
    first_of_month = datetime.date(year, month, 1)
    _, last_day = calendar.monthrange(year, month)
    last_of_month = datetime.date(year, month, last_day)

    from app.models import org_scope_emp
    employees = (
        org_scope_emp()
        .filter(Employee.planning_unit_id.isnot(None))
        .filter(~Employee.status.in_(["Terminated", "terminated",
                                       "Deleted", "deleted"]))
        .all()
    )

    for emp in employees:
        pu_name = pu_id_to_name.get(emp.planning_unit_id)
        if not pu_name or pu_name not in pu_info:
            continue
        pu_info[pu_name]["employees"] += 1

        start = (emp.skill_start or
                 (emp.created_at.date() if emp.created_at else
                  datetime.date(year, 1, 1)))
        end = emp.end_date
        if start and start > last_of_month:
            continue
        today = datetime.date.today()
        cutoff = today if first_of_month >= today.replace(day=1) else first_of_month
        if end and end < cutoff:
            continue
        pu_info[pu_name]["active_this_month"] += 1

    # 5. Skill mappings — count active employees per skill group name
    skill_hc = {}
    active_mappings = (
        db.session.query(SkillMapping, SkillGroup)
        .join(SkillGroup, SkillMapping.skill_group_id == SkillGroup.id)
        .filter(SkillMapping.is_active.is_(True))
        .all()
    )
    for sm, sg in active_mappings:
        skill_hc.setdefault(sg.name, 0)
        skill_hc[sg.name] += 1

    # 6. Build alignment report
    alignment = []
    # All LOB source names from mappings + all PU names
    all_names = sorted(set(list(lob_mappings.keys()) +
                          list(pu_info.keys()) +
                          list(skill_hc.keys())))

    for name in all_names:
        mapped_to = lob_mappings.get(name)
        resolved_pu = mapped_to or name
        pu_data = pu_info.get(resolved_pu)
        row = {
            "name": name,
            "lob_mapping": mapped_to,
            "resolved_planning_unit": resolved_pu,
            "pu_exists": resolved_pu in pu_info,
            "total_employees": pu_data["employees"] if pu_data else 0,
            "active_headcount": pu_data["active_this_month"] if pu_data else 0,
            "skill_groups": pu_data["skill_groups"] if pu_data else [],
            "active_skill_mappings": skill_hc.get(name, 0),
        }
        alignment.append(row)

    return jsonify({
        "year": year,
        "month": month,
        "month_label": datetime.date(year, month, 1).strftime("%b %Y"),
        "lob_mappings_configured": lob_mappings,
        "planning_units": {k: v for k, v in pu_info.items()},
        "skill_group_headcounts": skill_hc,
        "alignment": alignment,
    })


# ── Two-step mapping flow ──────────────────────────────────────

@data_import_bp.route("/upload/preview", methods=["POST"])
@admin_required
def upload_preview():
    """Step 1: Parse the file, auto-match columns, return the mapping
    for the user to review and adjust before importing."""
    user = get_current_user()
    upload_type = request.form.get("upload_type", "")
    if upload_type not in UPLOAD_TYPES:
        return jsonify({"success": False, "error": f"Unknown upload type: {upload_type}"})

    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"success": False, "error": "No file selected"})

    filename = file.filename.lower()
    try:
        if filename.endswith(".xls") and not filename.endswith(".xlsx"):
            return jsonify({"success": False, "error": "Legacy .xls format not supported."})
        if filename.endswith(".xlsx"):
            rows = _parse_excel(file)
        elif filename.endswith(".csv"):
            rows = _parse_csv(file)
        else:
            return jsonify({"success": False, "error": "Use .csv or .xlsx"})
    except Exception as e:
        return jsonify({"success": False, "error": f"Parse error: {e}"})

    if not rows:
        return jsonify({"success": False, "error": "File is empty"})

    # Store rows in a temp file (session cookies are too small for data)
    import_key = str(uuid.uuid4())
    tmp_dir = tempfile.gettempdir()
    tmp_path = os.path.join(tmp_dir, f"serevo_import_{import_key}.json")
    with open(tmp_path, "w") as tf:
        json.dump({"rows": rows, "upload_type": upload_type,
                    "filename": file.filename}, tf)
    session["_import_key"] = import_key

    headers = [h.strip() for h in rows[0].keys()]
    type_info = UPLOAD_TYPES[upload_type]

    # Check if a saved schema was requested
    schema_id = request.form.get("schema_id")
    saved_field_map = None  # {serevo_field: file_header} for the frontend
    if schema_id:
        from app.models import SchemaMapping, org_get
        sm = org_get(SchemaMapping, int(schema_id))
        if sm and sm.upload_type == upload_type:
            saved_map = sm.get_mapping()
            # Detect format
            _known = set(type_info["required"] + type_info["optional"])
            _keys_match = sum(1 for k in saved_map if k in _known)
            _vals_match = sum(1 for v in saved_map.values() if v in _known)
            if _keys_match > _vals_match:
                # Already {serevo_field: file_header}
                saved_field_map = saved_map
            else:
                # Legacy {file_header: serevo_field} — invert
                saved_field_map = {v: k for k, v in saved_map.items() if v}
            # Build auto_map from saved (for backward compat)
            auto_map = {}
            for h in headers:
                auto_map[h] = None
            for sf, fh in saved_field_map.items():
                if fh in auto_map:
                    auto_map[fh] = sf
        else:
            auto_map = _auto_match_columns(headers, upload_type)
    else:
        auto_map = _auto_match_columns(headers, upload_type)

    matched_fields = {v for v in auto_map.values() if v}
    missing_required = [c for c in type_info["required"] if c not in matched_fields]

    # Sample data (first 3 rows) for each header
    sample_data = {}
    for h in headers:
        vals = []
        for row in rows[:3]:
            v = row.get(h, "")
            if v is not None and str(v).strip():
                vals.append(str(v).strip()[:60])
        sample_data[h] = vals

    # Load saved schemas for this type
    from app.models import SchemaMapping
    saved_schemas = SchemaMapping.query.filter_by(upload_type=upload_type)\
        .order_by(SchemaMapping.updated_at.desc()).all()

    return jsonify({
        "success": True,
        "upload_type": upload_type,
        "filename": file.filename,
        "row_count": len(rows),
        "file_headers": headers,
        "auto_mapping": auto_map,
        "saved_field_map": saved_field_map,  # {serevo_field: file_header} or null
        "available_fields": {
            "required": type_info["required"],
            "optional": type_info["optional"],
        },
        "missing_required": missing_required,
        "sample_data": sample_data,
        "saved_schemas": [
            {"id": s.id, "name": s.name, "updated_at": s.updated_at.isoformat()}
            for s in saved_schemas
        ],
    })


@data_import_bp.route("/upload/confirm", methods=["POST"])
@admin_required
def upload_confirm():
    """Step 2: Apply the user's confirmed mapping and run the import."""
    dg = _demo_guard()
    if dg:
        return dg

    user = get_current_user()
    data = request.get_json()
    if not data:
        return jsonify({"success": False, "error": "No mapping data"})

    mapping_raw = data.get("mapping", {})
    save_as = data.get("save_as")       # optional: name to save this mapping

    import_key = session.pop("_import_key", None)
    if not import_key:
        return jsonify({"success": False,
                        "error": "Session expired — please re-upload the file"})
    tmp_path = os.path.join(tempfile.gettempdir(), f"serevo_import_{import_key}.json")
    try:
        with open(tmp_path, "r") as tf:
            stored = json.load(tf)
        os.remove(tmp_path)
    except FileNotFoundError:
        return jsonify({"success": False,
                        "error": "Session expired — please re-upload the file"})
    rows = stored["rows"]
    upload_type = stored["upload_type"]
    orig_filename = stored.get("filename", "upload")

    if upload_type not in UPLOAD_TYPES:
        return jsonify({"success": False, "error": f"Unknown type: {upload_type}"})

    # Detect mapping format: {file_header: serevo_field} (legacy) or
    # {serevo_field: file_header} (new flipped UI — allows multiple
    # Serevo fields to map to the same file column).
    type_info = UPLOAD_TYPES[upload_type]
    known_fields = set(type_info.get("required", []) + type_info.get("optional", []))
    keys_are_fields = sum(1 for k in mapping_raw if k in known_fields)
    vals_are_fields = sum(1 for v in mapping_raw.values() if v in known_fields)
    if keys_are_fields > vals_are_fields:
        mapping = mapping_raw
        mapping_inverted = True
    else:
        mapping = mapping_raw
        mapping_inverted = False
    log.info("confirm mapping: inverted=%s keys_match=%d vals_match=%d mapping=%s",
             mapping_inverted, keys_are_fields, vals_are_fields, mapping)

    # Save schema profile if requested (do this BEFORE validation
    # so the mapping is saved even if required fields are missing)
    #
    if save_as:
        from app.models import db, SchemaMapping
        existing = SchemaMapping.query.filter_by(
            name=save_as, upload_type=upload_type
        ).first()
        if existing:
            existing.set_mapping(mapping)
            existing.created_by = user.get("email", "")
        else:
            sm = SchemaMapping(name=save_as, upload_type=upload_type,
                               created_by=user.get("email", ""))
            sm.set_mapping(mapping)
            db.session.add(sm)
        try:
            db.session.commit()
        except Exception as e:
            log.warning("Could not save schema mapping: %s", e)
            db.session.rollback()

    # Validate required fields are mapped
    if mapping_inverted:
        mapped_fields = {k for k, v in mapping.items() if v}
    else:
        mapped_fields = {v for v in mapping.values() if v}
    missing = [c for c in type_info["required"] if c not in mapped_fields]
    if missing:
        return jsonify({
            "success": False,
            "error": f"Required fields not mapped: {', '.join(missing)}"
        })

    # Remap rows using confirmed mapping
    if rows:
        log.info("Pre-remap sample row keys: %s", list(rows[0].keys()))
        # Check if Start Date exists in raw data
        raw_sd = _get_val(rows[0], "Start Date")
        log.info("Pre-remap Start Date value: %r", raw_sd)
    rows = _remap_rows(rows, mapping, inverted=mapping_inverted)
    if rows:
        log.info("Post-remap sample row keys: %s", list(rows[0].keys()))
        # Check if Start Date survived remapping
        post_sd = _get_val(rows[0], "Start Date")
        log.info("Post-remap Start Date value: %r", post_sd)
        # Log first row values for key fields to verify mapping worked
        sample = rows[0]
        log.info("Post-remap sample values: EmpID=%r FirstName=%r LastName=%r Status=%r StartDate=%r EndDate=%r",
                 _get_val(sample, "Employee ID"), _get_val(sample, "First Name"),
                 _get_val(sample, "Last Name"), _get_val(sample, "Status"),
                 _get_val(sample, "Start Date"), _get_val(sample, "End Date"))

    row_count = len(rows)
    user_email = user.get("email", "")
    job_id = uuid.uuid4().hex

    # For large files, save to disk and process via a chunked endpoint
    # that the frontend polls. Background daemon threads get killed by Gunicorn.
    if row_count > 5000:
        chunk_path = os.path.join(tempfile.gettempdir(), f"serevo_chunk_{job_id}.json")
        with open(chunk_path, "w") as f:
            json.dump({"rows": rows, "upload_type": upload_type,
                       "user_email": user_email, "filename": orig_filename}, f)
        _import_jobs[job_id] = {"status": "pending_chunks", "chunk_path": chunk_path,
                                "total": row_count, "imported": 0}
        return jsonify({"success": True, "job_id": job_id, "background": True,
                        "total": row_count,
                        "message": f"{row_count} rows queued. Processing will start automatically."})
    else:
        log.info("Mapped upload: type=%s rows=%d file=%s user=%s",
                 upload_type, row_count, orig_filename, user_email)
        result = _import_rows(upload_type, rows, user_email)
        if result.get("success"):
            log.info("Mapped upload complete: type=%s imported=%d skipped=%d",
                     upload_type, result.get("imported", 0), result.get("skipped", 0))
        _import_jobs[job_id] = {"status": "complete", "result": result}
        return jsonify({"success": True, "job_id": job_id, "result": result})


def _remap_rows(rows, mapping, inverted=False):
    """Rename row keys according to a mapping dict.

    When inverted=False (legacy):
        mapping: {file_header: internal_field_or_None}
    When inverted=True (new flipped UI):
        mapping: {serevo_field: file_header}
        Multiple Serevo fields can map to the same file header.

    For streaming (large file) inputs, returns a _RemappedStream
    wrapper that applies the mapping lazily during iteration.
    """
    if isinstance(rows, (_StreamingCsv, _RemappedStream)):
        return _RemappedStream(rows, mapping, inverted=inverted)

    def _remap_one(row):
        if inverted:
            # {serevo_field: file_header} — pull value from file header
            new_row = {}
            row_lower = {k.strip().lower(): (k, v) for k, v in row.items()}
            for serevo_field, file_header in mapping.items():
                if file_header:
                    key_match = row_lower.get(file_header.strip().lower())
                    if key_match:
                        new_row[serevo_field] = key_match[1]
            # Keep unmapped file columns too
            mapped_headers = {fh.strip().lower() for fh in mapping.values() if fh}
            for k, v in row.items():
                if k.strip().lower() not in mapped_headers:
                    new_row[k] = v
            return new_row
        else:
            new_row = {}
            for k, v in row.items():
                field = mapping.get(k.strip())
                if field:
                    new_row[field] = v
                else:
                    new_row[k] = v
            return new_row

    return [_remap_one(row) for row in rows]


class _RemappedStream:
    """Lazily applies column remapping to a streaming row source."""

    def __init__(self, source, mapping, inverted=False):
        self._source = source
        self._mapping = mapping
        self._inverted = inverted

    def __len__(self):
        return len(self._source)

    def __bool__(self):
        return bool(self._source)

    def __iter__(self):
        for row in self._source:
            if self._inverted:
                new_row = {}
                row_lower = {k.strip().lower(): (k, v) for k, v in row.items()}
                for serevo_field, file_header in self._mapping.items():
                    if file_header:
                        key_match = row_lower.get(file_header.strip().lower())
                        if key_match:
                            new_row[serevo_field] = key_match[1]
                mapped_headers = {fh.strip().lower() for fh in self._mapping.values() if fh}
                for k, v in row.items():
                    if k.strip().lower() not in mapped_headers:
                        new_row[k] = v
            else:
                new_row = {}
                for k, v in row.items():
                    field = self._mapping.get(k.strip())
                    if field:
                        new_row[field] = v
                    else:
                        new_row[k] = v
            yield new_row

    def __getitem__(self, idx):
        if idx != 0:
            raise IndexError
        # Return remapped header template
        d = self._source[0]
        if self._inverted:
            new = {}
            row_lower = {k.strip().lower(): (k, v) for k, v in d.items()}
            for serevo_field, file_header in self._mapping.items():
                if file_header:
                    key_match = row_lower.get(file_header.strip().lower())
                    if key_match:
                        new[serevo_field] = key_match[1]
            return new
        else:
            new = {}
            for k, v in d.items():
                field = self._mapping.get(k.strip())
                new[field if field else k] = v
            return new


def _apply_schema_mapping(rows, schema_id):
    """Apply a saved schema mapping to rows."""
    from app.models import SchemaMapping, org_get
    sm = org_get(SchemaMapping, schema_id)
    if not sm:
        return rows
    mapping = sm.get_mapping()
    if not mapping:
        return rows
    return _remap_rows(rows, mapping)


# ── Schema profile management ──────────────────────────────────

@data_import_bp.route("/schemas", methods=["GET"])
@admin_required
def list_schemas():
    """List saved schema mapping profiles."""
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify({"schemas": []})
    from app.models import SchemaMapping
    upload_type = request.args.get("upload_type")
    q = SchemaMapping.query
    if upload_type:
        q = q.filter_by(upload_type=upload_type)
    schemas = q.order_by(SchemaMapping.updated_at.desc()).all()
    return jsonify({
        "schemas": [
            {
                "id": s.id,
                "name": s.name,
                "upload_type": s.upload_type,
                "mapping": s.get_mapping(),
                "created_by": s.created_by,
                "created_at": s.created_at.isoformat(),
                "updated_at": s.updated_at.isoformat(),
            }
            for s in schemas
        ]
    })


@data_import_bp.route("/schemas", methods=["POST"])
@admin_required
def create_schema():
    """Create a new schema mapping profile."""
    dg = _demo_guard()
    if dg:
        return dg
    from app.models import db, SchemaMapping
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    upload_type = data.get("upload_type", "")
    mapping = data.get("mapping", {})
    if not name:
        return jsonify({"success": False, "error": "Name is required"}), 400
    if not upload_type:
        return jsonify({"success": False, "error": "Upload type is required"}), 400
    user = get_current_user()
    sm = SchemaMapping(name=name, upload_type=upload_type,
                       created_by=user.get("email", "") if user else "")
    sm.set_mapping(mapping)
    db.session.add(sm)
    db.session.commit()
    return jsonify({"success": True, "id": sm.id})


@data_import_bp.route("/schemas/<int:schema_id>", methods=["PUT"])
@admin_required
def update_schema(schema_id):
    """Update a saved schema mapping profile (rename or update mapping)."""
    dg = _demo_guard()
    if dg:
        return dg
    from app.models import db, SchemaMapping, org_get
    sm = org_get(SchemaMapping, schema_id)
    if not sm:
        return jsonify({"success": False, "error": "Schema not found"}), 404
    data = request.get_json() or {}
    if "name" in data and data["name"].strip():
        sm.name = data["name"].strip()
    if "mapping" in data and isinstance(data["mapping"], dict):
        sm.set_mapping(data["mapping"])
    db.session.commit()
    return jsonify({"success": True})


@data_import_bp.route("/schemas/<int:schema_id>", methods=["DELETE"])
@admin_required
def delete_schema(schema_id):
    """Delete a saved schema mapping profile."""
    dg = _demo_guard()
    if dg:
        return dg
    from app.models import db, SchemaMapping, org_get
    sm = org_get(SchemaMapping, schema_id)
    if not sm:
        return jsonify({"success": False, "error": "Schema not found"}), 404
    db.session.delete(sm)
    db.session.commit()
    return jsonify({"success": True})


def _find_col(headers, target):
    """Case-insensitive column match."""
    target_l = target.lower().replace("_", " ")
    for h in headers:
        if h.lower().replace("_", " ") == target_l:
            return h
    return None


def _get_val(row, target):
    """Get a value from a row dict, case-insensitive. Normalises Excel types."""
    for k, v in row.items():
        if k.strip().lower().replace("_", " ") == target.lower().replace("_", " "):
            if v is None or v == "":
                return ""
            # Excel datetime cells → ISO string
            if isinstance(v, datetime):
                return v.strftime("%Y-%m-%d %H:%M:%S")
            # Excel numeric cells → drop trailing .0 for IDs
            if isinstance(v, float) and v == int(v):
                return str(int(v))
            return str(v).strip()
    return ""


def _parse_csv(file_obj):
    """Parse a CSV upload into a list of dicts."""
    text = file_obj.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    return list(reader)


def _parse_excel(file_obj):
    """Parse an Excel upload. Converts xlsx → csv on disk via calamine (Rust),
    then streams the csv. Peak memory stays low because calamine iterates in
    Rust and we write each row to csv immediately."""
    from python_calamine import CalamineWorkbook

    # Save upload to a temp xlsx
    tmp_xlsx = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
    try:
        file_obj.seek(0)
        tmp_xlsx.write(file_obj.read())
        tmp_xlsx.close()
    except Exception:
        tmp_xlsx.close()
        raise

    # Convert xlsx → csv row-by-row via calamine (Rust, memory-efficient)
    tmp_csv = tmp_xlsx.name.replace(".xlsx", ".csv")
    wb = CalamineWorkbook.from_path(tmp_xlsx.name)
    ws = wb.get_sheet_by_index(0)
    with open(tmp_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        for row in ws.iter_rows():
            writer.writerow([str(v) if v is not None else "" for v in row])
    wb.close()

    # Remove the xlsx — we only need the csv now
    try:
        os.unlink(tmp_xlsx.name)
    except OSError:
        pass

    # Read headers from the csv
    with open(tmp_csv, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        headers = [h.strip() for h in next(reader)]

    return _StreamingCsv(tmp_csv, headers)


class _StreamingCsv:
    """Streams rows from a temporary CSV file, then deletes it."""

    def __init__(self, path, headers):
        self._path = path
        self._headers = headers
        self._iterated_count = 0

    def __len__(self):
        return self._iterated_count if self._iterated_count else 0

    def __bool__(self):
        return True

    def __iter__(self):
        count = 0
        with open(self._path, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Strip header whitespace and skip empty rows
                d = {k.strip(): (v.strip() if v else "") for k, v in row.items() if k}
                if any(v for v in d.values()):
                    count += 1
                    yield d
        self._iterated_count = count
        try:
            os.unlink(self._path)
        except OSError:
            pass

    def __getitem__(self, idx):
        """Support rows[0].keys() for header detection."""
        if idx != 0:
            raise IndexError("Streaming only supports index 0")
        return {h: "" for h in self._headers}


def _import_rows(upload_type, rows, uploaded_by="", import_mode="replace"):
    """Import parsed rows into the database. Returns result dict."""
    from app.models import db, DataUpload, Employee, PlanningUnit, org_scope_emp
    from app.models import Accommodation, PTOEntry
    from app.models import ForecastInterval, RequirementInterval

    try:
        rows_total = len(rows)
    except (TypeError, AttributeError):
        rows_total = 0
    upload = DataUpload(
        filename=f"upload_{upload_type}",
        upload_type=upload_type,
        rows_total=rows_total,
        status="processing",
        uploaded_by=uploaded_by,
    )
    db.session.add(upload)
    db.session.flush()

    imported = 0
    skipped = 0
    errors = []

    try:
        if upload_type == "employees":
            imported, skipped, errors = _import_employees(rows)
        elif upload_type == "forecast":
            imported, skipped, errors = _import_forecast(rows)
        elif upload_type == "requirements":
            imported, skipped, errors = _import_requirements(rows)
        elif upload_type == "accommodations":
            imported, skipped, errors = _import_accommodations(rows)
        elif upload_type == "pto":
            imported, skipped, errors = _import_pto(rows)
        elif upload_type == "actuals":
            imported, skipped, errors = _import_actuals(rows, import_mode=import_mode)
        elif upload_type == "agent_status":
            imported, skipped, errors = _import_agent_status(rows)
        elif upload_type == "activities":
            imported, skipped, errors = _import_activities(rows)
        elif upload_type == "contracts":
            imported, skipped, errors = _import_contracts(rows)
        elif upload_type == "planning_units":
            imported, skipped, errors = _import_planning_units(rows)

        upload.rows_total = imported + skipped
        upload.rows_imported = imported
        upload.rows_skipped = skipped
        upload.status = "complete"
        if errors:
            upload.error_detail = "\n".join(errors[:20])
        dirty_count = len(db.session.dirty)
        new_count = len(db.session.new)
        log.info("PRE-COMMIT: dirty=%d new=%d", dirty_count, new_count)
        if db.session.dirty:
            for obj in list(db.session.dirty)[:5]:
                log.info("  dirty obj: %r", obj)
        db.session.commit()
        log.info("COMMIT DONE for upload_type=%s", upload_type)
        # Verify commit actually persisted — re-query first employee
        if upload_type == "employees" and rows:
            verify_id = _get_val(rows[0], "Employee ID")
            if verify_id:
                verify_emp = org_scope_emp().filter_by(employee_id=str(verify_id)).first()
                if verify_emp:
                    log.info("VERIFY after commit: emp %s status=%r start_date=%r end_date=%r",
                             verify_id, verify_emp.status, verify_emp.start_date, verify_emp.end_date)
                else:
                    log.warning("VERIFY: emp %s NOT FOUND after commit!", verify_id)

        return {
            "success": True,
            "imported": imported,
            "skipped": skipped,
            "total": imported + skipped,
            "errors": errors[:10],
        }
    except Exception as e:
        db.session.rollback()
        # Re-create the upload record since rollback detached it
        try:
            err_upload = DataUpload(
                upload_type=upload.upload_type,
                filename=upload.filename,
                uploaded_by=upload.uploaded_by,
                rows_imported=0,
                rows_skipped=0,
                status="error",
                error_detail=str(e)[:500],
            )
            db.session.add(err_upload)
            db.session.commit()
        except Exception:
            pass  # Best effort — don't mask the original error
        return {"success": False, "error": str(e)}


def _get_or_create_unit(name):
    """Get or create a PlanningUnit by name (LOB names are normalized)."""
    from app.models import db, PlanningUnit, org_scope_pu
    from app.data_source import normalize_lob
    name = normalize_lob(name.strip())
    if not name:
        return None
    unit = org_scope_pu().filter_by(name=name).first()
    if not unit:
        unit = PlanningUnit(name=name)
        db.session.add(unit)
        db.session.flush()
    return unit


def _import_employees(rows):
    from app.models import (db, Employee, Contract as ContractModel,
                            EmployeeContract, EmployeePlanningUnit,
                            SkillGroup, SkillMapping,
                            Selection, SelectionMember, org_scope_emp)
    imported, skipped = 0, 0
    errors = []

    # Sentinel dates from legacy WFM systems to ignore (check both string and parsed)
    SENTINEL_DATES_STR = {"4000-01-01", "1900-01-01", "0000-00-00", "1111-01-01"}
    SENTINEL_DATES_PARSED = {date(1900, 1, 1), date(4000, 1, 1), date(1111, 1, 1)}

    def _clean_date(val):
        """Parse a date string, returning None for sentinel/invalid values."""
        if not val or val.strip() in SENTINEL_DATES_STR:
            return None
        ts = _parse_ts(val)
        if not ts:
            return None
        d = ts.date()
        # Check parsed date against sentinels (catches "01/01/1900" etc.)
        if d in SENTINEL_DATES_PARSED:
            return None
        return d

    # Cache for skill groups and contracts to avoid repeated queries
    _sg_cache = {}   # name -> SkillGroup
    _ct_cache = {}   # name -> Contract

    def _get_or_create_skill_group(name):
        name = name.strip()
        if not name:
            return None
        if name in _sg_cache:
            return _sg_cache[name]
        sg = SkillGroup.query.filter_by(name=name).first()
        if not sg:
            sg = SkillGroup(name=name)
            db.session.add(sg)
            db.session.flush()
        _sg_cache[name] = sg
        return sg

    def _get_or_create_contract(name):
        name = name.strip()
        if not name:
            return None
        if name in _ct_cache:
            return _ct_cache[name]
        c = ContractModel.query.filter_by(name=name).first()
        if not c:
            c = ContractModel(name=name)
            db.session.add(c)
            db.session.flush()
        _ct_cache[name] = c
        return c

    _row_list = list(rows) if not isinstance(rows, list) else rows

    for i, row in enumerate(_row_list, start=2):
        emp_id = _get_val(row, "Employee ID")
        first  = _get_val(row, "First Name")
        last   = _get_val(row, "Last Name")
        log.info("Import row %d: emp_id=%r first=%r last=%r row_keys=%s",
                 i, emp_id, first, last, list(row.keys())[:8])
        if not emp_id or not first:
            skipped += 1
            errors.append(f"Row {i}: missing Employee ID or First Name")
            continue

        # LOB resolution: prefer "Planning Unit", fall back to "LOB" or skill
        lob = (_get_val(row, "Planning Unit")
               or _get_val(row, "LOB")
               or _get_val(row, "Latest Skill Name"))
        unit = _get_or_create_unit(lob) if lob else None

        existing = org_scope_emp().filter_by(employee_id=emp_id).first()
        # Skip employees that were manually edited in the UI — their data
        # is managed by the user, not the sheet sync.
        if existing and existing.manually_edited:
            skipped += 1
            continue
        emp = existing or Employee(employee_id=emp_id)
        is_new = not existing
        log.info("Import row %d: emp_id=%s is_new=%s status_val=%r",
                 i, emp_id, is_new, _get_val(row, "Status"))

        # Helper: set field, overwriting if value is provided
        def _set(attr, value):
            if value is not None:
                old = getattr(emp, attr, None)
                setattr(emp, attr, value)
                if i <= 5 and old != value:
                    log.info("  _set row %d: %s %r -> %r", i, attr, old, value)

        # Helper: only set if currently empty/None
        def _set_if_blank(attr, value):
            if value is not None and not getattr(emp, attr, None):
                old = getattr(emp, attr, None)
                setattr(emp, attr, value)
                if i <= 5:
                    log.info("  _set_if_blank row %d: %s %r -> %r", i, attr, old, value)

        # ── Core identity — always update ──
        if (i <= 5 or str(emp_id) == "1202") and not is_new:
            log.info("BEFORE row %d (emp %s): status=%r start_date=%r end_date=%r email=%r planning_unit_id=%r",
                     i, emp_id, emp.status, emp.start_date, emp.end_date, emp.email, emp.planning_unit_id)
        emp.first_name = first
        emp.last_name = last

        status_val = _get_val(row, "Status")
        if status_val:
            _set("status", status_val)
        elif is_new:
            emp.status = "Active"

        if unit:
            if str(emp_id) == "1382":
                log.info("DEBUG emp 1382: lob=%r unit=%r unit.id=%r unit.name=%r old_pu_id=%r",
                         lob, unit, unit.id, unit.name, emp.planning_unit_id)
            _set("planning_unit_id", unit.id)
        else:
            if str(emp_id) == "1382":
                log.info("DEBUG emp 1382: NO UNIT! lob=%r", lob)

        # Skills text — always update
        _all_skills_raw = _get_val(row, "All Skills")
        _latest_skill_raw = _get_val(row, "Latest Skill Name")
        _pu_raw = _get_val(row, "Planning Unit")
        skills_val = _all_skills_raw or _latest_skill_raw or _pu_raw
        if i <= 5 or str(emp_id) in ("1202", "1381"):
            log.info("SKILL FALLBACK row %d (emp %s): all_skills=%r latest_skill=%r planning_unit=%r -> skills_val=%r",
                     i, emp_id, _all_skills_raw, _latest_skill_raw, _pu_raw, skills_val)
        if skills_val:
            _set("all_skills", skills_val)
            # Ensure each skill name exists as a planning unit
            for skill_name in skills_val.split(","):
                skill_name = skill_name.strip()
                if skill_name:
                    _get_or_create_unit(skill_name)

        # Email — prefer "Address Email", fall back to "Email"
        email_val = _get_val(row, "Address Email") or _get_val(row, "Email")
        if email_val:
            _set("email", email_val)

        # Contract type
        ct_val = _get_val(row, "Contract Type")
        if ct_val:
            _set("contract_type", ct_val)

        # External IDs — always update when provided
        ext1 = _get_val(row, "External ID 1")
        if ext1:
            _set("external_id_1", str(ext1).strip())
        ext2 = _get_val(row, "External ID 2")
        if ext2:
            _set("external_id_2", str(ext2).strip())

        # Languages
        lang = _get_val(row, "Languages")
        if lang:
            _set_if_blank("languages", str(lang).strip())

        # Contract link (by name) — auto-create if it doesn't exist
        contract_name = (_get_val(row, "Contract") or _get_val(row, "Contract Type"))
        if contract_name:
            c = _get_or_create_contract(contract_name)
            if c:
                _set("contract_id", c.id)

        # Parse dates — always update when provided; clear sentinels
        for field, attr in [
            ("Start Date", "start_date"),
            ("Skill Start", "skill_start"),
            ("Latest Skill Start", "skill_start"),
            ("Skill End", "skill_end"),
            ("Latest Skill End", "skill_end"),
            ("End Date", "end_date"),
        ]:
            val = _get_val(row, field)
            if val and val.strip():
                d = _clean_date(val)
                if d:
                    _set(attr, d)
                else:
                    # Sentinel date — clear the field
                    setattr(emp, attr, None)

        # Numeric / scheduling fields — fill blanks
        wh = _get_val(row, "Weekly Hours")
        if wh:
            try: _set_if_blank("weekly_hours", float(wh))
            except (ValueError, TypeError): pass
        dpw = _get_val(row, "Days Per Week")
        if dpw:
            try: _set_if_blank("days_per_week", int(dpw))
            except (ValueError, TypeError): pass
        hpd = _get_val(row, "Hours Per Day")
        if hpd:
            try: _set_if_blank("hours_per_day", float(hpd))
            except (ValueError, TypeError): pass

        # Timezone
        tz = _get_val(row, "Timezone")
        if tz:
            _set_if_blank("timezone", str(tz).strip())

        # Team lead
        tl = _get_val(row, "Team Lead")
        if tl:
            _set_if_blank("team_lead", str(tl).strip())

        # Schedule excluded
        se = _get_val(row, "Schedule Excluded")
        if se:
            if is_new:
                emp.schedule_excluded = str(se).strip().lower() in ("true", "yes", "1", "y")

        if is_new:
            db.session.add(emp)
            db.session.flush()  # ensure emp.id is available for junction tables

        # ── Junction tables: contract assignment ──
        contract_start_val = _get_val(row, "Contract Start")
        contract_end_val   = _get_val(row, "Contract End")
        if emp.contract_id and (contract_start_val or contract_end_val):
            # Check for ANY existing contract assignment for this employee (active or not)
            ec = EmployeeContract.query.filter_by(
                employee_id=emp.id, contract_id=emp.contract_id
            ).first()
            if not ec:
                # Check for assignment with a different contract_id — update it
                existing = EmployeeContract.query.filter_by(
                    employee_id=emp.id,
                ).order_by(EmployeeContract.id.desc()).first()
                if existing:
                    existing.contract_id = emp.contract_id
                    ec = existing
                else:
                    ec = EmployeeContract(employee_id=emp.id, contract_id=emp.contract_id)
                    db.session.add(ec)
            cs = _clean_date(contract_start_val)
            ce = _clean_date(contract_end_val)
            if cs:
                ec.valid_from = cs
            if ce:
                ec.valid_to = ce

        # ── Junction tables: planning unit assignment ──
        pu_start_val = _get_val(row, "Planning Unit Start Date") or _get_val(row, "Start Date")
        pu_end_val   = _get_val(row, "Planning Unit End Date") or _get_val(row, "End Date")
        if emp.planning_unit_id:
            epu = EmployeePlanningUnit.query.filter_by(
                employee_id=emp.id, planning_unit_id=emp.planning_unit_id
            ).first()
            if not epu:
                existing = EmployeePlanningUnit.query.filter_by(
                    employee_id=emp.id,
                ).order_by(EmployeePlanningUnit.id.desc()).first()
                if existing:
                    existing.planning_unit_id = emp.planning_unit_id
                    epu = existing
                else:
                    epu = EmployeePlanningUnit(
                        employee_id=emp.id,
                        planning_unit_id=emp.planning_unit_id,
                        priority=1,
                    )
                    db.session.add(epu)
            # Close out any OTHER active PU assignments that don't match
            # the current sheet value — the Google Sheet is the source of truth
            stale = EmployeePlanningUnit.query.filter(
                EmployeePlanningUnit.employee_id == emp.id,
                EmployeePlanningUnit.planning_unit_id != emp.planning_unit_id,
                EmployeePlanningUnit.valid_to.is_(None),
            ).all()
            for s in stale:
                s.valid_to = date.today()
                if str(emp_id) == "1382":
                    log.info("DEBUG emp 1382: closing stale PU assignment id=%s pu_id=%s", s.id, s.planning_unit_id)
            ps = _clean_date(pu_start_val)
            pe = _clean_date(pu_end_val)
            if ps:
                epu.valid_from = ps
            if pe:
                epu.valid_to = pe
            else:
                # Update existing assignment's dates if provided
                ps = _clean_date(pu_start_val)
                pe = _clean_date(pu_end_val)
                if ps and not epu.valid_from:
                    epu.valid_from = ps
                if pe and not epu.valid_to:
                    epu.valid_to = pe

        # ── Junction tables: skill mappings from "All Skills" ──
        if i <= 5 or str(emp_id) in ("1202", "1381"):
            log.info("SKILLS row %d (emp %s): skills_val=%r  row_keys=%s", i, emp_id, skills_val[:80] if skills_val else skills_val, list(row.keys())[:30])
        if skills_val:
            skill_start = _clean_date(_get_val(row, "Latest Skill Start")) or _clean_date(_get_val(row, "Start Date"))
            skill_end   = _clean_date(_get_val(row, "Latest Skill End")) or _clean_date(_get_val(row, "End Date"))
            for skill_name in skills_val.split(","):
                skill_name = skill_name.strip()
                if not skill_name:
                    continue
                sg = _get_or_create_skill_group(skill_name)
                if sg:
                    sm = SkillMapping.query.filter_by(
                        employee_id=emp.id, skill_group_id=sg.id
                    ).first()
                    if not sm:
                        sm = SkillMapping(
                            employee_id=emp.id,
                            skill_group_id=sg.id,
                            proficiency=3,
                            priority=1,
                            is_active=True,
                        )
                        if skill_start:
                            sm.valid_from = skill_start
                        if skill_end:
                            sm.valid_to = skill_end
                        db.session.add(sm)
                        log.info("SKILL CREATED: emp %s -> %s (from=%s to=%s)", emp_id, skill_name, skill_start, skill_end)
                    else:
                        # Update existing skill mapping dates if missing
                        if skill_start and not sm.valid_from:
                            sm.valid_from = skill_start
                        if skill_end and not sm.valid_to:
                            sm.valid_to = skill_end

        # ── Junction tables: selections from "All Selections" ──
        selections_val = _get_val(row, "All Selections")
        if selections_val:
            sel_start = _clean_date(_get_val(row, "Start Date"))
            sel_end   = _clean_date(_get_val(row, "End Date"))
            for sel_name in selections_val.split(","):
                sel_name = sel_name.strip()
                if not sel_name:
                    continue
                sel = Selection.query.filter(
                    db.func.lower(Selection.name) == sel_name.lower()
                ).first()
                if not sel:
                    sel = Selection(name=sel_name, is_active=True)
                    db.session.add(sel)
                    db.session.flush()
                sm_sel = SelectionMember.query.filter_by(
                    employee_id=emp.id, selection_id=sel.id
                ).first()
                if not sm_sel:
                    sm_sel = SelectionMember(
                        employee_id=emp.id,
                        selection_id=sel.id,
                    )
                    if sel_start:
                        sm_sel.valid_from = sel_start
                    if sel_end:
                        sm_sel.valid_to = sel_end
                    db.session.add(sm_sel)
                else:
                    if sel_start and not sm_sel.valid_from:
                        sm_sel.valid_from = sel_start
                    if sel_end and not sm_sel.valid_to:
                        sm_sel.valid_to = sel_end

        if (i <= 5 or str(emp_id) == "1202") and not is_new:
            modified = db.session.is_modified(emp)
            log.info("AFTER row %d (emp %s): modified=%s status=%r start_date=%r end_date=%r",
                     i, emp_id, modified, emp.status, emp.start_date, emp.end_date)

        # Clean up future schedules when employee goes Inactive
        if emp.status == "Inactive" and not is_new:
            from app.models import Schedule as _Sched, ShiftSegment as _Seg
            from datetime import date as _today_date
            _future = [s.id for s in _Sched.query.filter(
                _Sched.employee_id == emp.id,
                _Sched.schedule_date >= _today_date.today(),
            ).all()]
            if _future:
                _Seg.query.filter(_Seg.schedule_id.in_(_future)).delete(synchronize_session=False)
                _Sched.query.filter(_Sched.id.in_(_future)).delete(synchronize_session=False)
                log.info("Cleaned %d future schedules for inactive employee %s", len(_future), emp_id)

        imported += 1

    db.session.flush()
    log.info("Post-flush: dirty=%d", len(db.session.dirty))
    return imported, skipped, errors


def _import_forecast(rows):
    """Forecast intervals. Upserts on (LOB, Timestamp).
    Supports either a combined Timestamp column or separate Date + Time columns.
    Uses batch processing for large files.
    """
    from app.models import db, ForecastInterval
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    imported, skipped = 0, 0
    errors = []
    unit_id_cache = {}
    BATCH_SIZE = 500
    batch = []

    for i, row in enumerate(rows, start=2):
        lob = _get_val(row, "LOB")
        if not lob:
            skipped += 1
            continue
        ts = _resolve_timestamp(row)
        if not ts:
            skipped += 1
            if len(errors) < 50:
                errors.append(f"Row {i}: bad timestamp")
            continue
        if lob not in unit_id_cache:
            unit = _get_or_create_unit(lob)
            unit_id_cache[lob] = unit.id if unit else None
        unit_id = unit_id_cache[lob]
        if not unit_id:
            skipped += 1
            continue
        batch.append({
            "planning_unit_id": unit_id,
            "timestamp": ts,
            "offered": _num(_get_val(row, "Offered")),
            "aht": _num(_get_val(row, "AHT")),
            "source": "upload",
        })
        if len(batch) >= BATCH_SIZE:
            imported += _upsert_forecast_batch(db, ForecastInterval, batch)
            batch = []

    if batch:
        imported += _upsert_forecast_batch(db, ForecastInterval, batch)
    db.session.flush()
    return imported, skipped, errors


def _upsert_forecast_batch(db, ForecastInterval, batch):
    """Bulk upsert a batch of forecast rows. Deletes existing matches then bulk inserts."""
    from sqlalchemy import and_, tuple_
    try:
        # Delete existing rows matching (planning_unit_id, timestamp) pairs
        keys = [(r["planning_unit_id"], r["timestamp"]) for r in batch]
        ForecastInterval.query.filter(
            tuple_(ForecastInterval.planning_unit_id, ForecastInterval.timestamp).in_(keys)
        ).delete(synchronize_session=False)
        db.session.bulk_insert_mappings(ForecastInterval, batch)
        db.session.commit()
        db.session.expunge_all()
        return len(batch)
    except Exception:
        db.session.rollback()
        count = 0
        for rec_data in batch:
            try:
                rec = ForecastInterval.query.filter_by(
                    planning_unit_id=rec_data["planning_unit_id"],
                    timestamp=rec_data["timestamp"],
                ).first()
                if not rec:
                    rec = ForecastInterval(**rec_data)
                    db.session.add(rec)
                else:
                    for k, v in rec_data.items():
                        setattr(rec, k, v)
                count += 1
            except Exception:
                pass
        db.session.flush()
        return count


def _import_requirements(rows):
    """Requirement intervals. Upserts on (LOB, Timestamp)."""
    from app.models import db, RequirementInterval
    imported, skipped = 0, 0
    errors = []
    for i, row in enumerate(rows, start=2):
        ts_str = _get_val(row, "Timestamp")
        lob    = _get_val(row, "LOB")
        if not ts_str or not lob:
            skipped += 1
            continue
        unit = _get_or_create_unit(lob)
        ts = _parse_ts(ts_str)
        if not ts:
            skipped += 1
            errors.append(f"Row {i}: bad timestamp '{ts_str}'")
            continue
        rec = RequirementInterval.query.filter_by(planning_unit_id=unit.id, timestamp=ts).first()
        if not rec:
            rec = RequirementInterval(planning_unit_id=unit.id, timestamp=ts, source="upload")
            db.session.add(rec)
        rec.agents_required = _num(_get_val(row, "Agents Required"))
        rec.source = "upload"
        imported += 1
    db.session.flush()
    return imported, skipped, errors


def _import_accommodations(rows):
    from app.models import db, Accommodation, Employee, org_scope_emp
    imported, skipped = 0, 0
    errors = []
    for i, row in enumerate(rows, start=2):
        emp_name = _get_val(row, "Employee")
        if not emp_name:
            skipped += 1
            continue
        parts = emp_name.split(None, 1)
        first = parts[0] if parts else ""
        last = parts[1] if len(parts) > 1 else ""
        emp = org_scope_emp().filter_by(first_name=first, last_name=last).first()
        if not emp:
            skipped += 1
            errors.append(f"Row {i}: employee '{emp_name}' not found in database")
            continue

        # Update or create
        accom = Accommodation.query.filter_by(employee_id=emp.id).first()
        if not accom:
            accom = Accommodation(employee_id=emp.id)
            db.session.add(accom)
        for day in ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]:
            val = _get_val(row, day)
            if val:
                setattr(accom, day.lower(), val)
        ss = _get_val(row, "Shift Start")
        if ss:
            accom.shift_start = ss
        se = _get_val(row, "Shift End")
        if se:
            accom.shift_end = se
        notes = _get_val(row, "Notes")
        if notes:
            accom.notes = notes
        imported += 1
    db.session.flush()
    return imported, skipped, errors


def _import_pto(rows):
    from app.models import db, PTOEntry, Employee, org_scope_emp
    imported, skipped = 0, 0
    errors = []
    for i, row in enumerate(rows, start=2):
        emp_name   = _get_val(row, "Employee")
        start_str  = _get_val(row, "Start Date")
        end_str    = _get_val(row, "End Date")
        if not emp_name or not start_str or not end_str:
            skipped += 1
            continue
        parts = emp_name.split(None, 1)
        first = parts[0] if parts else ""
        last = parts[1] if len(parts) > 1 else ""
        emp = org_scope_emp().filter_by(first_name=first, last_name=last).first()
        if not emp:
            skipped += 1
            errors.append(f"Row {i}: employee '{emp_name}' not found")
            continue
        try:
            sd = datetime.strptime(start_str[:10], "%Y-%m-%d").date()
            ed = datetime.strptime(end_str[:10], "%Y-%m-%d").date()
        except ValueError:
            skipped += 1
            errors.append(f"Row {i}: bad date format")
            continue
        entry = PTOEntry(
            employee_id=emp.id,
            start_date=sd,
            end_date=ed,
            pto_type=_get_val(row, "Type") or "full",
            note=_get_val(row, "Note"),
        )
        db.session.add(entry)
        imported += 1
    db.session.flush()
    return imported, skipped, errors


def _parse_ts(ts_str):
    """Parse 'YYYY-MM-DD HH:MM[:SS]' or 'YYYY-MM-DD'; returns datetime or None."""
    ts_str = str(ts_str or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%m/%d/%Y %H:%M", "%m/%d/%Y"):
        try:
            return datetime.strptime(ts_str[:19], fmt)
        except Exception:
            continue
    return None


def _resolve_timestamp(row):
    """Resolve a timestamp from either a single Timestamp column or separate Date + Time columns.

    Handles:
      - Combined Timestamp column: "2023-01-01 09:00" (a full datetime)
      - Separate Date + Time columns: Date="2023-01-01", Time/Timestamp="09:00"
      - Excel datetime/time objects in either column
    Returns datetime or None.
    """
    import datetime as dt_mod

    # Grab raw values (before string conversion) to detect Excel types
    ts_raw_obj = row.get("Timestamp") or row.get("timestamp") or None
    date_raw_obj = row.get("Date") or row.get("date") or None
    time_raw_obj = row.get("Time") or row.get("time") or None

    # If Timestamp is a full datetime (not just a time), use it directly
    if isinstance(ts_raw_obj, dt_mod.datetime):
        return ts_raw_obj
    if isinstance(ts_raw_obj, str) and ts_raw_obj.strip():
        ts = _parse_ts(ts_raw_obj)
        if ts and ts.hour + ts.minute > 0:
            return ts
        # If it parsed to midnight with no time component, it might be just a date
        if ts and date_raw_obj is None:
            return ts

    # We have separate Date + Time (or Timestamp is just a time value)
    # Resolve the date part
    date_part = None
    if isinstance(date_raw_obj, dt_mod.datetime):
        date_part = date_raw_obj.date()
    elif isinstance(date_raw_obj, dt_mod.date):
        date_part = date_raw_obj
    elif date_raw_obj:
        date_str = str(date_raw_obj).strip()
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y",
                    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                date_part = dt_mod.datetime.strptime(date_str[:19], fmt).date()
                break
            except Exception:
                continue

    if not date_part:
        return None

    # Resolve the time part — check Time column first, then Timestamp column
    time_part = None
    for t_obj in (time_raw_obj, ts_raw_obj):
        if t_obj is None:
            continue
        if isinstance(t_obj, dt_mod.time):
            time_part = t_obj
            break
        if isinstance(t_obj, dt_mod.datetime):
            time_part = t_obj.time()
            break
        t_str = str(t_obj).strip()
        if not t_str:
            continue
        # Handle Excel serial time (e.g. 0.375 = 09:00, 0.75 = 18:00)
        try:
            t_num = float(t_str)
            if 0 <= t_num < 1:
                total_secs = int(round(t_num * 86400))
                time_part = dt_mod.time(total_secs // 3600, (total_secs % 3600) // 60)
                break
        except (ValueError, TypeError):
            pass
        for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M:%S %p"):
            try:
                time_part = dt_mod.datetime.strptime(t_str, fmt).time()
                break
            except Exception:
                continue
        if time_part:
            break

    if not time_part:
        time_part = dt_mod.time(0, 0)

    return dt_mod.datetime.combine(date_part, time_part)


def _num(v, default=0):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _import_actuals(rows, import_mode="replace"):
    """Interval call actuals. Upserts on (LOB, Timestamp).
    Supports either a combined Timestamp column or separate Date + Time columns.
    Uses batch processing for large files (176K+ rows).
    import_mode: "replace" overwrites existing, "add" sums volume to existing.
    """
    from app.models import db, IntervalActual
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    imported, skipped = 0, 0
    errors = []
    unit_id_cache = {}  # lob_name -> unit.id (int, survives expunge)
    BATCH_SIZE = 500

    # Pre-aggregate: SUM count fields across all routes per (pu_id, timestamp)
    # and compute weighted averages for rate fields (ASA/AHT weighted by answered).
    batch_dedup = {}
    for i, row in enumerate(rows, start=2):
        lob = _get_val(row, "LOB")
        ts = _resolve_timestamp(row)
        if not ts or not lob:
            skipped += 1
            if lob and not ts:
                if len(errors) < 50:
                    errors.append(f"Row {i}: bad timestamp")
            continue

        if lob not in unit_id_cache:
            unit = _get_or_create_unit(lob)
            unit_id_cache[lob] = unit.id if unit else None
        unit_id = unit_id_cache[lob]
        if not unit_id:
            skipped += 1
            continue

        # Capture route_id from CSV if available (use empty string instead of NULL
        # so the unique constraint works for dedup)
        csv_route_id = _get_val(row, "Route ID") or _get_val(row, "Route") or ""

        offered = int(_num(_get_val(row, "Offered")))
        ans_raw = _get_val(row, "Answered")
        answered = int(_num(ans_raw)) if ans_raw not in (None, "") else offered
        aw = _get_val(row, "Answered Within")
        answered_within = int(_num(aw)) if aw not in (None, "") else answered
        abandoned = int(_num(_get_val(row, "Abandoned")))
        rolled = int(_num(_get_val(row, "Rolled")))
        asa_raw = _get_val(row, "ASA"); aht_raw = _get_val(row, "AHT"); mq = _get_val(row, "Max Queued")
        asa = _num(asa_raw) if asa_raw not in (None, "") else None
        aht = _num(aht_raw) if aht_raw not in (None, "") else None
        max_q = int(_num(mq)) if mq not in (None, "") else None

        key = (unit_id, csv_route_id, ts)
        prev = batch_dedup.get(key)
        if prev is None:
            batch_dedup[key] = {
                "planning_unit_id": unit_id, "timestamp": ts,
                "route_id": csv_route_id,
                "offered": offered, "answered": answered,
                "answered_within": answered_within, "abandoned": abandoned,
                "rolled": rolled, "max_queued": max_q,
                "asa_secs": asa, "aht_secs": aht,
                "_asa_sum": ((asa or 0) * answered) if asa is not None else 0,
                "_aht_sum": ((aht or 0) * answered) if aht is not None else 0,
                "_ans_for_avg": answered if (asa is not None or aht is not None) else 0,
                "source": "upload",
            }
        else:
            prev["offered"] += offered
            prev["answered"] += answered
            prev["answered_within"] += answered_within
            prev["abandoned"] += abandoned
            prev["rolled"] += rolled
            if max_q is not None:
                prev["max_queued"] = max(prev["max_queued"] or 0, max_q)
            if asa is not None:
                prev["_asa_sum"] += (asa * answered)
            if aht is not None:
                prev["_aht_sum"] += (aht * answered)
            if asa is not None or aht is not None:
                prev["_ans_for_avg"] += answered

        if len(batch_dedup) >= BATCH_SIZE:
            _finalize_aggregated_batch(batch_dedup)
            imported += _upsert_actuals_batch(db, IntervalActual, list(batch_dedup.values()), mode=import_mode)
            batch_dedup = {}

    # Flush remaining
    if batch_dedup:
        _finalize_aggregated_batch(batch_dedup)
        imported += _upsert_actuals_batch(db, IntervalActual, list(batch_dedup.values()), mode=import_mode)

    db.session.flush()
    return imported, skipped, errors


def _finalize_aggregated_batch(batch_dedup):
    """Compute weighted averages and remove internal tracking fields."""
    for vals in batch_dedup.values():
        ans = vals.pop("_ans_for_avg", 0)
        asa_sum = vals.pop("_asa_sum", 0)
        aht_sum = vals.pop("_aht_sum", 0)
        vals["asa_secs"] = round(asa_sum / ans, 1) if ans > 0 and asa_sum else None
        vals["aht_secs"] = round(aht_sum / ans, 1) if ans > 0 and aht_sum else None


def _upsert_actuals_batch(db, IntervalActual, batch, mode="replace"):
    """Bulk upsert a batch of actuals rows using PostgreSQL ON CONFLICT.
    mode='replace': overwrite existing values.
    mode='add': sum count fields, weighted-average rate fields.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    try:
        tbl = IntervalActual.__table__
        stmt = pg_insert(tbl).values(batch)
        if mode == "add":
            stmt = stmt.on_conflict_do_update(
                constraint="uq_actual_unit_route_ts",
                set_={
                    "offered": tbl.c.offered + stmt.excluded.offered,
                    "answered": tbl.c.answered + stmt.excluded.answered,
                    "answered_within": tbl.c.answered_within + stmt.excluded.answered_within,
                    "abandoned": tbl.c.abandoned + stmt.excluded.abandoned,
                    "rolled": tbl.c.rolled + stmt.excluded.rolled,
                    # Weighted-average AHT: (old_ans * old_aht + new_ans * new_aht) / total_ans
                    "aht_secs": db.case(
                        (tbl.c.answered + stmt.excluded.answered > 0,
                         (tbl.c.answered * db.func.coalesce(tbl.c.aht_secs, 0) +
                          stmt.excluded.answered * db.func.coalesce(stmt.excluded.aht_secs, 0)) /
                         (tbl.c.answered + stmt.excluded.answered)),
                        else_=stmt.excluded.aht_secs,
                    ),
                    "asa_secs": db.case(
                        (tbl.c.answered + stmt.excluded.answered > 0,
                         (tbl.c.answered * db.func.coalesce(tbl.c.asa_secs, 0) +
                          stmt.excluded.answered * db.func.coalesce(stmt.excluded.asa_secs, 0)) /
                         (tbl.c.answered + stmt.excluded.answered)),
                        else_=stmt.excluded.asa_secs,
                    ),
                    "max_queued": db.func.greatest(
                        db.func.coalesce(tbl.c.max_queued, 0),
                        db.func.coalesce(stmt.excluded.max_queued, 0),
                    ),
                    "source": stmt.excluded.source,
                },
            )
        else:
            stmt = stmt.on_conflict_do_update(
                constraint="uq_actual_unit_route_ts",
                set_={
                    "offered": stmt.excluded.offered,
                    "answered": stmt.excluded.answered,
                    "answered_within": stmt.excluded.answered_within,
                    "abandoned": stmt.excluded.abandoned,
                    "rolled": stmt.excluded.rolled,
                    "asa_secs": stmt.excluded.asa_secs,
                    "aht_secs": stmt.excluded.aht_secs,
                    "max_queued": stmt.excluded.max_queued,
                    "source": stmt.excluded.source,
                },
            )
        db.session.execute(stmt)
        db.session.commit()
        db.session.expunge_all()  # free tracked objects from memory
        return len(batch)
    except Exception:
        db.session.rollback()
        # Fallback: row-by-row for this batch
        count = 0
        for rec_data in batch:
            try:
                rec = IntervalActual.query.filter_by(
                    planning_unit_id=rec_data["planning_unit_id"],
                    timestamp=rec_data["timestamp"],
                ).first()
                if not rec:
                    rec = IntervalActual(**rec_data)
                    db.session.add(rec)
                else:
                    for k, v in rec_data.items():
                        setattr(rec, k, v)
                count += 1
            except Exception:
                pass
        db.session.flush()
        return count


def _import_agent_status(rows):
    """Agent status periods keyed by external Employee ID."""
    from app.models import db, Employee, AgentStatusEvent, org_scope_emp
    imported, skipped = 0, 0
    errors = []
    emp_cache = {}
    for i, row in enumerate(rows, start=2):
        ext_id = str(_get_val(row, "Employee ID") or "").strip()
        status = str(_get_val(row, "Status") or "").strip()
        start = _parse_ts(_get_val(row, "Start"))
        end = _parse_ts(_get_val(row, "End"))
        if not ext_id or not status or not start:
            skipped += 1
            continue
        if ext_id not in emp_cache:
            emp_cache[ext_id] = org_scope_emp().filter(
                (Employee.employee_id == ext_id) |
                (Employee.external_id_1 == ext_id) |
                (Employee.external_id_2 == ext_id)
            ).first()
        emp = emp_cache[ext_id]
        if not emp:
            skipped += 1
            errors.append(f"Row {i}: unknown employee '{ext_id}'")
            continue
        existing = AgentStatusEvent.query.filter_by(employee_id=emp.id, start_ts=start).first()
        if existing:
            existing.status = status; existing.end_ts = end
        else:
            db.session.add(AgentStatusEvent(employee_id=emp.id, status=status,
                                            start_ts=start, end_ts=end, source="upload"))
        imported += 1
    db.session.flush()
    return imported, skipped, errors


# ═══════════════════════════════════════════════════════════════
# ACTIVITIES / SEGMENT CODES IMPORT
# ═══════════════════════════════════════════════════════════════

def _bool_val(val):
    """Convert a cell value to boolean. None/empty → None (skip)."""
    if val is None or str(val).strip() == "":
        return None
    return str(val).strip().lower() in ("true", "yes", "1", "y")


def _int_val(val):
    """Convert a cell value to int, or None."""
    if val is None or str(val).strip() == "":
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def _import_activities(rows):
    """Import or update SegmentCode activities. Upserts on code."""
    from app.models import db, SegmentCode
    imported, skipped = 0, 0
    errors = []
    for i, row in enumerate(rows, start=2):
        code = str(_get_val(row, "Code") or "").strip()
        label = str(_get_val(row, "Label") or "").strip()
        if not code or not label:
            skipped += 1
            errors.append(f"Row {i}: missing Code or Label")
            continue

        existing = SegmentCode.query.filter_by(code=code).first()
        sc = existing or SegmentCode(code=code)
        sc.label = label

        # Simple string fields
        for csv_col, attr in [
            ("Color", "color"), ("Activity Type", "activity_type"),
            ("Activity Category", "activity_category"),
            ("Official Name", "official_name"), ("Abbreviation", "abbreviation"),
            ("Shortcut", "shortcut"), ("External IDs", "external_ids"),
        ]:
            v = _get_val(row, csv_col)
            if v:
                setattr(sc, attr, str(v).strip())

        # Parent code (resolve to id)
        parent_code = _get_val(row, "Parent Code")
        if parent_code:
            parent = SegmentCode.query.filter_by(code=str(parent_code).strip()).first()
            if parent:
                sc.parent_id = parent.id

        # Boolean fields
        for csv_col, attr in [
            ("Is Productive", "is_productive"), ("Is Paid", "is_paid"),
            ("Is Multi-Activity", "is_multi_activity"),
            ("Is Replaceable", "is_replaceable"), ("Is Plannable", "is_plannable"),
            ("Is Requestable", "is_requestable"), ("Is Exchangeable", "is_exchangeable"),
            ("Allow Full Day", "allow_full_day"),
            ("Can Be Day Status", "can_be_day_status"), ("Is Flexible", "is_flexible"),
        ]:
            bv = _bool_val(_get_val(row, csv_col))
            if bv is not None:
                setattr(sc, attr, bv)

        # Integer fields
        for csv_col, attr in [
            ("Importance", "importance"), ("Priority", "priority"),
            ("Offset Mins", "offset_mins"), ("Duration Mins", "duration_mins"),
            ("Window Start Mins", "window_start_mins"),
            ("Window End Mins", "window_end_mins"),
        ]:
            iv = _int_val(_get_val(row, csv_col))
            if iv is not None:
                setattr(sc, attr, iv)

        if not existing:
            db.session.add(sc)
        imported += 1

    db.session.flush()
    return imported, skipped, errors


# ═══════════════════════════════════════════════════════════════
# CONTRACTS IMPORT
# ═══════════════════════════════════════════════════════════════

def _import_contracts(rows):
    """Import or update Contract templates. Upserts on name."""
    from app.models import db, Contract
    imported, skipped = 0, 0
    errors = []
    for i, row in enumerate(rows, start=2):
        name = str(_get_val(row, "Name") or "").strip()
        if not name:
            skipped += 1
            errors.append(f"Row {i}: missing Name")
            continue

        existing = Contract.query.filter_by(name=name).first()
        c = existing or Contract(name=name)

        # String fields
        for csv_col, attr in [
            ("Abbreviation", "abbreviation"), ("Color", "color"),
            ("Contract Type", "contract_type"),
            ("Workdays Calculation", "workdays_calculation"),
        ]:
            v = _get_val(row, csv_col)
            if v:
                setattr(c, attr, str(v).strip())

        # Float fields
        for csv_col, attr in [
            ("Daily Hours Min", "daily_hours_min"),
            ("Daily Hours Target", "daily_hours_target"),
            ("Daily Hours Max", "daily_hours_max"),
            ("Weekly Hours Min", "weekly_hours_min"),
            ("Weekly Hours Target", "weekly_hours_target"),
            ("Weekly Hours Max", "weekly_hours"),
            ("Monthly Hours Max", "monthly_hours_max"),
            ("Min Rest Hours", "min_rest_hours"),
            ("Break After Hours", "break_after_hours"),
        ]:
            v = _get_val(row, csv_col)
            if v:
                try: setattr(c, attr, float(v))
                except (ValueError, TypeError): pass

        # Integer fields
        for csv_col, attr in [
            ("Days Per Week", "days_per_week"),
            ("Break Duration Mins", "break_duration_mins"),
            ("Lunch Duration Mins", "lunch_duration_mins"),
            ("Max Consecutive Days", "max_consecutive_days"),
            ("Min Days Per Week", "min_days_per_week"),
            ("Max Days Per Week", "max_days_per_week"),
            ("Min Days Off Per Week", "min_days_off_per_week"),
            ("Max Night Shifts Week", "max_night_shifts_week"),
            ("Max Night Shifts Month", "max_night_shifts_month"),
        ]:
            iv = _int_val(_get_val(row, csv_col))
            if iv is not None:
                setattr(c, attr, iv)

        # Boolean fields
        for csv_col, attr in [
            ("Overtime Eligible", "overtime_eligible"),
        ]:
            bv = _bool_val(_get_val(row, csv_col))
            if bv is not None:
                setattr(c, attr, bv)

        if not existing:
            db.session.add(c)
        imported += 1

    db.session.flush()
    return imported, skipped, errors


# ═══════════════════════════════════════════════════════════════
# PLANNING UNITS IMPORT
# ═══════════════════════════════════════════════════════════════

def _import_planning_units(rows):
    """Import or update Planning Units with optional business hours. Upserts on name."""
    from app.models import db, PlanningUnit, PlanningUnitBusinessHours, org_scope_pu
    imported, skipped = 0, 0
    errors = []
    day_pairs = [
        ("Mon", "monday"), ("Tue", "tuesday"), ("Wed", "wednesday"),
        ("Thu", "thursday"), ("Fri", "friday"), ("Sat", "saturday"), ("Sun", "sunday"),
    ]
    for i, row in enumerate(rows, start=2):
        name = str(_get_val(row, "Name") or "").strip()
        if not name:
            skipped += 1
            errors.append(f"Row {i}: missing Name")
            continue

        existing = org_scope_pu().filter_by(name=name).first()
        pu = existing or PlanningUnit(name=name)

        desc = _get_val(row, "Description")
        if desc:
            pu.description = str(desc).strip()
        tz = _get_val(row, "Timezone")
        if tz:
            pu.timezone = str(tz).strip()
        active = _bool_val(_get_val(row, "Is Active"))
        if active is not None:
            pu.is_active = active

        if not existing:
            db.session.add(pu)
            db.session.flush()  # need pu.id for business hours

        # Business hours per day (e.g. "Mon Open"="08:00", "Mon Close"="22:00")
        for prefix, day_type in day_pairs:
            open_val = _get_val(row, f"{prefix} Open")
            close_val = _get_val(row, f"{prefix} Close")
            if open_val and close_val:
                open_str = str(open_val).strip()
                close_str = str(close_val).strip()
                # Upsert: find existing row for this day type
                bh = PlanningUnitBusinessHours.query.filter_by(
                    planning_unit_id=pu.id, day_type=day_type
                ).first()
                if bh:
                    bh.open_time = open_str
                    bh.close_time = close_str
                else:
                    db.session.add(PlanningUnitBusinessHours(
                        planning_unit_id=pu.id, day_type=day_type,
                        open_time=open_str, close_time=close_str,
                    ))

        imported += 1

    db.session.flush()
    return imported, skipped, errors


# ═══════════════════════════════════════════════════════════════
# GOOGLE SHEET SYNC (employee headcount)
# ═══════════════════════════════════════════════════════════════

def _open_employee_sheet():
    """
    Open the employee headcount Google Sheet (external HR export).
    Uses EMPLOYEE_SHEET_KEY env var, falling back to AppSetting.
    Returns (worksheet, error_string).
    """
    try:
        import gspread
        from oauth2client.service_account import ServiceAccountCredentials
        scope = ["https://spreadsheets.google.com/feeds",
                 "https://www.googleapis.com/auth/drive"]

        sheet_key = os.environ.get("EMPLOYEE_SHEET_KEY", "")
        sa_file = os.environ.get("SERVICE_ACCOUNT_FILE", "service_account.json")
        sa_json = ""

        # Fall back to database settings
        if not sheet_key:
            try:
                from app.models import AppSetting
                sheet_key = AppSetting.get("employee_sheet_key", "")
            except Exception:
                log.warning("Failed to read employee_sheet_key from DB settings", exc_info=True)

        # Fall back to the Headcount data feed's sheet key
        if not sheet_key:
            try:
                from app.models import DataFeed, org_scope
                feed = org_scope(DataFeed.query, DataFeed).filter_by(feed_type="employees", is_active=True).first()
                if feed and feed.sheet_key:
                    sheet_key = feed.sheet_key
                    if feed.service_account_json:
                        sa_json = feed.service_account_json
            except Exception:
                log.warning("Failed to read employee feed sheet key", exc_info=True)

        if not sheet_key:
            return None, "No employee sheet key configured. Set EMPLOYEE_SHEET_KEY in environment or in Settings → Connections."

        # Try JSON creds from DB first, then file
        try:
            from app.models import AppSetting
            sa_json = AppSetting.get("google_service_account_json", "")
        except Exception:
            log.warning("Failed to read google_service_account_json from DB settings", exc_info=True)

        if sa_json:
            import json
            creds_dict = json.loads(sa_json)
            creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, scope)
        elif sa_file and os.path.exists(sa_file):
            creds = ServiceAccountCredentials.from_json_keyfile_name(sa_file, scope)
        else:
            return None, "No service account credentials configured"

        client = gspread.authorize(creds)
        spreadsheet = client.open_by_key(sheet_key)
        # Try to find the EMPLOYEES tab, fall back to first sheet
        try:
            ws = spreadsheet.worksheet("EMPLOYEES")
        except Exception:
            ws = spreadsheet.sheet1
        return ws, None
    except Exception as e:
        return None, f"Could not open employee sheet: {e}"


@data_import_bp.route("/cleanup-sentinel-dates", methods=["POST"])
@admin_required
def cleanup_sentinel_dates():
    """One-time cleanup: null out 1900-01-01 (and other sentinel) dates across employees and junction tables."""
    from app.models import db, Employee, SkillMapping, EmployeeContract, EmployeePlanningUnit, org_scope_emp

    sentinels = [date(1900, 1, 1), date(4000, 1, 1), date(1111, 1, 1)]
    cleared = 0

    # Employee date fields (org-scoped)
    for attr in ["start_date", "end_date", "skill_start", "skill_end"]:
        for s in sentinels:
            count = org_scope_emp().filter(getattr(Employee, attr) == s).update(
                {attr: None}, synchronize_session=False
            )
            cleared += count

    # EmployeeContract
    for attr in ["valid_from", "valid_to"]:
        for s in sentinels:
            count = EmployeeContract.query.filter(getattr(EmployeeContract, attr) == s).update(
                {attr: None}, synchronize_session=False
            )
            cleared += count

    # EmployeePlanningUnit
    for attr in ["valid_from", "valid_to"]:
        for s in sentinels:
            count = EmployeePlanningUnit.query.filter(getattr(EmployeePlanningUnit, attr) == s).update(
                {attr: None}, synchronize_session=False
            )
            cleared += count

    # SkillMapping (valid_from / valid_to may not exist yet — handle gracefully)
    try:
        for attr in ["valid_from", "valid_to"]:
            for s in sentinels:
                count = SkillMapping.query.filter(getattr(SkillMapping, attr) == s).update(
                    {attr: None}, synchronize_session=False
                )
                cleared += count
    except Exception:
        pass  # columns may not exist yet

    db.session.commit()
    return jsonify(success=True, cleared=cleared,
                   message=f"Cleared {cleared} sentinel date values (1900-01-01, etc.)")


@data_import_bp.route("/sync-employees", methods=["POST"])
@admin_required
def sync_employees_from_sheet():
    """
    Pull employees from the connected HR Google Sheet and
    upsert them into the database.
    """
    dg = _demo_guard()
    if dg:
        return dg

    user = get_current_user()
    active_only = request.json.get("active_only", False) if request.is_json else False

    ws, err = _open_employee_sheet()
    if err:
        return jsonify({"success": False, "error": err})

    try:
        records = ws.get_all_records()
    except Exception as e:
        return jsonify({"success": False, "error": f"Could not read sheet: {e}"})

    if not records:
        return jsonify({"success": False, "error": "Sheet is empty"})

    # Filter to active employees if requested
    if active_only:
        records = [r for r in records if str(r.get("Status", "")).strip() in ("Active", "LOA")]

    log.info("Sheet sync started: %d rows (active_only=%s) by %s",
             len(records), active_only, user.get("email", ""))

    # Convert sheet records to the format _import_employees expects
    rows = []
    for rec in records:
        row = {}
        for k, v in rec.items():
            row[str(k).strip()] = str(v).strip() if v else ""
        rows.append(row)

    from app.models import db, DataUpload
    upload = DataUpload(
        filename="hr_sheet_sync",
        upload_type="employees",
        rows_total=len(rows),
        status="processing",
        uploaded_by=user.get("email", ""),
    )
    db.session.add(upload)
    db.session.flush()

    try:
        imported, skipped, errors = _import_employees(rows)
        upload.rows_imported = imported
        upload.rows_skipped = skipped
        upload.status = "complete"
        if errors:
            upload.error_detail = "\n".join(errors[:20])
        db.session.commit()

        log.info("Sheet sync complete: imported=%d skipped=%d", imported, skipped)
        return jsonify({
            "success": True,
            "imported": imported,
            "skipped": skipped,
            "total": len(rows),
            "errors": errors[:10],
            "source": "employee_sheet_sync",
        })
    except Exception as e:
        db.session.rollback()
        log.error("Sheet sync failed: %s", e)
        return jsonify({"success": False, "error": str(e)})


@data_import_bp.route("/sync-employees/preview", methods=["GET"])
@admin_required
def preview_sheet_sync():
    """
    Preview what the sheet sync would import — returns summary stats
    without writing anything.
    """
    ws, err = _open_employee_sheet()
    if err:
        return jsonify({"connected": False, "error": err})

    try:
        records = ws.get_all_records()
    except Exception as e:
        return jsonify({"connected": False, "error": f"Could not read sheet: {e}"})

    from collections import Counter
    statuses = Counter(str(r.get("Status", "")).strip() for r in records)
    planning_units = Counter(str(r.get("Planning Unit", "")).strip()
                             for r in records
                             if str(r.get("Status", "")).strip() == "Active")

    # Check how many already exist in DB
    from app.models import Employee, org_scope_emp
    existing_ids = {e.employee_id for e in org_scope_emp().with_entities(Employee.employee_id).all()}
    sheet_ids = {str(r.get("Employee ID", "")).strip() for r in records}
    new_count = len(sheet_ids - existing_ids)
    update_count = len(sheet_ids & existing_ids)

    return jsonify({
        "connected": True,
        "total_rows": len(records),
        "statuses": dict(statuses),
        "active_planning_units": dict(planning_units),
        "new_employees": new_count,
        "existing_employees": update_count,
    })


# ═══════════════════════════════════════════════════════════════
# LOA + ACCOMMODATION BULK IMPORT
# ═══════════════════════════════════════════════════════════════

def _parse_import_date(s):
    s = (s or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _fuzzy_match_employee(name, emp_by_name):
    """Try exact match, then first+last partial match."""
    name_lower = name.strip().lower()
    emp = emp_by_name.get(name_lower)
    if emp:
        return emp
    parts = name_lower.split()
    if len(parts) >= 2:
        first, last = parts[0], parts[-1]
        for key, e in emp_by_name.items():
            if first in key and last in key:
                return e
    return None


@data_import_bp.route("/import-loa-accommodations", methods=["POST"])
@admin_required
def import_loa_accommodations():
    """Bulk import LOA and Accommodation records from CSV/text upload.
    Expects multipart form with a 'file' field containing the multi-sheet export."""
    import re
    from app.models import (db, Employee, LeaveOfAbsence, Accommodation,
                            org_scope_emp)

    user = get_current_user()
    org_id = user.get("organization_id") if user else None

    f = request.files.get("file")
    if not f:
        return jsonify(success=False, error="No file uploaded"), 400

    content = f.read().decode("utf-8", errors="replace")

    # Split into sheets by "## Sheet name:" markers
    sheets = {}
    current_name = None
    current_lines = []
    for line in content.split('\n'):
        if line.startswith('## Sheet name: '):
            if current_name:
                sheets[current_name] = '\n'.join(current_lines)
            current_name = line.replace('## Sheet name: ', '').strip()
            current_lines = []
        else:
            current_lines.append(line)
    if current_name:
        sheets[current_name] = '\n'.join(current_lines)

    # Also support plain CSV (no sheet markers) — treat as single sheet
    if not sheets:
        sheets["data"] = content

    # Build employee name lookup (scoped to org)
    employees = org_scope_emp().all()
    emp_by_name = {}
    for emp in employees:
        full = f"{emp.first_name} {emp.last_name}".strip().lower()
        emp_by_name[full] = emp

    results = {"loa": {"created": 0, "skipped": 0, "not_found": []},
               "accommodations": {"created": 0, "skipped": 0, "not_found": []}}

    # ── Import LOA ──
    loa_text = sheets.get("LOA", "")
    if loa_text.strip():
        reader = csv.DictReader(io.StringIO(loa_text))
        for row in reader:
            archived = (row.get('archived', '') or '').strip().lower()
            if archived == 'yes':
                continue
            name = (row.get('name', '') or '').strip()
            if not name:
                continue

            emp = _fuzzy_match_employee(name, emp_by_name)
            if not emp:
                if name not in results["loa"]["not_found"]:
                    results["loa"]["not_found"].append(name)
                continue

            start = _parse_import_date(row.get('start_date', ''))
            if start:
                existing = LeaveOfAbsence.query.filter_by(
                    employee_id=emp.id, start_date=start).first()
                if existing:
                    results["loa"]["skipped"] += 1
                    continue

            reason = (row.get('loa_reason', '') or '').strip()
            leave_map = {'maternity': 'Maternity', 'paternity': 'Paternity',
                         'personal': 'Personal', 'medical': 'Medical',
                         'other': 'Other', '': 'Other'}
            leave_type = leave_map.get(reason.lower(), reason or 'Other')

            status_raw = (row.get('status', '') or '').strip().lower()
            returned = (row.get('returned', '') or '').strip().lower()
            if status_raw == 'active' and returned != 'yes':
                loa_status = 'Active'
            elif returned == 'yes':
                loa_status = 'Returned'
            elif status_raw == 'inactive':
                loa_status = 'Cancelled'
            else:
                loa_status = 'Active'

            db.session.add(LeaveOfAbsence(
                employee_id=emp.id, leave_type=leave_type,
                start_date=start,
                expected_return_date=_parse_import_date(row.get('return_date', '')),
                actual_return_date=_parse_import_date(row.get('return_date', '')) if returned == 'yes' else None,
                status=loa_status,
                notes=(row.get('notes', '') or '').strip(),
            ))
            results["loa"]["created"] += 1

    # ── Import Accommodations ──
    acc_text = sheets.get("ACCOMMODATIONS", "")
    if acc_text.strip():
        reader = csv.DictReader(io.StringIO(acc_text))
        for row in reader:
            status = (row.get('status', '') or '').strip()
            archived = (row.get('archived', '') or '').strip().lower()
            if archived == 'yes':
                continue
            if status.lower() != 'active':
                continue

            name = (row.get('name', '') or '').strip()
            if not name:
                continue

            emp = _fuzzy_match_employee(name, emp_by_name)
            if not emp:
                if name not in results["accommodations"]["not_found"]:
                    results["accommodations"]["not_found"].append(name)
                continue

            existing = Accommodation.query.filter_by(employee_id=emp.id).first()
            if existing:
                results["accommodations"]["skipped"] += 1
                continue

            def _parse_day(val):
                val = (val or "").strip()
                if not val or val.lower() == 'off':
                    return "off", "", ""
                if val.lower() == 'open':
                    return "fill", "", ""
                m = re.match(r'(\d{1,2}:\d{2})\s*[-–to ]+\s*(\d{1,2}:\d{2})', val)
                if m:
                    return "fill", m.group(1), m.group(2)
                return "fill", "", ""

            days = {}
            all_starts, all_ends = [], []
            for day_name, col in [('mon','monday'), ('tue','tuesday'), ('wed','wednesday'),
                                   ('thu','thursday'), ('fri','friday'), ('sat','saturday'),
                                   ('sun','sunday')]:
                code, s, e = _parse_day(row.get(col, ''))
                days[day_name] = code
                if s: all_starts.append(s)
                if e: all_ends.append(e)

            notes_parts = []
            accom_type = (row.get('accommodation_type', '') or '').strip()
            if accom_type:
                notes_parts.append(f"Type: {accom_type}")
            comments = (row.get('comments', '') or '').strip()
            if comments:
                notes_parts.append(comments)
            contract = (row.get('injixo_contract', '') or '').strip()
            if contract:
                notes_parts.append(f"Contract: {contract}")

            db.session.add(Accommodation(
                employee_id=emp.id,
                mon=days['mon'], tue=days['tue'], wed=days['wed'],
                thu=days['thu'], fri=days['fri'], sat=days['sat'], sun=days['sun'],
                shift_start=min(all_starts) if all_starts else "",
                shift_end=max(all_ends) if all_ends else "",
                start_date=_parse_import_date(row.get('start_date', '')),
                end_date=_parse_import_date(row.get('end_date', '')),
                notes="; ".join(notes_parts) if notes_parts else "",
            ))
            results["accommodations"]["created"] += 1

    db.session.commit()

    return jsonify(success=True, results=results)


@data_import_bp.route("/api/import-loa-json", methods=["POST"])
@admin_required
def import_loa_json():
    """Import LOA records from JSON. Expects {loa: [{employee_id, leave_type, start_date, ...}]}"""
    from app.models import db, LeaveOfAbsence
    data = request.get_json(silent=True) or {}
    rows = data.get("loa", [])
    created = skipped = 0
    for r in rows:
        emp_id = r.get("employee_id")
        start = _parse_import_date(r.get("start_date"))
        if not emp_id:
            continue
        if start:
            existing = LeaveOfAbsence.query.filter_by(employee_id=emp_id, start_date=start).first()
            if existing:
                skipped += 1
                continue
        db.session.add(LeaveOfAbsence(
            employee_id=emp_id, leave_type=r.get("leave_type", "Other"),
            start_date=start,
            expected_return_date=_parse_import_date(r.get("expected_return_date")),
            actual_return_date=_parse_import_date(r.get("actual_return_date")),
            status=r.get("status", "Active"),
            notes=r.get("notes", ""),
        ))
        created += 1
    db.session.commit()
    return jsonify(success=True, created=created, skipped=skipped)


@data_import_bp.route("/api/import-accommodations-json", methods=["POST"])
@admin_required
def import_accommodations_json():
    """Import Accommodation records from JSON."""
    from app.models import db, Accommodation
    data = request.get_json(silent=True) or {}
    rows = data.get("accommodations", [])
    created = skipped = 0
    for r in rows:
        emp_id = r.get("employee_id")
        if not emp_id:
            continue
        existing = Accommodation.query.filter_by(employee_id=emp_id).first()
        if existing:
            skipped += 1
            continue
        db.session.add(Accommodation(
            employee_id=emp_id,
            mon=r.get("mon", "fill"), tue=r.get("tue", "fill"), wed=r.get("wed", "fill"),
            thu=r.get("thu", "fill"), fri=r.get("fri", "fill"),
            sat=r.get("sat", "off"), sun=r.get("sun", "off"),
            shift_start=r.get("shift_start", ""), shift_end=r.get("shift_end", ""),
            start_date=_parse_import_date(r.get("start_date")),
            end_date=_parse_import_date(r.get("end_date")),
            notes=r.get("notes", ""),
        ))
        created += 1
    db.session.commit()
    return jsonify(success=True, created=created, skipped=skipped)
