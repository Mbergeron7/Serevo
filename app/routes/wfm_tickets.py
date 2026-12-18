"""
WFM Tickets — client-facing ticketing tool for team leads to submit
schedule changes, OT requests, and other WFM needs to WFM analysts.

Access: users with wfm_access=True can submit tickets.
        Admins/supervisors (WFM analysts) can manage all tickets.
"""
import csv
import io
import logging
from datetime import datetime, timezone, date, timedelta

from flask import Blueprint, render_template, request, jsonify, Response
from app.auth import login_required, get_current_user
from app.models import db, WfmTicket, WfmTicketComment, WfmTicketHistory, User, org_scope, org_get
from sqlalchemy import func, case

log = logging.getLogger(__name__)
wfm_tickets_bp = Blueprint("wfm_tickets", __name__, url_prefix="/wfm-tickets")


def _demo_guard():
    """Return a mock-success JSON response if the current user is a demo user, else None."""
    user = get_current_user()
    if user and user.get("is_demo"):
        return jsonify(success=True, demo=True, message="Changes are not saved in demo mode.")
    return None


def _utcnow():
    return datetime.now(timezone.utc)


def _has_wfm_access(user):
    """Check if user has WFM ticket access (wfm_access flag or admin/supervisor)."""
    role = user.get("role", "")
    if role in ("admin", "supervisor"):
        return True
    return bool(user.get("wfm_access"))


def _is_wfm_analyst(user):
    """WFM analysts are admins and supervisors — they manage tickets."""
    return user.get("role") in ("admin", "supervisor")


def _log_history(ticket_id, user_id, action, field=None, old_value=None, new_value=None):
    """Record an audit history entry."""
    entry = WfmTicketHistory(
        ticket_id=ticket_id,
        user_id=user_id,
        action=action,
        field=field,
        old_value=str(old_value) if old_value is not None else None,
        new_value=str(new_value) if new_value is not None else None,
    )
    db.session.add(entry)


# ── Main page ────────────────────────────────────────────────

@wfm_tickets_bp.route("/")
@login_required
def index():
    user = get_current_user()
    if not _has_wfm_access(user):
        return render_template("403.html"), 403
    # Build analyst list for assign dropdown
    analysts = []
    if _is_wfm_analyst(user):
        analysts = org_scope(User.query, User).filter(
            User.is_active == True,
            User.role.in_(["admin", "supervisor"])
        ).order_by(User.display_name).all()
        analysts = [{"id": a.id, "name": a.display_name} for a in analysts]
    return render_template("wfm_tickets/index.html", user=user,
                           is_analyst=_is_wfm_analyst(user),
                           analysts=analysts)


# ── API: list tickets ────────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets", methods=["POST"])
@login_required
def list_tickets():
    user = get_current_user()
    if not _has_wfm_access(user):
        return jsonify(success=False, error="No WFM access"), 403

    if user and user.get("is_demo"):
        from app.demo_data import get_demo_wfm_tickets
        return jsonify(success=True, tickets=get_demo_wfm_tickets(), total=3, page=1, per_page=50)

    data = request.get_json(silent=True) or {}
    status_filter = data.get("status")
    category_filter = data.get("category")
    show_archived = data.get("archived", False)
    show_deleted = data.get("deleted", False)
    search_text = (data.get("search") or "").strip()

    query = org_scope(WfmTicket.query, WfmTicket)

    # Team leads (non-analyst) see only their own tickets
    if not _is_wfm_analyst(user):
        query = query.filter_by(submitted_by=user["id"])

    # Active / archived / deleted filtering
    if show_deleted:
        query = query.filter_by(is_deleted=True)
    elif show_archived:
        query = query.filter_by(is_archived=True, is_deleted=False)
    else:
        query = query.filter_by(is_archived=False, is_deleted=False)

    if status_filter and status_filter != "all":
        query = query.filter_by(status=status_filter)
    if category_filter and category_filter != "all":
        query = query.filter_by(category=category_filter)
    if search_text:
        like = f"%{search_text}%"
        query = query.filter(
            db.or_(
                WfmTicket.subject.ilike(like),
                WfmTicket.affected_agents.ilike(like),
                WfmTicket.description.ilike(like),
            )
        )

    query = query.order_by(WfmTicket.created_at.desc())

    # Pagination
    page = max(int(data.get("page", 1)), 1)
    per_page = min(int(data.get("per_page", 50)), 200)
    total = query.count()
    tickets = query.offset((page - 1) * per_page).limit(per_page).all()

    strip = not _is_wfm_analyst(user)
    return jsonify(success=True, tickets=[t.to_dict(strip_internal=strip) for t in tickets],
                   total=total, page=page, per_page=per_page)


# ── API: create ticket ───────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/create", methods=["POST"])
@login_required
def create_ticket():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if not _has_wfm_access(user):
        return jsonify(success=False, error="No WFM access"), 403

    data = request.get_json(silent=True) or {}

    subject = (data.get("subject") or "").strip()
    description = (data.get("description") or "").strip()
    category = data.get("category", "general")
    priority = data.get("priority", "medium")

    if not subject or not description:
        return jsonify(success=False, error="Subject and description are required"), 400

    ticket = WfmTicket(
        subject=subject,
        description=description,
        category=category,
        priority=priority,
        submitted_by=user["id"],
        affected_agents=data.get("affected_agents"),
        lob=data.get("lob"),
        shift_time=data.get("shift_time"),
        overtime_hours=data.get("overtime_hours"),
        swap_with=data.get("swap_with"),
        action_type=data.get("action_type"),
        accommodation_type=data.get("accommodation_type"),
        has_documentation=data.get("has_documentation"),
        day_times=data.get("day_times"),
        contracted_hours=data.get("contracted_hours"),
        current_start=data.get("current_start"),
        current_end=data.get("current_end"),
        new_start=data.get("new_start"),
        new_end=data.get("new_end"),
        activity_name=data.get("activity_name"),
        skill_name=data.get("skill_name"),
        status_change=data.get("status_change"),
        date_mode=data.get("date_mode", "single"),
    )

    # Parse affected dates if provided
    affected_date = data.get("affected_date")
    if affected_date:
        try:
            ticket.affected_date = date.fromisoformat(affected_date)
        except (ValueError, TypeError):
            pass
    affected_date_end = data.get("affected_date_end")
    if affected_date_end:
        try:
            ticket.affected_date_end = date.fromisoformat(affected_date_end)
        except (ValueError, TypeError):
            pass

    db.session.add(ticket)
    db.session.flush()

    _log_history(ticket.id, user["id"], "created")
    db.session.commit()

    log.info(f"WFM ticket #{ticket.id} created by {user.get('email')} [{category}]")

    # Notify WFM analysts about new ticket
    try:
        from app.routes.notifications import notify_all_admins
        notify_all_admins(
            f"WFM Ticket: {subject}",
            f"New {priority} priority WFM ticket ({category}) from {user.get('display_name', user.get('email', 'a user'))}.",
            category="info",
            link="/wfm-tickets/",
        )
    except Exception:
        log.warning("Failed to notify analysts of WFM ticket", exc_info=True)

    return jsonify(success=True, ticket=ticket.to_dict())


# ── API: get single ticket with comments ─────────────────────

@wfm_tickets_bp.route("/api/tickets/<int:ticket_id>", methods=["GET"])
@login_required
def get_ticket(ticket_id):
    user = get_current_user()
    if not _has_wfm_access(user):
        return jsonify(success=False, error="No WFM access"), 403

    if user.get("is_demo"):
        from app.demo_data import get_demo_wfm_ticket
        data = get_demo_wfm_ticket(ticket_id)
        return jsonify(success=True, **data)

    ticket = org_get(WfmTicket, ticket_id)

    # Non-analysts can only view their own tickets
    is_analyst = _is_wfm_analyst(user)
    if not is_analyst and ticket.submitted_by != user["id"]:
        return jsonify(success=False, error="Forbidden"), 403

    comments = ticket.comments
    # Filter out internal comments for non-analysts
    if not is_analyst:
        comments = [c for c in comments if not c.is_internal]

    return jsonify(success=True, ticket=ticket.to_dict(strip_internal=not is_analyst),
                   comments=[c.to_dict() for c in comments])


# ── API: update ticket (analysts manage, submitters edit own) ─

@wfm_tickets_bp.route("/api/tickets/update", methods=["POST"])
@login_required
def update_ticket():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if not _has_wfm_access(user):
        return jsonify(success=False, error="No WFM access"), 403

    data = request.get_json(silent=True) or {}
    ticket_id = data.get("id")

    if not ticket_id:
        return jsonify(success=False, error="Missing ticket id"), 400

    ticket = org_get(WfmTicket, ticket_id)

    # Non-analysts can only update their own open tickets
    if not _is_wfm_analyst(user) and ticket.submitted_by != user["id"]:
        return jsonify(success=False, error="Forbidden"), 403

    if _is_wfm_analyst(user):
        if "status" in data and data["status"] != ticket.status:
            old_status = ticket.status
            ticket.status = data["status"]
            _log_history(ticket.id, user["id"], "status_change", "status", old_status, data["status"])
            # Auto-stamp closed_at / closed_by
            if data["status"] in ("closed", "resolved") and not ticket.closed_at:
                ticket.closed_at = _utcnow()
                ticket.closed_by = user["id"]
            elif data["status"] in ("open", "in_progress") and ticket.closed_at:
                # Re-opened — clear closed fields
                ticket.closed_at = None
                ticket.closed_by = None
        if "priority" in data and data["priority"] != ticket.priority:
            _log_history(ticket.id, user["id"], "priority_change", "priority", ticket.priority, data["priority"])
            ticket.priority = data["priority"]
        if "assigned_to" in data:
            new_assignee = data["assigned_to"] or None
            if new_assignee != ticket.assigned_to:
                old_name = ticket.assignee.display_name if ticket.assignee else None
                ticket.assigned_to = new_assignee
                _u = org_get(User, new_assignee, allow_none=True) if new_assignee else None
                new_name = _u.display_name if _u else None
                _log_history(ticket.id, user["id"], "assigned", "assigned_to", old_name, new_name)
        if "resolution" in data:
            ticket.resolution = data["resolution"]
        if "internal_note" in data:
            ticket.internal_note = data["internal_note"]

    # Submitter can update subject/description if still open
    if ticket.submitted_by == user["id"] and ticket.status == "open":
        if "subject" in data:
            ticket.subject = data["subject"]
        if "description" in data:
            ticket.description = data["description"]

    db.session.commit()

    # Notify the submitter when an analyst changes the status
    if "status" in data and ticket.submitted_by != user["id"]:
        try:
            from app.routes.notifications import notify
            notify(
                ticket.submitted_by,
                f"WFM Ticket Updated: {ticket.subject}",
                f"Your WFM ticket status changed to '{ticket.status}'.",
                category="success" if ticket.status in ("resolved", "closed") else "info",
                link="/wfm-tickets/",
            )
        except Exception:
            log.warning("Failed to notify submitter of WFM ticket status change", exc_info=True)

    return jsonify(success=True, ticket=ticket.to_dict(strip_internal=not _is_wfm_analyst(user)))


# ── API: quick assign ────────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/quick-assign", methods=["POST"])
@login_required
def quick_assign():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if not _is_wfm_analyst(user):
        return jsonify(success=False, error="Analyst only"), 403

    data = request.get_json(silent=True) or {}
    ticket_id = data.get("ticket_id")
    assignee_id = data.get("assigned_to") or None

    if not ticket_id:
        return jsonify(success=False, error="Missing ticket_id"), 400

    ticket = org_get(WfmTicket, ticket_id)
    old_name = ticket.assignee.display_name if ticket.assignee else None
    ticket.assigned_to = assignee_id
    _u = org_get(User, assignee_id, allow_none=True) if assignee_id else None
    new_name = _u.display_name if _u else None
    _log_history(ticket.id, user["id"], "assigned", "assigned_to", old_name, new_name)
    db.session.commit()

    return jsonify(success=True)


# ── API: archive ticket ──────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/archive", methods=["POST"])
@login_required
def archive_ticket():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if not _is_wfm_analyst(user):
        return jsonify(success=False, error="Analyst only"), 403

    data = request.get_json(silent=True) or {}
    ticket_id = data.get("ticket_id")
    ticket = org_get(WfmTicket, ticket_id)
    ticket.is_archived = True
    _log_history(ticket.id, user["id"], "archived")
    db.session.commit()
    return jsonify(success=True)


# ── API: restore from archive ────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/restore", methods=["POST"])
@login_required
def restore_ticket():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if not _is_wfm_analyst(user):
        return jsonify(success=False, error="Analyst only"), 403

    data = request.get_json(silent=True) or {}
    ticket_id = data.get("ticket_id")
    ticket = org_get(WfmTicket, ticket_id)
    ticket.is_archived = False
    ticket.is_deleted = False
    _log_history(ticket.id, user["id"], "restored")
    db.session.commit()
    return jsonify(success=True)


# ── API: soft-delete ticket ──────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/delete", methods=["POST"])
@login_required
def delete_ticket():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if not _is_wfm_analyst(user):
        return jsonify(success=False, error="Analyst only"), 403

    data = request.get_json(silent=True) or {}
    ticket_id = data.get("ticket_id")
    ticket = org_get(WfmTicket, ticket_id)
    ticket.is_deleted = True
    _log_history(ticket.id, user["id"], "deleted")
    db.session.commit()
    return jsonify(success=True)


# ── API: permanently delete ticket ───────────────────────────

@wfm_tickets_bp.route("/api/tickets/permanent-delete", methods=["POST"])
@login_required
def permanent_delete_ticket():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if user.get("role") != "admin":
        return jsonify(success=False, error="Admin only"), 403

    data = request.get_json(silent=True) or {}
    ticket_id = data.get("ticket_id")
    ticket = org_get(WfmTicket, ticket_id)
    # Delete related records first to avoid FK constraint issues
    from app.models import WfmTicketComment, WfmTicketHistory
    WfmTicketHistory.query.filter_by(ticket_id=ticket.id).delete()
    WfmTicketComment.query.filter_by(ticket_id=ticket.id).delete()
    db.session.delete(ticket)
    db.session.commit()
    return jsonify(success=True)


# ── API: ticket history ──────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/history", methods=["POST"])
@login_required
def ticket_history():
    user = get_current_user()
    if not _is_wfm_analyst(user):
        return jsonify(success=False, error="Analyst only"), 403

    if user and user.get("is_demo"):
        return jsonify(success=True, history=[])

    data = request.get_json(silent=True) or {}
    ticket_filter = data.get("ticket_id")
    limit = min(int(data.get("limit", 200)), 1000)

    query = WfmTicketHistory.query.order_by(WfmTicketHistory.created_at.desc())
    if ticket_filter:
        query = query.filter_by(ticket_id=ticket_filter)

    entries = query.limit(limit).all()
    return jsonify(success=True, history=[e.to_dict() for e in entries])


# ── API: analytics ───────────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/analytics", methods=["POST"])
@login_required
def ticket_analytics():
    user = get_current_user()
    if not _is_wfm_analyst(user):
        return jsonify(success=False, error="Analyst only"), 403

    if user.get("is_demo"):
        return _demo_analytics()

    data = request.get_json(silent=True) or {}
    date_from = data.get("from")
    date_to = data.get("to")

    query = org_scope(WfmTicket.query, WfmTicket).filter_by(is_deleted=False)
    if date_from:
        try:
            query = query.filter(WfmTicket.created_at >= datetime.fromisoformat(date_from))
        except ValueError:
            pass
    if date_to:
        try:
            dt = datetime.fromisoformat(date_to)
            query = query.filter(WfmTicket.created_at < dt + timedelta(days=1))
        except ValueError:
            pass

    tickets = query.all()

    # Status breakdown
    status_counts = {"open": 0, "in_progress": 0, "resolved": 0, "closed": 0}
    # Category breakdown
    category_counts = {}
    # Volume by day
    volume_by_day = {}
    # Workload by assignee
    workload = {}
    # Resolution time tracking
    resolution_hours = []

    # LOB breakdown, priority breakdown, per-member stats, daily completion
    lob_counts = {}
    priority_counts = {}
    # Per-member performance: {name: {assigned, completed, in_progress, not_started, same_day}}
    member_perf = {}
    # Daily completion: {date: {created, same_day, in_progress, pending}}
    daily_completion = {}
    # Same-day resolution tracking
    same_day_count = 0
    late_count = 0  # tickets open > 24h

    now = datetime.utcnow()

    for t in tickets:
        status_counts[t.status] = status_counts.get(t.status, 0) + 1

        cat = t.category or "general"
        if cat not in category_counts:
            category_counts[cat] = {"open": 0, "closed": 0, "total": 0}
        category_counts[cat]["total"] += 1
        if t.status in ("closed", "resolved"):
            category_counts[cat]["closed"] += 1
        else:
            category_counts[cat]["open"] += 1

        # LOB breakdown
        lob = t.lob or "Unspecified"
        lob_counts[lob] = lob_counts.get(lob, 0) + 1

        # Priority breakdown
        pri = t.priority or "medium"
        priority_counts[pri] = priority_counts.get(pri, 0) + 1

        if t.created_at:
            day = t.created_at.strftime("%Y-%m-%d")
            volume_by_day[day] = volume_by_day.get(day, 0) + 1
            # Daily completion tracking
            if day not in daily_completion:
                daily_completion[day] = {"created": 0, "same_day": 0, "in_progress": 0, "pending": 0}
            daily_completion[day]["created"] += 1

        # Assignee / member performance
        if t.assigned_to and t.assignee:
            name = t.assignee.display_name
            if name not in workload:
                workload[name] = {"open": 0, "in_progress": 0, "resolved": 0, "closed": 0}
            workload[name][t.status] = workload[name].get(t.status, 0) + 1

            if name not in member_perf:
                member_perf[name] = {"assigned": 0, "completed": 0, "in_progress": 0, "not_started": 0, "same_day": 0}
            member_perf[name]["assigned"] += 1
            if t.status in ("closed", "resolved"):
                member_perf[name]["completed"] += 1
            elif t.status == "in_progress":
                member_perf[name]["in_progress"] += 1
            else:
                member_perf[name]["not_started"] += 1

        # Resolution time + same-day tracking
        if t.closed_at and t.created_at:
            delta = (t.closed_at - t.created_at).total_seconds() / 3600
            resolution_hours.append(delta)
            if t.closed_at.date() == t.created_at.date():
                same_day_count += 1
                day_key = t.created_at.strftime("%Y-%m-%d")
                if day_key in daily_completion:
                    daily_completion[day_key]["same_day"] += 1
                # Member same-day
                if t.assigned_to and t.assignee:
                    mname = t.assignee.display_name
                    if mname in member_perf:
                        member_perf[mname]["same_day"] += 1
        elif t.status in ("open", "in_progress") and t.created_at:
            # Track in-progress and pending in daily completion
            day_key = t.created_at.strftime("%Y-%m-%d")
            if day_key in daily_completion:
                if t.status == "in_progress":
                    daily_completion[day_key]["in_progress"] += 1
                else:
                    daily_completion[day_key]["pending"] += 1

        # Late: open/in_progress for over 24 hours
        if t.status in ("open", "in_progress") and t.created_at:
            age_hours = (now - t.created_at).total_seconds() / 3600
            if age_hours > 24:
                late_count += 1

    total = len(tickets)
    closed_total = status_counts.get("closed", 0) + status_counts.get("resolved", 0)
    closure_rate = round(closed_total / total * 100, 1) if total > 0 else 0
    same_day_rate = round(same_day_count / closed_total * 100, 1) if closed_total > 0 else 0
    avg_resolution = round(sum(resolution_hours) / len(resolution_hours), 1) if resolution_hours else None
    avg_resolution_days = round(avg_resolution / 24, 1) if avg_resolution is not None else 0

    # Compute same-day % for each member
    for name in member_perf:
        m = member_perf[name]
        m["same_day_pct"] = round(m["same_day"] / m["completed"] * 100, 1) if m["completed"] > 0 else 0

    # Top request type
    top_type = None
    if category_counts:
        top_cat = max(category_counts, key=lambda c: category_counts[c]["total"])
        top_type = top_cat

    return jsonify(success=True, analytics={
        "total": total,
        "status": status_counts,
        "closure_rate": closure_rate,
        "same_day_rate": same_day_rate,
        "same_day_count": same_day_count,
        "avg_resolution_hours": avg_resolution,
        "avg_resolution_days": avg_resolution_days,
        "late_count": late_count,
        "top_request_type": top_type,
        "volume_by_day": dict(sorted(volume_by_day.items())),
        "category_breakdown": category_counts,
        "lob_breakdown": lob_counts,
        "priority_breakdown": priority_counts,
        "workload": workload,
        "member_performance": member_perf,
        "daily_completion": dict(sorted(daily_completion.items(), reverse=True)),
    })


def _demo_analytics():
    """Return plausible analytics for demo mode."""
    import random
    today = date.today()
    volume = {}
    for i in range(30):
        d = (today - timedelta(days=29 - i)).isoformat()
        volume[d] = random.randint(3, 18)
    cats = {
        "accommodation": {"open": 2, "closed": 14, "total": 16},
        "add_hours": {"open": 5, "closed": 39, "total": 44},
        "team_meeting": {"open": 0, "closed": 5, "total": 5},
        "training": {"open": 1, "closed": 20, "total": 21},
        "offline_segment": {"open": 3, "closed": 46, "total": 49},
        "late_remove_absence": {"open": 0, "closed": 3, "total": 3},
        "skill_update": {"open": 1, "closed": 11, "total": 12},
        "employee_status": {"open": 0, "closed": 3, "total": 3},
        "ot_inquiry": {"open": 2, "closed": 6, "total": 8},
        "move_break": {"open": 0, "closed": 1, "total": 1},
        "schedule_update": {"open": 1, "closed": 7, "total": 8},
        "shift_swap": {"open": 1, "closed": 3, "total": 4},
        "timeoff": {"open": 2, "closed": 15, "total": 17},
        "wfm_department": {"open": 1, "closed": 10, "total": 11},
    }
    lobs = {
        "SS Sales": 68, "SS CCA": 52, "WL SS": 35, "Admin": 18,
        "PS CC": 12, "PS Sales": 8, "Team Lead": 5, "WL PS": 4,
    }
    priorities = {"low": 12, "medium": 168, "high": 18, "urgent": 4}
    # Daily completion — last 14 days
    daily = {}
    for i in range(14):
        d = (today - timedelta(days=i)).isoformat()
        created = random.randint(5, 26)
        same_day = int(created * random.uniform(0.7, 1.0))
        daily[d] = {"created": created, "same_day": same_day,
                     "in_progress": random.randint(0, 1), "pending": random.randint(0, 2)}
    members = {
        "Lisa Tran": {"assigned": 97, "completed": 96, "in_progress": 0, "not_started": 1, "same_day": 96, "same_day_pct": 100.0},
        "Marco Ruiz": {"assigned": 78, "completed": 77, "in_progress": 0, "not_started": 1, "same_day": 72, "same_day_pct": 93.5},
        "Jordan Rivera": {"assigned": 64, "completed": 64, "in_progress": 0, "not_started": 0, "same_day": 64, "same_day_pct": 100.0},
        "Taylor Brooks": {"assigned": 60, "completed": 58, "in_progress": 1, "not_started": 1, "same_day": 52, "same_day_pct": 89.7},
        "Admin User": {"assigned": 3, "completed": 1, "in_progress": 1, "not_started": 1, "same_day": 0, "same_day_pct": 0.0},
    }
    return jsonify(success=True, analytics={
        "total": 202,
        "status": {"open": 19, "in_progress": 2, "resolved": 8, "closed": 173},
        "closure_rate": 89.6,
        "same_day_rate": 93.4,
        "same_day_count": 169,
        "avg_resolution_hours": 4.2,
        "avg_resolution_days": 0.2,
        "late_count": 3,
        "top_request_type": "offline_segment",
        "volume_by_day": volume,
        "category_breakdown": cats,
        "lob_breakdown": lobs,
        "priority_breakdown": priorities,
        "workload": {
            "Lisa Tran": {"open": 1, "in_progress": 0, "resolved": 3, "closed": 93},
            "Marco Ruiz": {"open": 1, "in_progress": 0, "resolved": 2, "closed": 75},
            "Jordan Rivera": {"open": 0, "in_progress": 0, "resolved": 2, "closed": 62},
            "Taylor Brooks": {"open": 1, "in_progress": 1, "resolved": 1, "closed": 57},
            "Admin User": {"open": 1, "in_progress": 1, "resolved": 0, "closed": 1},
        },
        "member_performance": members,
        "daily_completion": dict(sorted(daily.items(), reverse=True)),
    })


# ── API: CSV download ────────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/download-csv", methods=["GET"])
@login_required
def download_csv():
    user = get_current_user()
    if not _is_wfm_analyst(user):
        return jsonify(success=False, error="Analyst only"), 403

    tickets = org_scope(WfmTicket.query, WfmTicket).filter_by(is_deleted=False).order_by(WfmTicket.created_at.desc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Ticket ID", "Subject", "Category", "Priority", "Status",
        "Submitted By", "Assigned To", "Affected Agents", "Affected Date",
        "End Date", "LOB", "Shift/Time", "OT Hours", "Swap With",
        "Action Type", "Accommodation Type", "Documentation", "Day Times",
        "Contracted Hours", "Current Start", "Current End", "New Start", "New End",
        "Activity Name", "Skill Name", "Status Change", "Date Mode",
        "Created At", "Closed At", "Closed By", "Duration (hrs)", "Archived"
    ])

    for t in tickets:
        duration = None
        if t.closed_at and t.created_at:
            duration = round((t.closed_at - t.created_at).total_seconds() / 3600, 1)
        writer.writerow([
            t.id, t.subject, t.category, t.priority, t.status,
            t.submitter.display_name if t.submitter else "",
            t.assignee.display_name if t.assignee else "",
            t.affected_agents or "",
            t.affected_date.isoformat() if t.affected_date else "",
            t.affected_date_end.isoformat() if t.affected_date_end else "",
            t.lob or "",
            t.shift_time or "",
            t.overtime_hours or "",
            t.swap_with or "",
            t.action_type or "",
            t.accommodation_type or "",
            "Yes" if t.has_documentation else ("No" if t.has_documentation is False else ""),
            t.day_times or "",
            t.contracted_hours or "",
            t.current_start or "",
            t.current_end or "",
            t.new_start or "",
            t.new_end or "",
            t.activity_name or "",
            t.skill_name or "",
            t.status_change or "",
            t.date_mode or "",
            t.created_at.isoformat() if t.created_at else "",
            t.closed_at.isoformat() if t.closed_at else "",
            t.closer.display_name if t.closer else "",
            duration or "",
            "Yes" if t.is_archived else "No",
        ])

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=wfm_tickets_{date.today().isoformat()}.csv"},
    )


# ── API: add comment ─────────────────────────────────────────

@wfm_tickets_bp.route("/api/tickets/comment", methods=["POST"])
@login_required
def add_comment():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if not _has_wfm_access(user):
        return jsonify(success=False, error="No WFM access"), 403

    data = request.get_json(silent=True) or {}
    ticket_id = data.get("ticket_id")
    body = (data.get("body") or "").strip()

    if not ticket_id or not body:
        return jsonify(success=False, error="Ticket ID and comment body required"), 400

    ticket = org_get(WfmTicket, ticket_id)

    # Non-analysts can only comment on their own tickets
    if not _is_wfm_analyst(user) and ticket.submitted_by != user["id"]:
        return jsonify(success=False, error="Forbidden"), 403

    # Only analysts can post internal comments
    is_internal = bool(data.get("is_internal")) and _is_wfm_analyst(user)

    comment = WfmTicketComment(
        ticket_id=ticket_id,
        user_id=user["id"],
        body=body,
        is_internal=is_internal,
    )
    db.session.add(comment)
    _log_history(ticket_id, user["id"], "commented")
    db.session.commit()

    return jsonify(success=True, comment=comment.to_dict())


# ── API: toggle WFM access for a user (admin only) ──────────

@wfm_tickets_bp.route("/api/users/wfm-access", methods=["POST"])
@login_required
def toggle_wfm_access():
    dg = _demo_guard()
    if dg:
        return dg
    user = get_current_user()
    if user.get("role") != "admin":
        return jsonify(success=False, error="Admin only"), 403

    data = request.get_json(silent=True) or {}
    target_user_id = data.get("user_id")
    grant = data.get("grant", True)

    if not target_user_id:
        return jsonify(success=False, error="Missing user_id"), 400

    target = org_get(User, target_user_id)
    target.wfm_access = bool(grant)
    db.session.commit()

    log.info(f"WFM access {'granted to' if grant else 'revoked from'} user {target.email} by {user.get('email')}")
    return jsonify(success=True, user_id=target.id, wfm_access=target.wfm_access)


# ── API: dropdown data for new ticket form ──────────────────

@wfm_tickets_bp.route("/api/dropdown-data", methods=["GET"])
@login_required
def dropdown_data():
    """Return employees, LOBs, and shift templates for the new-ticket form dropdowns."""
    user = get_current_user()
    if not _has_wfm_access(user):
        return jsonify(success=False, error="No WFM access"), 403

    if user.get("is_demo"):
        demo_lobs = [
            {"id": "Sales Support", "name": "Sales Support"},
            {"id": "Customer Service", "name": "Customer Service"},
            {"id": "PS Sales", "name": "PS Sales"},
            {"id": "PS Service", "name": "PS Service"},
            {"id": "Case Management", "name": "Case Management"},
            {"id": "Collections", "name": "Collections"},
        ]
        return jsonify(success=True,
                       employees=[],
                       lobs=demo_lobs,
                       shift_templates=["6:00 AM - 2:00 PM", "7:00 AM - 3:00 PM",
                                        "8:00 AM - 4:00 PM", "9:00 AM - 5:00 PM",
                                        "10:00 AM - 6:00 PM", "12:00 PM - 8:00 PM",
                                        "1:00 PM - 9:00 PM", "2:00 PM - 10:00 PM"])

    from app.models import Employee, PlanningUnit, ShiftTemplate

    # ── LOBs / Planning Units (with id so we can filter agents) ──
    try:
        lobs = PlanningUnit.get_all_active()
        lob_list = [{"id": u.id, "name": u.name} for u in lobs]
    except Exception:
        lob_list = []

    if not lob_list:
        lob_list = [{"id": n, "name": n} for n in
                    ["Sales", "Service", "Collections", "Case Management",
                     "Back Office", "Chat", "Email", "Social Media"]]

    # ── Shift templates ──
    try:
        templates = ShiftTemplate.query.filter_by(is_active=True).order_by(ShiftTemplate.start_time).all()
        shift_list = list(dict.fromkeys(
            f"{t.start_time.strftime('%-I:%M %p')} - {t.end_time.strftime('%-I:%M %p')}"
            for t in templates if t.start_time and t.end_time
        ))
    except Exception:
        shift_list = []

    if not shift_list:
        shift_list = ["6:00 AM - 2:00 PM", "7:00 AM - 3:00 PM", "8:00 AM - 4:00 PM",
                      "9:00 AM - 5:00 PM", "10:00 AM - 6:00 PM", "12:00 PM - 8:00 PM",
                      "1:00 PM - 9:00 PM", "2:00 PM - 10:00 PM"]

    return jsonify(success=True, employees=[], lobs=lob_list, shift_templates=shift_list)


# ── API: agents by LOB (for ticket form) ─────────────────────

@wfm_tickets_bp.route("/api/agents-by-lob", methods=["GET"])
@login_required
def agents_by_lob():
    """Return employees rostered under a given LOB / planning unit."""
    user = get_current_user()
    if not _has_wfm_access(user):
        return jsonify(success=False, error="No WFM access"), 403

    lob_id = request.args.get("lob_id", "").strip()
    lob_name = request.args.get("lob_name", "").strip()

    if user.get("is_demo"):
        # Return demo agents for the selected LOB
        demo_agents = {
            "Sales Support": ["Alex Morgan", "Jordan Rivera", "Casey Chen"],
            "Customer Service": ["Sam Patel", "Taylor Kim"],
            "PS Sales": ["Drew Nguyen", "Riley Brooks"],
            "PS Service": ["Priya Sharma", "Alex Morgan"],
            "Case Management": ["Jordan Rivera", "Casey Chen", "Sam Patel"],
            "Collections": ["Taylor Kim", "Drew Nguyen", "Riley Brooks"],
        }
        agents = demo_agents.get(lob_name, list(demo_agents.values())[0] if demo_agents else [])
        return jsonify(success=True, employees=[
            {"id": i, "name": n, "ext_id": ""} for i, n in enumerate(agents, 1)
        ])

    from app.models import Employee, RosterGroup, RosterMember, org_scope_emp

    emp_list = []
    pu_id = int(lob_id) if lob_id and str(lob_id).isdigit() else None

    # 1) Direct: employees assigned to this planning unit
    if pu_id:
        try:
            employees = org_scope_emp().filter_by(
                planning_unit_id=pu_id, status="Active"
            ).order_by(Employee.last_name, Employee.first_name).all()
            emp_list = [{"id": e.id, "name": e.full_name, "ext_id": e.employee_id or ""} for e in employees]
        except Exception:
            pass

    # 2) If no direct matches, try roster groups for this planning unit
    if not emp_list and pu_id:
        try:
            groups = RosterGroup.query.filter_by(planning_unit_id=pu_id, active=True).all()
            seen = set()
            for g in groups:
                for m in g.members:
                    if m.active and m.employee and m.employee.status == "Active" and m.employee_id not in seen:
                        seen.add(m.employee_id)
                        e = m.employee
                        emp_list.append({"id": e.id, "name": e.full_name, "ext_id": e.employee_id or ""})
            emp_list.sort(key=lambda x: x["name"])
        except Exception:
            pass

    # 3) Fallback: all active employees
    if not emp_list:
        try:
            employees = org_scope_emp().filter_by(status="Active").order_by(Employee.last_name, Employee.first_name).all()
            emp_list = [{"id": e.id, "name": e.full_name, "ext_id": e.employee_id or ""} for e in employees]
        except Exception:
            pass

    # 4) Last resort: user accounts
    if not emp_list:
        try:
            users = org_scope(User.query, User).filter_by(is_active=True).order_by(User.display_name).all()
            emp_list = [{"id": u.id, "name": u.display_name, "ext_id": u.email} for u in users]
        except Exception:
            pass

    return jsonify(success=True, employees=emp_list)


# ── API: list users with WFM access info (admin only) ────────

@wfm_tickets_bp.route("/api/users/wfm-list", methods=["POST"])
@login_required
def list_wfm_users():
    user = get_current_user()
    if user.get("role") != "admin":
        return jsonify(success=False, error="Admin only"), 403

    if user.get("is_demo"):
        demo_users = [
            {"id": i + 1, "email": f"user{i+1}@demo.serevo.app", "display_name": n,
             "role": "agent", "wfm_access": i < 5}
            for i, n in enumerate(["Alex Morgan", "Jordan Rivera", "Casey Chen",
                                   "Sam Patel", "Taylor Kim", "Drew Nguyen",
                                   "Riley Brooks", "Priya Sharma"])
        ]
        return jsonify(success=True, users=demo_users)

    users = org_scope(User.query, User).filter_by(is_active=True).order_by(User.display_name).all()
    return jsonify(success=True, users=[{
        "id": u.id,
        "email": u.email,
        "display_name": u.display_name,
        "role": u.role,
        "wfm_access": getattr(u, "wfm_access", False) or False,
    } for u in users])
