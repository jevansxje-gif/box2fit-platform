"""Ops depth (Pass 4): schedule builder + instance overrides, trainer
management with conflicts & substitutions, member directory + notes + flags,
reporting + CSV exports, announcements, review CRUD.

Mounted at /ops alongside the Today view. Dense and fast over decorative,
per the design brief.
"""
import csv
import io
import logging
from collections import defaultdict
from datetime import date, time, timedelta
from functools import wraps

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

from ..extensions import db
from ..models import (
    Announcement,
    AttendeeProfile,
    Booking,
    BookingStatus,
    Call,
    ClassInstance,
    ClassType,
    ClosureDate,
    InstanceStatus,
    Lead,
    MemberNote,
    Payment,
    Review,
    Role,
    ScheduleTemplate,
    SiteSetting,
    Subscription,
    SubscriptionStatus,
    Trainer,
    User,
    WaitlistEntry,
    utcnow,
)
from ..services.class_admin import (
    cancel_class as _cancel_class,
    prune_inactive_template_instances,
    remove_future_instances as _remove_future_instances,
)
from ..services.messaging import send_email, send_sms
from ..services.scheduling import booked_counts, generate_instances
from ..services.tzutil import fmt_local, now_utc, today_local
from .ops import STAFF_ROLES, desk_required as staff_required

bp = Blueprint("ops_admin", __name__)
log = logging.getLogger(__name__)

ADMIN_ROLES = {Role.gym_admin.value, Role.agency_admin.value}


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if current_user.role not in ADMIN_ROLES:
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


def _cid() -> int:
    return current_user.client_account_id


# ----------------------------------------------------------- live schedule ---
@bp.get("/schedule")
@staff_required
def live_schedule():
    """The ACTUAL schedule: active classes only (active class types, active
    templates, scheduled status), active coaches only. Building/editing lives
    in the separate Builder tab."""
    from ..services.scheduling import upcoming_instances

    occurrences = upcoming_instances(_cid(), days=14)
    by_day: dict = {}
    for o in occurrences:
        by_day.setdefault(o["instance"].local_date, []).append(o)
    trainers = (
        db.session.query(Trainer)
        .filter_by(client_account_id=_cid(), active=True)
        .all()
    )
    return render_template(
        "ops/live_schedule.html", by_day=by_day, trainers=trainers
    )


# ------------------------------------------------------- schedule builder ---
@bp.route("/schedule-builder", methods=["GET", "POST"])
@staff_required
def schedule_builder():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add_template":
            trainer_id = request.form.get("trainer_id", type=int) or None
            # Multi-day add: checkboxes send weekdays[]; single "weekday"
            # kept as a fallback.
            weekdays = request.form.getlist("weekdays", type=int)
            if not weekdays:
                single = request.form.get("weekday", type=int)
                weekdays = [single] if single is not None else []
            start = time.fromisoformat(request.form.get("start_time"))
            day_names = [
                "Monday", "Tuesday", "Wednesday", "Thursday",
                "Friday", "Saturday", "Sunday",
            ]
            if not weekdays:
                flash("Pick at least one day of the week.", "error")
                return redirect(url_for("ops_admin.schedule_builder"))

            new_ids, skipped = [], []
            for wd in sorted(set(weekdays)):
                conflict = _trainer_conflict(trainer_id, wd, start)
                if conflict:
                    skipped.append(f"{day_names[wd]} (coach already leads {conflict})")
                    continue
                tpl = ScheduleTemplate(
                    client_account_id=_cid(),
                    class_type_id=request.form.get("class_type_id", type=int),
                    cohort_label=(request.form.get("cohort") or "").strip() or None,
                    weekday=wd,
                    start_time_local=start,
                    capacity=request.form.get("capacity", type=int) or None,
                    trainer_id=trainer_id,
                    active=True,
                )
                db.session.add(tpl)
                db.session.flush()
                new_ids.append(tpl.id)
            db.session.commit()
            if new_ids:
                generate_instances(_cid())
                db.session.commit()
                placed = (
                    db.session.query(ClassInstance)
                    .filter(ClassInstance.template_id.in_(new_ids))
                    .order_by(ClassInstance.local_date)
                    .all()
                )
                first = db.session.get(ScheduleTemplate, new_ids[0])
                if trainer_id:
                    _notify_coach_assignment(
                        trainer_id,
                        [
                            f"{first.class_type.name}: every "
                            f"{day_names[db.session.get(ScheduleTemplate, i).weekday]}"
                            f" at {start.strftime('%I:%M %p').lstrip('0')}"
                            for i in new_ids
                        ],
                    )
                    db.session.commit()
                added_days = ", ".join(
                    day_names[db.session.get(ScheduleTemplate, i).weekday]
                    for i in new_ids
                )
                msg = (
                    f"{first.class_type.name} now repeats every {added_days} at "
                    f"{start.strftime('%I:%M %p').lstrip('0')} — {len(placed)} "
                    "classes placed on the calendar, and future weeks keep "
                    "generating automatically."
                )
                if skipped:
                    msg += " Skipped: " + "; ".join(skipped) + "."
                flash(msg, "success")
            elif skipped:
                flash("Nothing added — " + "; ".join(skipped) + ".", "error")
        elif action == "bulk_assign":
            _bulk_assign_coach()
        elif action == "save_type":
            _save_class_type()
        elif action == "save_template":
            _save_template()
        elif action == "toggle_template":
            tpl = db.session.get(
                ScheduleTemplate, request.form.get("template_id", type=int)
            )
            if tpl and tpl.client_account_id == _cid():
                tpl.active = not tpl.active
                if tpl.active:
                    db.session.commit()
                    generate_instances(_cid())
                    db.session.commit()
                    flash("Template reactivated — classes are back on the schedule.", "success")
                else:
                    removed, cancelled = _remove_future_instances(tpl.id)
                    db.session.commit()
                    msg = f"Template deactivated — {removed} upcoming classes removed from the schedule."
                    if cancelled:
                        msg += f" {cancelled} had bookings: members were notified and offered the nearest class."
                    flash(msg, "success")
        elif action == "add_closure":
            db.session.add(
                ClosureDate(
                    client_account_id=_cid(),
                    closed_on=date.fromisoformat(request.form.get("closed_on")),
                    reason=(request.form.get("reason") or "").strip() or None,
                )
            )
            # remove already-generated instances on that day (no bookings assumed
            # for future closures; booked ones must be cancelled explicitly)
            db.session.commit()
            flash("Closure added — future generation skips this date.", "success")
        elif action == "generate":
            created = generate_instances(_cid())
            pruned = prune_inactive_template_instances(_cid())
            db.session.commit()
            msg = f"{created} instances generated."
            if pruned:
                msg += f" {pruned} stale classes of deactivated templates removed."
            flash(msg, "success")
        return redirect(url_for("ops_admin.schedule_builder"))

    templates = (
        db.session.query(ScheduleTemplate)
        .filter_by(client_account_id=_cid())
        .order_by(ScheduleTemplate.weekday, ScheduleTemplate.start_time_local)
        .all()
    )
    class_types = (
        db.session.query(ClassType).filter_by(client_account_id=_cid(), active=True).all()
    )
    all_class_types = (
        db.session.query(ClassType)
        .filter_by(client_account_id=_cid())
        .order_by(ClassType.name)
        .all()
    )
    trainers = (
        db.session.query(Trainer).filter_by(client_account_id=_cid(), active=True).all()
    )
    closures = (
        db.session.query(ClosureDate)
        .filter(ClosureDate.client_account_id == _cid(), ClosureDate.closed_on >= today_local())
        .order_by(ClosureDate.closed_on)
        .all()
    )
    from sqlalchemy import or_

    instances = (
        db.session.query(ClassInstance)
        .outerjoin(ScheduleTemplate, ClassInstance.template_id == ScheduleTemplate.id)
        .filter(
            ClassInstance.client_account_id == _cid(),
            ClassInstance.local_date >= today_local(),
            ClassInstance.local_date <= today_local() + timedelta(days=14),
            ClassInstance.status == InstanceStatus.scheduled.value,
            or_(
                ClassInstance.template_id.is_(None),
                ScheduleTemplate.active.is_(True),
            ),
        )
        .order_by(ClassInstance.local_date, ClassInstance.local_time)
        .all()
    )
    counts = booked_counts([i.id for i in instances])
    return render_template(
        "ops/schedule_builder.html",
        templates=templates,
        class_types=class_types,
        all_class_types=all_class_types,
        trainers=trainers,
        closures=closures,
        instances=instances,
        counts=counts,
        weekdays=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        segment_choices=[
            ("", "None (portal/schedule only)"),
            ("kids", "Kids 6-10 (/kids)"),
            ("youth", "Youth 11-18 (/youth)"),
            ("guided", "Guided Boxing 5 PM / 6 PM (/guided-boxing)"),
            ("shehits", "She Hits (/shehits)"),
            ("beast", "Guided Boxing 6 AM (/challenge)"),
        ],
    )


def _notify_coach_assignment(trainer_id: int | None, lines: list[str]) -> None:
    """Email a coach their new assignment(s). Silently skips coaches without
    an email on file."""
    trainer = db.session.get(Trainer, trainer_id) if trainer_id else None
    if trainer is None or not trainer.email or not lines:
        return
    html = render_template(
        "emails/coach_assignment.html", trainer=trainer, lines=lines
    )
    send_email(
        None, trainer.email,
        f"You're on the schedule — {len(lines)} assignment"
        + ("s" if len(lines) != 1 else ""),
        html, "coach_assignment", _cid(),
    )


def _bulk_assign_coach() -> None:
    """Assign one coach across many weekly classes at once. Scope: every
    class, only unassigned classes, or all rows of one class type. Overlap
    conflicts are skipped and reported. Future occurrences follow; booked
    members are notified when their day's coach actually changes."""
    trainer_id = request.form.get("bulk_trainer_id", type=int)
    scope = request.form.get("scope", "unassigned")
    trainer = db.session.get(Trainer, trainer_id) if trainer_id else None
    if trainer is None or trainer.client_account_id != _cid() or not trainer.active:
        flash("Pick an active coach to assign.", "error")
        return

    q = db.session.query(ScheduleTemplate).filter_by(
        client_account_id=_cid(), active=True
    )
    if scope == "unassigned":
        q = q.filter(ScheduleTemplate.trainer_id.is_(None))
    elif scope.startswith("type:"):
        q = q.filter(ScheduleTemplate.class_type_id == int(scope.split(":")[1]))
    # scope == "all": no extra filter

    assigned, skipped, _bulk_lines = 0, [], []
    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for tpl in q.all():
        if tpl.trainer_id == trainer.id:
            continue
        conflict = _trainer_conflict(
            trainer.id, tpl.weekday, tpl.start_time_local, exclude_template_id=tpl.id
        )
        if conflict:
            skipped.append(
                f"{tpl.class_type.name} {day_names[tpl.weekday]} "
                f"{tpl.start_time_local.strftime('%I:%M %p').lstrip('0')} "
                f"(overlaps {conflict})"
            )
            continue
        tpl.trainer_id = trainer.id
        db.session.flush()
        for inst in db.session.query(ClassInstance).filter(
            ClassInstance.template_id == tpl.id,
            ClassInstance.local_date >= today_local(),
            ClassInstance.status == InstanceStatus.scheduled.value,
        ):
            old_id = inst.trainer_id
            inst.trainer_id = trainer.id
            if old_id not in (None, trainer.id) and any(
                b.status == BookingStatus.booked.value for b in inst.bookings
            ):
                _log_substitution(inst, old_id, trainer.id)
                _notify_substitution(inst)
        assigned += 1
        _bulk_lines.append(
            f"{tpl.class_type.name}: every "
            f"{['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'][tpl.weekday]}"
            f" at {tpl.start_time_local.strftime('%I:%M %p').lstrip('0')}"
        )
    _notify_coach_assignment(trainer.id, _bulk_lines)
    db.session.commit()
    msg = f"{trainer.name} assigned to {assigned} weekly classes."
    if skipped:
        msg += " Skipped (time overlaps): " + "; ".join(skipped) + "."
    flash(msg, "success" if assigned else "error")


def _save_class_type() -> None:
    """Create or edit a class in the catalog. Deactivating a class also
    deactivates its weekly slots and clears its future occurrences."""
    import re as _re

    tid = request.form.get("type_id", type=int)
    ct = db.session.get(ClassType, tid) if tid else None
    if ct is not None and ct.client_account_id != _cid():
        abort(404)
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("The class needs a name.", "error")
        return
    if ct is None:
        base = _re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "class"
        key, n = base, 2
        while (
            db.session.query(ClassType)
            .filter_by(client_account_id=_cid(), key=key)
            .first()
        ):
            key, n = f"{base}_{n}", n + 1
        ct = ClassType(client_account_id=_cid(), key=key)
        db.session.add(ct)
    ct.name = name
    ct.age_min = request.form.get("age_min", type=int)
    ct.age_max = request.form.get("age_max", type=int)
    ct.duration_min = request.form.get("duration_min", type=int) or 45
    ct.default_capacity = request.form.get("default_capacity", type=int) or 12
    ct.segment_tag = (request.form.get("segment_tag") or "").strip() or None
    ct.accepts_trials = request.form.get("accepts_trials") == "on"
    was_active = ct.active if tid else True
    ct.active = request.form.get("active") == "on"
    db.session.flush()

    removed = 0
    if was_active and not ct.active:
        for tpl in db.session.query(ScheduleTemplate).filter_by(
            client_account_id=_cid(), class_type_id=ct.id, active=True
        ):
            tpl.active = False
            r, _c = _remove_future_instances(tpl.id)
            removed += r
    db.session.commit()
    if removed:
        flash(
            f"{ct.name} saved and deactivated — {removed} upcoming classes "
            "removed from the schedule.",
            "success",
        )
    elif tid is None:
        flash(
            f'"{ct.name}" added to the class catalog — now place it on the '
            "schedule below.",
            "success",
        )
    else:
        flash(f"{ct.name} saved.", "success")


def _save_template() -> None:
    """Edit a weekly class: day, time, group, capacity, coach. Moving day or
    time MOVES future occurrences with bookings intact and notifies booked
    members; a coach change sends the substitution notice."""
    from datetime import time as _time

    from ..services.class_admin import reschedule_template

    tpl = db.session.get(ScheduleTemplate, request.form.get("template_id", type=int))
    if tpl is None or tpl.client_account_id != _cid():
        abort(404)
    new_weekday = request.form.get("weekday", type=int)
    new_start = _time.fromisoformat(request.form.get("start_time"))
    new_trainer_id = request.form.get("trainer_id", type=int) or None
    new_cohort = (request.form.get("cohort") or "").strip() or None
    new_capacity = request.form.get("capacity", type=int) or None

    conflict = _trainer_conflict(
        new_trainer_id, new_weekday, new_start, exclude_template_id=tpl.id
    )
    if conflict:
        flash(
            f"Not saved — that coach already leads {conflict} at an "
            "overlapping time.",
            "error",
        )
        return

    moved = reschedule_template(tpl, new_weekday, new_start)

    trainer_changed = new_trainer_id != tpl.trainer_id
    if trainer_changed and new_trainer_id:
        _notify_coach_assignment(
            new_trainer_id,
            [
                f"{tpl.class_type.name}: every "
                f"{['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'][new_weekday]}"
                f" at {new_start.strftime('%I:%M %p').lstrip('0')}"
            ],
        )
    tpl.cohort_label = new_cohort
    tpl.capacity = new_capacity
    tpl.trainer_id = new_trainer_id
    future = (
        db.session.query(ClassInstance)
        .filter(
            ClassInstance.template_id == tpl.id,
            ClassInstance.local_date >= today_local(),
            ClassInstance.status == InstanceStatus.scheduled.value,
        )
        .all()
    )
    for inst in future:
        inst.cohort_label = new_cohort
        if new_capacity:
            inst.capacity = new_capacity
        if trainer_changed:
            old_id = inst.trainer_id
            inst.trainer_id = new_trainer_id
            if any(b.status == BookingStatus.booked.value for b in inst.bookings):
                _log_substitution(inst, old_id, new_trainer_id)
                _notify_substitution(inst)
    db.session.commit()
    generate_instances(_cid())
    db.session.commit()
    msg = f"{tpl.class_type.name} saved."
    if moved:
        msg += (
            f" {moved} upcoming classes moved to the new day/time — booked "
            "members were notified and their bookings moved with them."
        )
    flash(msg, "success")


def _trainer_conflict(
    trainer_id: int | None, weekday: int, start: time, exclude_template_id: int | None = None
) -> str | None:
    if trainer_id is None:
        return None
    for tpl in (
        db.session.query(ScheduleTemplate)
        .filter_by(client_account_id=_cid(), trainer_id=trainer_id, weekday=weekday, active=True)
        .all()
    ):
        if tpl.id == exclude_template_id:
            continue
        dur = tpl.duration_min or tpl.class_type.duration_min
        t0 = tpl.start_time_local
        end_min = t0.hour * 60 + t0.minute + dur
        new_min = start.hour * 60 + start.minute
        if t0.hour * 60 + t0.minute <= new_min < end_min or (
            new_min <= t0.hour * 60 + t0.minute < new_min + dur
        ):
            return tpl.class_type.name
    return None


@bp.post("/instances/<int:instance_id>/coach")
@staff_required
def instance_coach(instance_id: int):
    """Coach swap from the Schedule tab. scope=one changes THIS occurrence
    only (the weekly default stays); scope=all makes the coach the weekly
    default — this weekday from this date forward, template included, so
    newly generated weeks inherit it. Coach TBA removes with either scope.
    Booked members of every changed occurrence are notified."""
    inst = db.session.get(ClassInstance, instance_id) or abort(404)
    if inst.client_account_id != _cid():
        abort(404)
    new_id = request.form.get("trainer_id", type=int) or None
    scope_all = request.form.get("scope") == "all" and inst.template_id
    if new_id == inst.trainer_id and not scope_all:
        return redirect(url_for("ops_admin.live_schedule"))

    targets = [inst]
    if scope_all:
        tpl = db.session.get(ScheduleTemplate, inst.template_id)
        tpl.trainer_id = new_id
        targets = (
            db.session.query(ClassInstance)
            .filter(
                ClassInstance.template_id == inst.template_id,
                ClassInstance.local_date >= inst.local_date,
                ClassInstance.status == InstanceStatus.scheduled.value,
            )
            .order_by(ClassInstance.local_date)
            .all()
        ) or [inst]

    notified = 0
    for t in targets:
        if t.trainer_id == new_id:
            continue
        old_id = t.trainer_id
        t.trainer_id = new_id
        _log_substitution(t, old_id, new_id)
        if any(b.status == BookingStatus.booked.value for b in t.bookings):
            _notify_substitution(t)
            notified += 1

    day = inst.local_date.strftime("%A")
    when = (
        f"every {day} at {inst.local_time.strftime('%I:%M %p').lstrip('0')} "
        f"from {inst.local_date.strftime('%b %d')} onward"
        if scope_all
        else f"{inst.local_date.strftime('%A %b %d')} at "
        f"{inst.local_time.strftime('%I:%M %p').lstrip('0')} (this day only)"
    )
    if new_id:
        _notify_coach_assignment(new_id, [f"{inst.class_type.name} — {when}"])
    db.session.commit()
    coach = db.session.get(Trainer, new_id).name if new_id else "TBA"
    flash(
        f"{inst.class_type.name}: coach set to {coach} for {when}"
        + (f" — booked members of {notified} session(s) notified." if notified else "."),
        "success",
    )
    return redirect(url_for("ops_admin.live_schedule"))


@bp.route("/instances/<int:instance_id>", methods=["GET", "POST"])
@staff_required
def instance_edit(instance_id: int):
    inst = db.session.get(ClassInstance, instance_id) or abort(404)
    if inst.client_account_id != _cid():
        abort(404)
    trainers = (
        db.session.query(Trainer).filter_by(client_account_id=_cid(), active=True).all()
    )
    if request.method == "POST":
        action = request.form.get("action")
        if action == "override":
            old_trainer_id = inst.trainer_id
            inst.capacity = request.form.get("capacity", type=int) or inst.capacity
            inst.room = (request.form.get("room") or "").strip() or None
            new_trainer_id = request.form.get("trainer_id", type=int) or None
            if new_trainer_id != old_trainer_id:
                inst.trainer_id = new_trainer_id
                _log_substitution(inst, old_trainer_id, new_trainer_id)
                _notify_substitution(inst)
            db.session.commit()
            flash("Instance updated.", "success")
        elif action == "cancel_class":
            _cancel_class(inst)
            db.session.commit()
            flash("Class cancelled — everyone booked has been notified.", "success")
            return redirect(url_for("ops_admin.schedule_builder"))
        return redirect(url_for("ops_admin.instance_edit", instance_id=inst.id))
    roster = [
        b
        for b in inst.bookings
        if b.status in (BookingStatus.booked.value, BookingStatus.attended.value)
    ]
    return render_template(
        "ops/instance_edit.html", inst=inst, trainers=trainers, roster=roster
    )


def _log_substitution(inst: ClassInstance, old_id: int | None, new_id: int | None):
    old = db.session.get(Trainer, old_id).name if old_id else "unassigned"
    new = db.session.get(Trainer, new_id).name if new_id else "unassigned"
    stamp = f"[{utcnow():%Y-%m-%d %H:%M}] sub: {old} → {new} by {current_user.email}"
    inst.notes = f"{inst.notes}\n{stamp}" if inst.notes else stamp


def _notify_substitution(inst: ClassInstance) -> None:
    coach = inst.trainer.name if inst.trainer else "a new coach"
    when = fmt_local(inst.starts_at_utc)
    for b in inst.bookings:
        if b.status != BookingStatus.booked.value:
            continue
        guardian = b.attendee.guardian
        send_email(
            guardian, guardian.email,
            f"Coach update for {inst.class_type.name} ({when})",
            render_template(
                "emails/sub_notice.html",
                guardian=guardian,
                attendee=b.attendee,
                class_name=inst.class_type.name,
                when=when,
                coach=coach,
            ),
            "sub_notice", inst.client_account_id, attendee_id=b.attendee_id,
        )


# ---------------------------------------------------------------- trainers ---
@bp.route("/trainers", methods=["GET", "POST"])
@staff_required
def trainers():
    if request.method == "POST" and request.form.get("action") == "invite":
        t = db.session.get(Trainer, request.form.get("trainer_id", type=int))
        if t is None or t.client_account_id != _cid():
            abort(404)
        if not t.email:
            flash("Add an email to this trainer first, then invite.", "error")
            return redirect(url_for("ops_admin.trainers"))
        from ..services.signed_links import SALT_SET_PASSWORD, make_token
        from ..services.urls import absolute_url

        u = (
            db.session.query(User)
            .filter_by(client_account_id=_cid(), email=t.email.lower())
            .one_or_none()
        )
        if u is None:
            u = User(
                client_account_id=_cid(),
                email=t.email.lower(),
                name=t.name,
                role=Role.trainer.value,
            )
            db.session.add(u)
            db.session.flush()
        if u.role == Role.member.value:
            u.role = Role.trainer.value  # promote a coach who was a member
        t.user_id = u.id
        u.invited_at = utcnow()
        url = absolute_url(
            "portal.set_password", token=make_token(u.id, SALT_SET_PASSWORD)
        )
        send_email(
            None, t.email, "Your Box2Fit coach login",
            render_template("emails/magic_link.html", user=u, url=url),
            "coach_invite", _cid(),
        )
        db.session.commit()
        flash(
            f"Login invite sent to {t.email} — after setting a password they "
            "sign in at /ops/login and land on their coach view.",
            "success",
        )
        return redirect(url_for("ops_admin.trainers"))
    if request.method == "POST" and request.form.get("action") == "delete":
        t = db.session.get(Trainer, request.form.get("trainer_id", type=int))
        if t is None or t.client_account_id != _cid():
            abort(404)
        # Deleting removes them everywhere: unassign from all weekly slots
        # and every class occurrence (past ones show "—" in reports).
        for tpl in db.session.query(ScheduleTemplate).filter_by(trainer_id=t.id):
            tpl.trainer_id = None
        for inst in db.session.query(ClassInstance).filter_by(trainer_id=t.id):
            inst.trainer_id = None
        name = t.name
        db.session.delete(t)
        db.session.commit()
        flash(f"{name} deleted and unassigned from all classes.", "success")
        return redirect(url_for("ops_admin.trainers"))
    if request.method == "POST":
        tid = request.form.get("trainer_id", type=int)
        t = db.session.get(Trainer, tid) if tid else Trainer(client_account_id=_cid())
        if t.client_account_id != _cid():
            abort(404)
        t.name = request.form.get("name", "").strip()
        t.email = request.form.get("email", "").strip() or None
        t.role_title = request.form.get("role_title", "").strip() or None
        t.bio = request.form.get("bio", "").strip() or None
        t.certifications = [
            c.strip() for c in (request.form.get("certs") or "").split(",") if c.strip()
        ]
        t.pay_rate_cents = request.form.get("pay_rate", type=int)  # v1.1-ready
        was_active = t.active if tid else True
        t.active = request.form.get("active") == "on"
        if tid is None:
            db.session.add(t)
        unassigned = 0
        if was_active and not t.active and tid:
            # Inactive coaches never show anywhere: unassign from templates
            # and all future classes.
            for tpl in db.session.query(ScheduleTemplate).filter_by(
                client_account_id=_cid(), trainer_id=t.id
            ):
                tpl.trainer_id = None
                unassigned += 1
            for inst in db.session.query(ClassInstance).filter(
                ClassInstance.client_account_id == _cid(),
                ClassInstance.trainer_id == t.id,
                ClassInstance.local_date >= today_local(),
            ):
                inst.trainer_id = None
        db.session.commit()
        if unassigned:
            flash(
                f"Trainer saved and unassigned from {unassigned} weekly slots "
                "and all upcoming classes.",
                "success",
            )
        else:
            flash("Trainer saved.", "success")
        return redirect(url_for("ops_admin.trainers"))
    rows = db.session.query(Trainer).filter_by(client_account_id=_cid()).all()
    return render_template("ops/trainers.html", trainers=rows)


# ------------------------------------------------------------- call list ---
@bp.get("/calls")
@staff_required
def calls():
    """Call-first short forms (2026-10-26), by stage: to call, booked (first
    class still to come), to pay (class done or sign-up link sent), paid.
    Paid is read from the real records."""
    from ..models import Enquiry
    from ..services import enquiry as enq_svc
    from ..services.marketing_report import ad_label
    from ..services.tzutil import fmt_local

    tab = request.args.get("show", "to_call")
    rows, counts = [], {k: 0 for k, _ in enq_svc.STAGES}
    for e in (
        db.session.query(Enquiry).filter_by(client_account_id=_cid())
        .order_by(Enquiry.created_at.desc()).limit(500)
    ):
        won = enq_svc.outcome(e)
        st = enq_svc.stage(e, won)
        counts[st] += 1
        if tab != "all" and st != tab:
            continue
        o = enq_svc.OFFERS.get(e.offer, {})
        rows.append({
            "e": e, "stage": st, "waiver": bool(o.get("waiver")),
            "offer": o.get("label", e.offer),
            "age": enq_svc.age_on(e.dob),
            "child_age": enq_svc.age_on(e.child_dob),
            "link": None if o.get("waiver") else enq_svc.signup_link(e),
            "ad": ad_label(e.utm_content) if e.utm_content else "direct",
            "asked": fmt_local(e.created_at, "%a %b %d, %I:%M %p"),
        })
    return render_template(
        "ops/calls.html", rows=rows, show=tab, counts=counts,
        stages=enq_svc.STAGES, statuses=enq_svc.STATUSES,
    )


def _enquiry_or_404(enquiry_id: int):
    from ..models import Enquiry

    e = db.session.get(Enquiry, enquiry_id)
    if e is None or e.client_account_id != _cid():
        abort(404)
    return e


def _back_to_calls():
    return redirect(url_for("ops_admin.calls", show=request.form.get("show", "to_call")))


@bp.post("/calls/<int:enquiry_id>")
@staff_required
def call_update(enquiry_id: int):
    from ..services import enquiry as enq_svc

    e = _enquiry_or_404(enquiry_id)
    status = request.form.get("status")
    if status in dict(enq_svc.STATUSES):
        e.status = status
    e.notes = (request.form.get("notes") or "").strip()[:2000] or None
    db.session.commit()
    flash(f"Saved {e.name}.", "success")
    return _back_to_calls()


@bp.post("/calls/<int:enquiry_id>/book")
@staff_required
def call_book(enquiry_id: int):
    """The gym booked their first class on the phone."""
    e = _enquiry_or_404(enquiry_id)
    try:
        e.booked_for = date.fromisoformat((request.form.get("booked_for") or "").strip())
    except ValueError:
        flash("Pick the date of their first class.", "error")
        return _back_to_calls()
    if e.status != "not_interested":
        e.status = "agreed"
    db.session.commit()
    flash(f"{e.name} booked for {e.booked_for.strftime('%a %b %d')}. They move to To pay after that class.", "success")
    return _back_to_calls()


@bp.post("/calls/<int:enquiry_id>/send-card")
@staff_required
def call_send_card(enquiry_id: int):
    """After their first class: email (and text, if OK'd) the card link."""
    from ..services import enquiry as enq_svc

    e = _enquiry_or_404(enquiry_id)
    used = enq_svc.send_card_email(e)
    db.session.commit()
    if used:
        flash(f"Card link sent to {e.name} by {' and '.join(used)}.", "success")
    else:
        flash(f"Couldn't send the card link to {e.name}: no email on file.", "error")
    return _back_to_calls()


@bp.post("/calls/<int:enquiry_id>/send-link")
@staff_required
def call_send_link(enquiry_id: int):
    from ..services import enquiry as enq_svc

    e = _enquiry_or_404(enquiry_id)
    email = (request.form.get("email") or "").strip().lower()
    if email and "@" in email:
        e.email = email
    if request.form.get("sms_ok"):
        e.sms_ok = True  # they agreed on the call to get it by text
    used = enq_svc.send_signup_link(e)
    db.session.commit()
    if used:
        flash(f"Sign-up link sent to {e.name} by {' and '.join(used)}.", "success")
    else:
        flash(f"No mobile OK'd for texts and no email for {e.name}: copy the link and send it yourself.", "error")
    return _back_to_calls()


# ------------------------------------------------------- member directory ---


@bp.get("/members")
@staff_required
def members():
    q = (request.args.get("q") or "").strip().lower()
    users = (
        db.session.query(User)
        .filter_by(client_account_id=_cid(), role=Role.member.value)
        .order_by(User.created_at.desc())
        .all()
    )
    if q:
        users = [
            u
            for u in users
            if q in u.name.lower()
            or q in u.email.lower()
            or q in (u.phone or "")
            or any(q in a.first_name.lower() for a in u.attendees)
        ]
    from ..services import email_tracking, member_sections as ms

    show = request.args.get("show")
    if show not in {key for key, _ in ms.SECTIONS}:
        show = ms.WORKING
    tracking_ok = True
    if show == ms.AWAITING or q:
        tracking_ok = email_tracking.sync(_cid())
    info = ms.build(_cid(), users)
    counts = {key: 0 for key, _ in ms.SECTIONS}
    for u in users:
        counts[info[u.id].section] += 1
    # A search looks across all three sections, so nobody gets lost.
    shown = users if q else [u for u in users if info[u.id].section == show]
    if not q:
        if show == ms.PAYING:  # failed payments first
            shown.sort(key=lambda u: not info[u.id].past_due)
        elif show == ms.AWAITING:  # newest email first
            shown.sort(key=lambda u: info[u.id].payment_emails[0].sent_at, reverse=True)
        elif show == ms.WORKING:  # who needs action first, newest first within
            shown.sort(key=lambda u: info[u.id].next_order)
        else:
            shown.sort(key=lambda u: info[u.id].last_activity, reverse=True)
    rows = []
    for u in shown[:200]:
        i = info[u.id]
        rows.append({
            **_member_row(u), "info": i,
            "email_status": email_tracking.email_status(i.payment_emails) if i.payment_emails else None,
            "membership": _paying_subscription(u) if i.section == ms.PAYING else None,
            "rebook": _rebook_context(u) if i.section != ms.PAYING else None,
        })
    return render_template(
        "ops/members.html", rows=rows, q=q, invite_segments=AD_INVITE_SEGMENTS,
        sections=ms.SECTIONS, counts=counts, show=show,
        section_names=dict(ms.SECTIONS), today=today_local(), tracking_ok=tracking_ok,
        class_options=_rebook_class_options() if any(r["rebook"] for r in rows) else [],
    )


def _rebook_class_options() -> list[dict]:
    """Classes staff can book someone into: the next three weeks, by type."""
    from ..models import ClassType
    from ..services.scheduling import booked_counts
    from ..services.tzutil import fmt_local, now_utc

    classes = (
        db.session.query(ClassInstance)
        .join(ClassType, ClassInstance.class_type_id == ClassType.id)
        .filter(
            ClassInstance.client_account_id == _cid(),
            ClassInstance.status == InstanceStatus.scheduled.value,
            ClassInstance.accepts_trials.is_(True),
            ClassType.active.is_(True),
            ClassInstance.starts_at_utc > now_utc(),
            ClassInstance.starts_at_utc < now_utc() + timedelta(days=21),
        )
        .order_by(ClassType.name, ClassInstance.starts_at_utc)
        .all()
    )
    counts = booked_counts([c.id for c in classes]) if classes else {}
    return [
        {
            "id": c.id,
            "type_id": c.class_type_id,
            "type": c.class_type.name,
            "label": fmt_local(c.starts_at_utc, "%a %b %d · %I:%M %p")
            + (f" · {c.cohort_label}" if c.cohort_label else ""),
            "left": c.capacity - counts.get(c.id, 0),
        }
        for c in classes
    ]


def _open_enquiry(u: User):
    from ..models import Enquiry

    return (
        db.session.query(Enquiry)
        .filter(
            Enquiry.client_account_id == _cid(), Enquiry.user_id == u.id,
            Enquiry.status != "not_interested",
        )
        .order_by(Enquiry.created_at.desc())
        .first()
    )


def _rebook_context(u: User) -> dict:
    """What the row's Rebook panel needs: who, what they last booked, and any
    upcoming class it would replace."""
    from ..services.tzutil import fmt_local, now_utc

    ids = [a.id for a in u.attendees] or [0]
    bookings = (
        db.session.query(Booking).join(ClassInstance)
        .filter(Booking.attendee_id.in_(ids))
        .order_by(ClassInstance.starts_at_utc.desc())
        .all()
    )
    live = [
        b for b in bookings
        if b.status == BookingStatus.booked.value and b.class_instance.starts_at_utc > now_utc()
    ]
    replace = live[-1] if live else None  # the soonest upcoming class
    latest = replace or (bookings[0] if bookings else None)
    return {
        "attendee_id": latest.attendee_id if latest else None,
        "type_id": latest.class_instance.class_type_id if latest else None,
        "replace": replace,
        "replace_label": (
            f"{replace.attendee.first_name}: {replace.class_instance.class_type.name}, "
            + fmt_local(replace.class_instance.starts_at_utc, "%a %b %d")
        ) if replace else None,
        "phone_booking": _open_enquiry(u) is not None,
    }


@bp.post("/members/<int:user_id>/rebook")
@staff_required
def member_rebook(user_id: int):
    """The row's Rebook tool: book or move someone into a class, or set a
    first-class date for a Call list person, and keep what they said as a
    staff note. Any one of those on its own is fine."""
    from ..models import AttendeeKind, AttendeeProfile, MemberNote
    from ..services import booking_flow
    from ..services.scheduling import validate_bookable
    from ..services.tzutil import fmt_local, now_utc

    u = db.session.get(User, user_id)
    if u is None or u.client_account_id != _cid() or u.role != Role.member.value:
        abort(404)
    back = url_for(
        "ops_admin.members", show=request.form.get("show") or None,
        q=request.form.get("q") or None,
    )
    instance_id = request.form.get("instance_id", type=int)
    raw_date = (request.form.get("date_only") or "").strip()
    note = (request.form.get("note") or "").strip()[:2000]
    if not (instance_id or raw_date or note):
        flash("Pick a class or a date, or add a note.", "error")
        return redirect(back)

    chosen = request.form.get("attendee_id", type=int)
    attendee = next((a for a in u.attendees if a.id == chosen), None) or (
        u.attendees[0] if u.attendees else None
    )
    enquiry = _open_enquiry(u)
    message = f"Note saved for {u.name}. No class was changed."

    if instance_id:
        target = db.session.get(ClassInstance, instance_id)
        if not (
            target
            and target.client_account_id == _cid()
            and target.status == InstanceStatus.scheduled.value
            and target.starts_at_utc > now_utc()
        ):
            flash("That class isn't available to book. Nothing was saved.", "error")
            return redirect(back)
        if attendee is None:
            attendee = AttendeeProfile(
                client_account_id=_cid(), user_id=u.id,
                kind=AttendeeKind.self_.value, first_name=u.name.split(" ")[0],
            )
            db.session.add(attendee)
            db.session.flush()
        previous = (
            db.session.query(Booking).filter_by(attendee_id=attendee.id)
            .order_by(Booking.id.desc()).first()
        )
        kind = previous.kind if previous else "trial"
        lead_id = previous.lead_id if previous else None
        if lead_id is None:
            lead = db.session.query(Lead).filter_by(user_id=u.id).order_by(Lead.id).first()
            lead_id = lead.id if lead else None
        err = validate_bookable(target, attendee=attendee, for_trial=kind == "trial")
        if err:
            db.session.rollback()
            flash(f"{err} Nothing was saved.", "error")
            return redirect(back)
        replace = db.session.get(Booking, request.form.get("replace_booking_id", type=int) or 0)
        if replace is not None and replace.attendee_id != attendee.id:
            replace = None
        new, moved = booking_flow.place_rebooking(attendee, target, kind, lead_id, replace=replace)
        when = fmt_local(target.starts_at_utc, "%a %b %d · %I:%M %p")
        if new is None:
            db.session.rollback()
            flash(f"{attendee.first_name} is already booked for {when}. Nothing was saved.", "info")
            return redirect(back)
        if enquiry:  # keep the Call list in step
            enquiry.booked_for = target.local_date
            enquiry.status = "agreed"
        notify = bool(request.form.get("notify"))
        if notify:
            booking_flow.send_booking_confirmation(new)
        message = (
            f"{attendee.first_name} {'moved to' if moved else 'booked into'} "
            f"{target.class_type.name}, {when}."
            + (" Confirmation sent." if notify else " No email sent.")
        )
    elif raw_date:
        try:
            first_class = date.fromisoformat(raw_date)
        except ValueError:
            first_class = None
        if first_class is None or first_class < today_local():
            flash("Pick today or a later date. Nothing was saved.", "error")
            return redirect(back)
        if enquiry is None:
            flash(f"{u.name} isn't on the Call list, so pick a class instead.", "error")
            return redirect(back)
        enquiry.booked_for = first_class
        enquiry.status = "agreed"
        message = f"{u.name} booked for {first_class:%a %b %d}. No email sent."

    if note:
        db.session.add(MemberNote(
            client_account_id=_cid(), user_id=u.id,
            attendee_id=attendee.id if attendee else None,
            author_user_id=current_user.id, body=note,
        ))
    db.session.commit()
    flash(message, "success")
    return redirect(back)


@bp.route("/members/lapsed-email", methods=["GET", "POST"])
@admin_required
def lapsed_email():
    """Write, preview, test and send a marketing email to Lapsed. The list is
    worked out again at send time, so it can't go to anyone newly left out."""
    from ..services import lapsed_email as le
    from ..services.messaging import send_email
    from ..services.unsubscribe import unsubscribe_url

    fields = ("subject", "headline", "body", "button_text", "button_link")
    content = {k: (request.form.get(k) or "").strip() for k in fields}
    action = request.form.get("action")
    error = None
    if request.method == "POST":
        if not content["subject"] or not content["body"]:
            error = "Add a subject line and a message first."
        elif content["button_link"] and not content["button_link"].startswith("https://"):
            error = "The button link must be a full web address starting with https://"
        elif bool(content["button_text"]) != bool(content["button_link"]):
            error = "A button needs both its text and its link."

    def people():
        return le.audience(_cid(), content["subject"])

    if request.method == "POST" and not error and action == "test":
        send_email(
            None, current_user.email, f"[TEST] {content['subject']}",
            le.render(current_user.name.split(" ")[0], content, unsubscribe_url(None)),
            "lapsed_offer_test", _cid(),
        )
        db.session.commit()
        flash(f"Test sent to {current_user.email}.", "success")
    elif request.method == "POST" and not error and action == "send":
        eligible = [p for p in people() if p.eligible]
        if str(len(eligible)) != request.form.get("expected"):
            error = (
                f"The list changed: it's now {len(eligible)} people. "
                "Nothing was sent. Check the list and press Send again."
            )
        else:
            results = [le.send_to(p.user, content) for p in eligible]
            db.session.commit()
            sent = sum(1 for m in results if m.delivery_status == "sent")
            failed = len(results) - sent
            flash(
                f"Sent to {sent} {'person' if sent == 1 else 'people'}."
                + (f" {failed} failed: send again to retry them." if failed else ""),
                "error" if failed else "success",
            )
            return redirect(url_for("ops_admin.lapsed_email"))

    everyone = people()
    preview = None
    if content["subject"] and content["body"]:
        preview = le.render("Alex", content, unsubscribe_url(None))
    return render_template(
        "ops/lapsed_email.html", content=content, error=error, preview=preview,
        eligible=[p for p in everyone if p.eligible],
        left_out=[p for p in everyone if not p.eligible],
    )


@bp.post("/members/<int:user_id>/send-payment-link")
@staff_required
def member_send_payment_link(user_id: int):
    """One button on a member's row. Sends the link that fits how they came
    in: the Call list card link (right terms for boot camp or the kids' free
    week), the after-class link once they've attended, otherwise the
    membership link. Only sends an email: nothing starts or charges until
    they add their card themselves."""
    from ..models import AttendeeKind, AttendeeProfile, Enquiry, Message
    from ..services import enquiry as enq_svc
    from ..services.billing import default_plan
    from ..services.email_tracking import PAYMENT_TEMPLATES
    from ..services.messaging import send_email, send_sms
    from ..services.signed_links import SALT_MEMBERSHIP_SETUP, make_payload_token
    from ..services.tax import price_with_gst_label
    from ..services.urls import absolute_url
    from .ops import _send_post_class_email

    u = db.session.get(User, user_id)
    if u is None or u.client_account_id != _cid() or u.role != Role.member.value:
        abort(404)
    back = url_for(
        "ops_admin.members", show=request.form.get("show") or None,
        q=request.form.get("q") or None,
    )
    if _paying_subscription(u):
        flash(f"{u.name} already has a membership.", "error")
        return redirect(back)

    enquiry = next(
        (
            e for e in db.session.query(Enquiry)
            .filter_by(client_account_id=_cid(), user_id=u.id)
            .order_by(Enquiry.created_at.desc())
            if e.status != "not_interested" and enq_svc.card_link(e)
        ),
        None,
    )
    attendee_ids = [a.id for a in u.attendees] or [0]
    bookings = (
        db.session.query(Booking).join(ClassInstance)
        .filter(Booking.attendee_id.in_(attendee_ids))
        .order_by(ClassInstance.local_date.desc(), Booking.id.desc())
        .all()
    )
    attended = next(
        (b for b in bookings if b.status == BookingStatus.attended.value
         and b.kind in ("trial", "walkin")),
        None,
    )
    to_email = u.email
    if enquiry:
        to_email = enquiry.email or u.email
        if not enq_svc.send_card_email(enquiry):
            flash(f"Couldn't send a payment link to {u.name}: no email on file.", "error")
            return redirect(back)
    elif attended:
        _send_post_class_email(attended, requested=True)
    else:
        plan = default_plan(_cid())
        if plan is None:
            flash("No active plan is configured to bill against.", "error")
            return redirect(back)
        attendee = bookings[0].attendee if bookings else (u.attendees[0] if u.attendees else None)
        if attendee is None:
            attendee = AttendeeProfile(
                client_account_id=_cid(), user_id=u.id,
                kind=AttendeeKind.self_.value, first_name=u.name.split(" ")[0],
            )
            db.session.add(attendee)
            db.session.flush()
        link = absolute_url(
            "funnel.membership_pay",
            token=make_payload_token(
                {"aid": attendee.id, "plan": plan.id, "charge_on": None}, SALT_MEMBERSHIP_SETUP
            ),
        )
        html = render_template(
            "emails/payment_link.html", name=u.name,
            price_label=price_with_gst_label(plan.price_cents), link=link,
        )
        send_email(u, u.email, "Set up your Box2Fit membership", html, "payment_link", _cid())
        if u.phone and u.consent_sms:
            send_sms(u, u.phone, f"Box2Fit: set up your membership payment here: {link}",
                     "payment_link", _cid(), transactional=True)
    db.session.flush()
    sent = (
        db.session.query(Message)
        .filter(Message.recipient == to_email, Message.channel == "email",
                Message.template.in_(PAYMENT_TEMPLATES))
        .order_by(Message.id.desc())
        .first()
    )
    db.session.commit()
    if sent is None or sent.delivery_status.startswith("error"):
        flash(f"The payment link to {to_email} failed to send. Try again in a moment.", "error")
    else:
        flash(f"Payment link sent to {to_email}. {u.name} is now in Awaiting payment.", "success")
    return redirect(back)


@bp.post("/members/<int:user_id>/section/<string:what>")
@staff_required
def member_section(user_id: int, what: str):
    """Manual overrides: hold someone in Working on, or lapse them now."""
    from ..services import member_sections as ms

    u = db.session.get(User, user_id)
    if u is None or u.client_account_id != _cid() or u.role != Role.member.value:
        abort(404)
    if what == "keep":
        u.keep_working_until = today_local() + timedelta(days=ms.KEEP_DAYS)
        u.marked_lapsed_at = None
        flash(f"{u.name} stays in New sign-ups until {u.keep_working_until:%b %d}.", "success")
    elif what == "lapse":
        u.marked_lapsed_at = utcnow()
        u.keep_working_until = None
        flash(f"{u.name} moved to Lapsed. They come back if they book or sign up again.", "success")
    else:
        abort(404)
    db.session.commit()
    return redirect(url_for(
        "ops_admin.members", show=request.form.get("show") or None,
        q=request.form.get("q") or None,
    ))


# Campaigns we actively advertise — the segments a gym-referred enquiry can
# be attributed to (label shown to staff, value used in the invite link).
AD_INVITE_SEGMENTS = [
    ("kids", "Kids Boxing (6–10)"),
    ("youth", "Youth Confidence (11–18)"),
    ("shehits", "She Hits (women)"),
    ("beast", "Guided Boxing"),
]


@bp.post("/members/invite")
@staff_required
def invite_from_ad():
    """Send a gym-referred ad enquiry a signed link that seeds the campaign
    attribution, then drops them into the normal booking flow. Keeps
    off-flow (called/walked-in) ad sign-ups tracked and credited."""
    from ..services.messaging import send_email
    from ..services.signed_links import SALT_AD_INVITE, make_payload_token
    from ..services.urls import absolute_url

    email = (request.form.get("email") or "").strip().lower()
    first = (request.form.get("first_name") or "").strip()
    segment = request.form.get("segment") or "kids"
    valid = {s for s, _ in AD_INVITE_SEGMENTS}
    if "@" not in email or "." not in email.split("@")[-1]:
        flash("Enter a valid email address to invite.", "error")
        return redirect(url_for("ops_admin.members"))
    if segment not in valid:
        segment = "kids"

    link = absolute_url(
        "funnel.ad_invite",
        token=make_payload_token({"email": email, "segment": segment}, SALT_AD_INVITE),
    )
    label = dict(AD_INVITE_SEGMENTS)[segment]
    html = render_template(
        "emails/ad_invite.html", first=first, label=label, link=link
    )
    # Transactional: the person asked the gym to sign them up, so this is a
    # requested message, not marketing.
    send_email(
        None, email, "Your free first class at Box2Fit White Rock",
        html, "ad_invite", _cid(),
    )
    db.session.commit()
    flash(
        f"Invite sent to {email} for {label} — they'll be attributed to the "
        "campaign when they book.",
        "success",
    )
    return redirect(url_for("ops_admin.members"))


@bp.post("/members/payment-link")
@staff_required
def send_payment_link():
    """Phone/other-app member: create them here and email/text a link to set
    up a recurring membership on our Stripe. Classes stay in the gym's own
    app; we hold the billing so it's tracked and commissioned."""
    from datetime import date as _date

    from ..models import (
        AttendeeKind,
        AttendeeProfile,
        Lead,
        LeadStatus,
    )
    from ..services import booking_flow
    from ..services.billing import default_plan
    from ..services.messaging import send_email, send_sms
    from ..services.signed_links import SALT_MEMBERSHIP_SETUP, make_payload_token
    from ..services.tax import price_with_gst_label
    from ..services.urls import absolute_url

    # Return to whichever screen the tool was used from (Members or Payments).
    back = url_for(
        "ops_admin.payments"
        if request.form.get("return_to") == "payments"
        else "ops_admin.members"
    )
    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    phone = (request.form.get("phone") or "").strip()
    segment = request.form.get("segment") or ""
    if not name or "@" not in email or "." not in email.split("@")[-1]:
        flash("A name and valid email are required to send a payment link.", "error")
        return redirect(back)
    plan = default_plan(_cid())
    if plan is None:
        flash("No active plan is configured to bill against.", "error")
        return redirect(back)

    guardian = booking_flow.get_or_create_guardian(
        _cid(), name=name, email=email, phone=phone or "",
        consent_email=False, consent_sms=False,  # staff can't opt someone in
    )
    db.session.flush()
    attendee = (
        db.session.query(AttendeeProfile)
        .filter_by(user_id=guardian.id, kind=AttendeeKind.self_.value)
        .one_or_none()
    )
    if attendee is None:
        attendee = AttendeeProfile(
            client_account_id=_cid(), user_id=guardian.id,
            kind=AttendeeKind.self_.value, first_name=name.split(" ")[0],
        )
        db.session.add(attendee)
        db.session.flush()

    # Attribution: a phoned-in ad enquiry — tracked, and honest that it came
    # by phone rather than a click (shows as call-in on the Marketing page).
    seg = segment if segment in {s for s, _ in AD_INVITE_SEGMENTS} else None
    db.session.add(
        Lead(
            client_account_id=_cid(), user_id=guardian.id, name=name,
            email=email, phone=phone or "", segment=seg,
            status=LeadStatus.new.value, utm_source="meta", utm_medium="phone",
            utm_campaign=seg, utm_content="call-in", first_touch_at=utcnow(),
        )
    )

    raw = (request.form.get("first_charge_on") or "").strip()
    charge_on = None
    if raw:
        try:
            when = _date.fromisoformat(raw)
            if when > today_local():
                charge_on = when
        except ValueError:
            charge_on = None

    token = make_payload_token(
        {
            "aid": attendee.id,
            "plan": plan.id,
            "charge_on": charge_on.isoformat() if charge_on else None,
        },
        SALT_MEMBERSHIP_SETUP,
    )
    link = absolute_url("funnel.membership_pay", token=token)
    html = render_template(
        "emails/payment_link.html",
        name=name, price_label=price_with_gst_label(plan.price_cents), link=link,
    )
    send_email(guardian, email, "Set up your Box2Fit membership", html,
               "payment_link", _cid())
    if phone:
        send_sms(
            guardian, phone,
            f"Box2Fit: set up your membership payment here — {link}",
            "payment_link", _cid(), transactional=True,
        )
    db.session.commit()
    flash(
        f"Payment link sent to {email}" + (" and texted" if phone else "")
        + " — the membership bills through us once they add a card.",
        "success",
    )
    return redirect(back)


def _paying_subscription(u: User) -> Subscription | None:
    """For the Paying section: what they pay and when it next charges."""
    from ..services.member_sections import PAYING_STATUSES

    return (
        db.session.query(Subscription)
        .filter(Subscription.user_id == u.id, Subscription.status.in_(PAYING_STATUSES))
        .first()
    )


def _member_row(u: User) -> dict:
    subs = db.session.query(Subscription).filter_by(user_id=u.id).all()
    status = "trial"
    for s in subs:
        if s.status in (SubscriptionStatus.active.value, SubscriptionStatus.pending.value):
            status = s.status
            break
        if s.status == SubscriptionStatus.past_due.value:
            status = "past_due"
            break
        if s.status == SubscriptionStatus.cancelled.value:
            status = "cancelled"
    ids = [a.id for a in u.attendees] or [0]
    attended = (
        db.session.query(Booking)
        .join(ClassInstance)
        .filter(
            Booking.attendee_id.in_(ids),
            Booking.status == BookingStatus.attended.value,
        )
        .order_by(ClassInstance.starts_at_utc.desc())
        .all()
    )
    last_visit = attended[0].class_instance.local_date if attended else None
    lead = db.session.query(Lead).filter_by(user_id=u.id).order_by(Lead.id).first()
    flags = []
    if not attended:
        flags.append("first-timer")
    return {
        "user": u,
        "status": status,
        "visits": len(attended),
        "last_visit": last_visit,
        "flags": flags,
        "source": (lead.utm_source or lead.landing_variant) if lead else None,
        "cohorts": [s.cohort_label for s in subs if s.cohort_label],
    }


def _send_payer_link(u, attendee_id, name, email, phone, first_charge) -> None:
    """Staff: email (and text) someone else a link to pay for one member."""
    from ..services import payer

    att = next((a for a in u.attendees if a.id == attendee_id), None)
    name, email, phone = ((v or "").strip() for v in (name, email, phone))
    if att is None or not name or "@" not in email or "." not in email.split("@")[-1]:
        flash("Enter the payer's name and a valid email.", "error")
        return
    if phone:
        from ..services.calls import normalize_phone

        phone = normalize_phone(phone)
        if not phone:
            flash("That phone number doesn't look right. Fix it or leave it blank.", "error")
            return
    charge_on = None
    if (first_charge or "").strip():
        try:
            charge_on = date.fromisoformat(first_charge.strip())
        except ValueError:
            pass
        if charge_on is None or not today_local() < charge_on <= today_local() + timedelta(days=62):
            flash("The first payment date has to be in the next two months.", "error")
            return
    link, token = payer.create(u, att, name, email, phone, charge_on, current_user.email)
    if stripe_service_ready():
        try:
            payer.quote(link)  # would the payer hit a wall? tell staff now
        except payer.PayerError as exc:
            db.session.rollback()
            flash(f"Link not sent. {exc}", "error")
            return
    emailed, texted = payer.send_link(link, token)
    db.session.commit()
    if not emailed and not texted:
        link.revoked_at = utcnow()
        db.session.commit()
        flash(f"The link to {link.email} didn't send. Try again in a moment.", "error")
        return
    how = " and ".join(w for w, ok in (("emailed", emailed), ("texted", texted)) if ok)
    note = " The text didn't send." if texted is False else ("" if emailed else " The email didn't send.")
    flash(f"Link {how} to {link.name} ({link.email}).{note} "
          f"{att.first_name}'s payments start once they finish it.", "success")


def stripe_service_ready() -> bool:
    from ..services import stripe_service

    return stripe_service.is_configured()


def _punch_passes(u):
    from ..models import OneOffCharge

    return (
        db.session.query(OneOffCharge)
        .filter(
            OneOffCharge.user_id == u.id,
            OneOffCharge.sessions.isnot(None),
            OneOffCharge.status.in_(("paid", "pending")),
        )
        .order_by(OneOffCharge.created_at.desc())
        .all()
    )


@bp.route("/members/<int:user_id>", methods=["GET", "POST"])
@staff_required
def member_detail(user_id: int):
    u = db.session.get(User, user_id) or abort(404)
    if u.client_account_id != _cid():
        abort(404)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "note":
            body = (request.form.get("body") or "").strip()
            if body:
                db.session.add(
                    MemberNote(
                        client_account_id=_cid(),
                        user_id=u.id,
                        attendee_id=request.form.get("attendee_id", type=int),
                        author_user_id=current_user.id,
                        body=body,
                    )
                )
                db.session.commit()
                flash("Note added.", "success")
        elif action == "resend_invite":
            from ..services.signed_links import SALT_SET_PASSWORD, make_token
            from ..services.urls import absolute_url

            url = absolute_url(
                "portal.set_password", token=make_token(u.id, SALT_SET_PASSWORD)
            )
            send_email(
                u, u.email, "Your Box2Fit member account",
                render_template("emails/magic_link.html", user=u, url=url),
                "invite", _cid(),
            )
            u.invited_at = utcnow()
            db.session.commit()
            flash("Invite re-sent.", "success")
        elif action == "send_card_link":
            # "I need to change my card" — same secure Stripe Elements page
            # the dunning email uses, sent on request (no failed payment
            # needed, no password needed). Neutral wording, not a dunning.
            from ..services.billing import card_update_url

            url = card_update_url(u)
            send_email(
                u, u.email, "Your card update link — Box2Fit",
                render_template("emails/card_update.html", guardian=u, update_url=url),
                "card_update", _cid(),
            )
            if u.phone:
                send_sms(
                    u, u.phone,
                    f"Box2Fit: here's your secure link to update the card on "
                    f"your membership (takes a minute): {url}",
                    "card_update", _cid(),
                )
            db.session.commit()
            flash(
                f"Card update link sent to {u.email}"
                + (" and texted." if u.phone else "."),
                "success",
            )
        elif action == "password_reset":
            from .portal import send_password_reset

            send_password_reset(u)
            db.session.commit()
            flash(f"Password reset link emailed to {u.email}.", "success")
        elif action == "cancel_booking":
            from ..services import waitlist

            bk = db.session.get(Booking, request.form.get("booking_id", type=int))
            if bk and bk.attendee.user_id == u.id and (
                bk.status == BookingStatus.booked.value
            ):
                bk.status = BookingStatus.cancelled.value
                bk.cancelled_at = utcnow()
                waitlist.promote_next(bk.class_instance)
                db.session.commit()
                flash("Booking cancelled — the spot has been released.", "success")
            else:
                flash("That booking cannot be cancelled.", "error")
        elif action == "rebook":
            # Rebook a no-show/cancelled booking, OR reschedule a still-
            # upcoming booked one, into a chosen (or next same-slot) class.
            # For a live future booking this also releases the old seat and
            # offers it to any waitlist. A fresh confirmation is sent.
            from ..services import booking_flow
            from ..services.scheduling import validate_bookable
            from ..services.tzutil import fmt_local, now_utc

            bk = db.session.get(Booking, request.form.get("booking_id", type=int))
            if not (bk and bk.attendee.user_id == u.id):
                flash("That booking can't be rebooked.", "error")
                return redirect(url_for("ops_admin.member_detail", user_id=u.id))
            old = bk.class_instance
            chosen_id = request.form.get("instance_id", type=int)
            if chosen_id:  # staff picked a specific class from the dropdown
                target = db.session.get(ClassInstance, chosen_id)
                if not (
                    target
                    and target.client_account_id == u.client_account_id
                    and target.status == InstanceStatus.scheduled.value
                    and target.starts_at_utc > now_utc()
                ):
                    flash("That class isn't available to book.", "error")
                    return redirect(
                        url_for("ops_admin.member_detail", user_id=u.id)
                    )
            else:  # default: the next occurrence of the same weekly slot
                q = db.session.query(ClassInstance).filter(
                    ClassInstance.client_account_id == u.client_account_id,
                    ClassInstance.status == InstanceStatus.scheduled.value,
                    ClassInstance.starts_at_utc > now_utc(),
                    ClassInstance.id != old.id,
                )
                if old.template_id:
                    q = q.filter(ClassInstance.template_id == old.template_id)
                else:
                    q = q.filter(ClassInstance.class_type_id == old.class_type_id)
                    if old.cohort_label:
                        q = q.filter(ClassInstance.cohort_label == old.cohort_label)
                target = q.order_by(ClassInstance.starts_at_utc).first()
                if target is None:
                    flash(
                        f"No upcoming {old.class_type.name} class to rebook into.",
                        "error",
                    )
                    return redirect(
                        url_for("ops_admin.member_detail", user_id=u.id)
                    )
            err = validate_bookable(
                target, attendee=bk.attendee, for_trial=bk.kind == "trial"
            )
            if err:
                flash(err, "error")
                return redirect(url_for("ops_admin.member_detail", user_id=u.id))
            new, rescheduled = booking_flow.place_rebooking(
                bk.attendee, target, bk.kind, bk.lead_id, replace=bk
            )
            if new is None:
                flash(
                    f"{bk.attendee.first_name} is already booked for "
                    f"{fmt_local(target.starts_at_utc, '%a %b %d')}.",
                    "info",
                )
                return redirect(url_for("ops_admin.member_detail", user_id=u.id))
            booking_flow.send_booking_confirmation(new)
            db.session.commit()
            verb = "rescheduled to" if rescheduled else "rebooked into"
            flash(
                f"{bk.attendee.first_name} {verb} "
                f"{target.class_type.name} on "
                f"{fmt_local(target.starts_at_utc, '%A %b %d · %I:%M %p')} — "
                "confirmation sent.",
                "success",
            )
        elif action == "resend_membership_email":
            # Re-runs the post-class flow for an attended trial: auto-start
            # on a vaulted card, otherwise the activation-link email again
            # (for "I never got it" — spam folders, typos, Hotmail).
            from .ops import _post_class_followup

            bk = db.session.get(Booking, request.form.get("booking_id", type=int))
            if (
                bk
                and bk.attendee.user_id == u.id
                and bk.status == BookingStatus.attended.value
                and bk.kind in ("trial", "walkin")
            ):
                sent = _post_class_followup(bk, requested=True)
                db.session.commit()
                if sent:
                    flash(
                        f"Membership link re-sent to {u.email}"
                        + (" and texted" if u.phone else "")
                        + ".",
                        "success",
                    )
            else:
                flash("That booking has no membership email to resend.", "error")
        elif action == "edit_attendee":
            from datetime import date as _date

            from ..models import AttendeeProfile

            att = db.session.get(
                AttendeeProfile, request.form.get("attendee_id", type=int)
            )
            first = (request.form.get("first_name") or "").strip()
            if att and att.user_id == u.id and first:
                att.first_name = first[:80]
                att.last_name = (request.form.get("last_name") or "").strip()[:80] or None
                if att.kind == "child":
                    yr = request.form.get("birth_year", type=int)
                    if yr and 1900 < yr <= _date.today().year:
                        att.birth_year = yr
                db.session.commit()
                flash(f"Details updated for {att.first_name}.", "success")
            else:
                flash("A first name is required.", "error")
        elif action in ("close_trial", "reopen_trial"):
            from ..models import AttendeeProfile

            att = db.session.get(
                AttendeeProfile, request.form.get("attendee_id", type=int)
            )
            if att and att.user_id == u.id:
                if action == "close_trial":
                    att.trial_closed_at = utcnow()
                    att.trial_closed_reason = (
                        request.form.get("reason") or ""
                    ).strip()[:120] or None
                    flash(
                        f"Follow-ups stopped for {att.first_name} — no nudge "
                        "emails, off the call list. Resume anytime.",
                        "success",
                    )
                else:
                    att.trial_closed_at = None
                    att.trial_closed_reason = None
                    flash(f"Follow-ups resumed for {att.first_name}.", "success")
                db.session.commit()
        elif action == "set_first_charge":
            from datetime import date as _date

            bk = db.session.get(Booking, request.form.get("booking_id", type=int))
            raw = (request.form.get("first_charge_on") or "").strip()
            when = None
            if raw:
                try:
                    when = _date.fromisoformat(raw)
                except ValueError:
                    when = None
                if when is None or when <= today_local():
                    flash("Pick a future date for the first charge.", "error")
                    return redirect(
                        url_for("ops_admin.member_detail", user_id=u.id)
                    )
            if bk and bk.attendee.user_id == u.id:
                bk.first_charge_on = when
                db.session.commit()
                flash(
                    f"First charge set for {when.strftime('%B %d, %Y')} — "
                    "applies when the membership is activated."
                    if when
                    else "First-charge date cleared (standard 48-hour lead).",
                    "success",
                )
        elif action == "sell_punch":
            from decimal import Decimal, InvalidOperation

            from ..models import AttendeeProfile as _Att
            from ..services import billing
            from ..services.tax import fmt_cents

            att = db.session.get(_Att, request.form.get("attendee_id", type=int) or 0)
            if att is None or att.user_id != u.id:
                att = u.attendees[0] if u.attendees else None
            raw = (request.form.get("amount") or "").strip().replace("$", "").replace(",", "")
            try:
                cents = int((Decimal(raw) * 100).to_integral_value())
            except (InvalidOperation, ValueError):
                cents = 0
            if cents < 100 or cents > 500000:
                flash("Enter the punch pass price, between $1 and $5,000 before GST.", "error")
            else:
                who = att.first_name if att else u.name.split()[0]
                charge = billing.create_one_off_charge(
                    _cid(), u, f"{billing.PUNCH_SESSIONS}-session punch pass ({who})", cents,
                    created_by=current_user.email, attendee=att, sessions=billing.PUNCH_SESSIONS,
                )
                if request.form.get("how") == "card":
                    paid, msg = billing.charge_one_off_on_file(charge, u)
                    if paid:
                        db.session.commit()
                        flash(f"Charged {fmt_cents(charge.total_cents)} incl. GST. {who} now has "
                              f"{billing.PUNCH_SESSIONS} sessions on a punch pass.", "success")
                    else:
                        charge.status = "cancelled"
                        db.session.commit()
                        flash(msg + " Nothing was charged. You can email a payment link instead.", "error")
                else:
                    billing.send_one_off_link(charge, u)
                    db.session.commit()
                    flash(f"Payment link sent to {u.email}" + (" and texted" if u.phone else "")
                          + f": {fmt_cents(charge.total_cents)} incl. GST. The pass starts when it's paid.",
                          "success")
        elif action in ("use_punch", "undo_punch"):
            from ..models import OneOffCharge

            charge = db.session.get(OneOffCharge, request.form.get("charge_id", type=int) or 0)
            if charge and charge.user_id == u.id and charge.status == "paid" and charge.sessions:
                if action == "use_punch" and charge.sessions_left > 0:
                    charge.sessions_used = (charge.sessions_used or 0) + 1
                    db.session.commit()
                    flash(f"Session used. {charge.sessions_left} of {charge.sessions} left.", "success")
                elif action == "undo_punch" and (charge.sessions_used or 0) > 0:
                    charge.sessions_used -= 1
                    db.session.commit()
                    flash(f"Undone. {charge.sessions_left} of {charge.sessions} left.", "success")
        elif action == "send_payer_link":
            _send_payer_link(
                u, request.form.get("attendee_id", type=int), request.form.get("payer_name"),
                request.form.get("payer_email"), request.form.get("payer_phone"),
                request.form.get("payer_first_charge"),
            )
        elif action in ("resend_payer_link", "revoke_payer_link"):
            from ..models import PayerLink
            from ..services import payer

            link = db.session.get(PayerLink, request.form.get("link_id", type=int) or 0)
            if link is None or link.user_id != u.id or not payer.is_open(link):
                flash("That link is already finished or cancelled.", "error")
            elif action == "revoke_payer_link":
                link.revoked_at = utcnow()
                db.session.commit()
                flash(f"Link cancelled. {link.name} can't use it any more.", "success")
            else:
                _send_payer_link(
                    u, link.attendee_id, link.name, link.email, link.phone,
                    link.first_charge_on.isoformat()
                    if link.first_charge_on and link.first_charge_on > today_local() else "",
                )
        elif action == "cancel_after_next":
            from ..services import billing
            from ..services.tzutil import fmt_local

            sub = db.session.get(Subscription, request.form.get("sub_id", type=int))
            if sub and sub.user_id == u.id:
                try:
                    ends = billing.cancel_after_next_charge(sub, note=f"by {current_user.email}")
                except Exception:
                    db.session.rollback()
                    current_app.logger.exception("cancel after next charge failed (sub=%s)", sub.id)
                    flash("Stripe didn't accept that, so nothing changed. Try again or do it in Stripe.", "error")
                else:
                    db.session.commit()
                    if ends:
                        flash(
                            f"Done. They'll be charged on {fmt_local(sub.current_period_end, '%b %d')}, "
                            f"then the membership ends {fmt_local(ends, '%b %d')} with no more charges.",
                            "success",
                        )
                    else:
                        flash("There's no upcoming charge on this membership, so nothing changed.", "error")
        elif action in ("cancel_sub", "cancel_sub_now"):
            from ..services import billing

            sub = db.session.get(Subscription, request.form.get("sub_id", type=int))
            if sub and sub.user_id == u.id:
                # "now" = goodwill/refund case: ends today, no notice period,
                # no further charges. Default = the terms' 30-day notice.
                now = action == "cancel_sub_now"
                billing.cancel_subscription(
                    sub,
                    reason=request.form.get("reason") or ("goodwill" if now else "staff_initiated"),
                    note=f"by {current_user.email}",
                    immediate=now,
                )
                db.session.commit()
                flash(
                    "Membership ended now — no further charges. Issue any refund in Stripe."
                    if now else "Membership cancelled (30-day notice recorded).",
                    "success",
                )
        return redirect(url_for("ops_admin.member_detail", user_id=u.id))

    row = _member_row(u)
    notes = (
        db.session.query(MemberNote)
        .filter_by(user_id=u.id)
        .order_by(MemberNote.created_at.desc())
        .all()
    )
    authors = {
        n.author_user_id: db.session.get(User, n.author_user_id).name for n in notes
    }
    bookings = (
        db.session.query(Booking)
        .join(ClassInstance)
        .filter(Booking.attendee_id.in_([a.id for a in u.attendees] or [0]))
        .order_by(ClassInstance.starts_at_utc.desc())
        .limit(20)
        .all()
    )
    subs = db.session.query(Subscription).filter_by(user_id=u.id).all()
    lead = db.session.query(Lead).filter_by(user_id=u.id).order_by(Lead.id).first()
    from ..services.tzutil import now_utc

    # Rebook/reschedule options: upcoming classes of the same type as any
    # missed/cancelled booking, or any still-upcoming booked one (reschedule).
    _now = now_utc()
    rebook_type_ids = {
        b.class_instance.class_type_id
        for b in bookings
        if b.status in (BookingStatus.no_show.value, BookingStatus.cancelled.value)
        or (
            b.status == BookingStatus.booked.value
            and b.class_instance.starts_at_utc > _now
        )
    }
    rebook_options: dict[int, list] = {}
    if rebook_type_ids:
        upcoming = (
            db.session.query(ClassInstance)
            .filter(
                ClassInstance.client_account_id == u.client_account_id,
                ClassInstance.status == InstanceStatus.scheduled.value,
                ClassInstance.starts_at_utc > now_utc(),
                ClassInstance.starts_at_utc < now_utc() + timedelta(days=21),
                ClassInstance.class_type_id.in_(rebook_type_ids),
            )
            .order_by(ClassInstance.starts_at_utc)
            .all()
        )
        for i in upcoming:
            rebook_options.setdefault(i.class_type_id, []).append(i)

    from ..services import stripe_service

    return render_template(
        "ops/member_detail.html",
        u=u,
        row=row,
        notes=notes,
        authors=authors,
        bookings=bookings,
        subs=subs,
        lead=lead,
        end_after_next_charge=__import__("app.services.billing", fromlist=["x"]).end_after_next_charge,
        now=now_utc(),
        rebook_options=rebook_options,
        card=stripe_service.card_summary(u),  # live: "did my card go through?"
        punch_passes=_punch_passes(u),
        payer_links=__import__("app.services.payer", fromlist=["x"]).open_links(u.id),
        payer_of=__import__("app.services.payer", fromlist=["x"]).for_subscription,
        punch_price=__import__("app.services.billing", fromlist=["x"]).PUNCH_PRICE_CENTS,
        guided_summary=__import__("app.services.guided", fromlist=["summary"]).summary,
    )


# ------------------------------------------------------------- marketing ---
@bp.route("/marketing", methods=["GET", "POST"])
@admin_required
def marketing():
    """Ad-campaign funnel: human traffic from the access logs (Meta's bot
    fleet filtered out) joined with lead/booking/activation truth from the
    database, per ad creative. Spend is entered manually from Ads Manager."""
    from ..models import SiteSetting
    from ..services.marketing_report import (
        CAMPAIGNS,
        DEFAULT_CAMPAIGN,
        call_first_funnel,
        db_funnel,
        traffic_funnel,
    )

    campaign = request.args.get("c", DEFAULT_CAMPAIGN)
    if campaign not in CAMPAIGNS:
        campaign = DEFAULT_CAMPAIGN
    if request.method == "POST" and request.form.get("action") == "spend":
        raw = (request.form.get("spend") or "").replace("$", "").strip()
        try:
            SiteSetting.set(f"marketing_spend_{campaign}", f"{float(raw):.2f}")
            db.session.commit()
            flash("Spend updated.", "success")
        except ValueError:
            flash("Enter spend as a number, e.g. 11.60", "error")
        return redirect(url_for("ops_admin.marketing", c=campaign))

    spend = float(SiteSetting.get(f"marketing_spend_{campaign}", "0") or 0)
    traffic = traffic_funnel(campaign)
    funnel = db_funnel(_cid(), campaign)
    leads_n = funnel["totals"]["leads"]
    return render_template(
        "ops/marketing.html",
        campaign=campaign,
        campaigns=CAMPAIGNS,
        cfg=CAMPAIGNS[campaign],
        traffic=traffic,
        funnel=funnel,
        calls=call_first_funnel(_cid(), campaign),
        spend=spend,
        cpl=(spend / leads_n) if leads_n else None,
        **_time_suggestion_summary(),
    )


def _time_suggestion_summary() -> dict:
    """"This time doesn't work" answers from the landing pages: counts per
    slot and the latest rows, across all programs (the question is about the
    schedule, not one campaign)."""
    from collections import Counter

    from ..blueprints.funnel import TIME_SLOTS
    from ..models import TimeSuggestion

    rows = (
        db.session.query(TimeSuggestion)
        .filter(TimeSuggestion.client_account_id == _cid())
        .order_by(TimeSuggestion.created_at.desc())
        .limit(200)
        .all()
    )
    counts = Counter()
    for r in rows:
        for t in (r.times or "").split(","):
            if t:
                counts[t] += 1
    labels = dict(TIME_SLOTS)
    ranked = [(labels.get(k, k), n) for k, n in counts.most_common()]
    from ..services import challenge as ch

    return {
        "time_rows": rows[:25], "time_ranked": ranked, "time_total": len(rows), "time_labels": labels,
        "challenge": ch.CHALLENGE, "challenge_taken": ch.spots_taken(_cid()),
    }


# ---------------------------------------------------------------- reports ---
@bp.get("/payments")
@admin_required
def payments():
    """Live payments ledger for reconciliation: every charge we attempt,
    newest first, with the processor's outcome (paid / failed / refunded)."""
    from ..models import Payment

    status = request.args.get("status") or ""
    q = (
        db.session.query(Payment)
        # $0 rows are trial-start invoices (no money moves) — hide them so
        # the ledger only shows real charges to reconcile.
        .filter(Payment.client_account_id == _cid(), Payment.amount_cents > 0)
        .order_by(Payment.created_at.desc())
    )
    if status in ("paid", "failed", "refunded"):
        q = q.filter(Payment.status == status)
    rows = q.limit(500).all()

    if request.args.get("format") == "csv":
        import csv
        import io

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            ["when", "member", "email", "status", "amount", "gst",
             "your_25pct", "refunded", "invoice", "charge", "note"]
        )
        for p in rows:
            member = db.session.get(User, p.user_id)
            w.writerow([
                fmt_local(p.created_at, "%Y-%m-%d %H:%M"),
                member.name if member else "",
                member.email if member else "",
                p.status,
                f"{p.amount_cents / 100:.2f}",
                f"{p.tax_cents / 100:.2f}",
                f"{p.agency_share_cents / 100:.2f}",
                f"{p.refunded_cents / 100:.2f}",
                p.stripe_invoice_id or "",
                p.stripe_charge_id or "",
                p.note or "",
            ])
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=box2fit-payments.csv"},
        )

    members = {
        m.id: m
        for m in db.session.query(User).filter(
            User.id.in_([p.user_id for p in rows] or [0])
        )
    }
    paid = [p for p in rows if p.status == "paid"]
    # Commission owed is all-time, whatever filter is showing: everything
    # earned on paid charges, less what the gym has already paid us.
    from sqlalchemy import func

    from ..models import CommissionPayout

    earned_cents = (
        db.session.query(func.coalesce(func.sum(Payment.agency_share_cents), 0))
        .filter(Payment.client_account_id == _cid(), Payment.status == "paid")
        .scalar()
    )
    payouts = (
        db.session.query(CommissionPayout)
        .filter(CommissionPayout.client_account_id == _cid())
        .order_by(CommissionPayout.paid_on.desc(), CommissionPayout.id.desc())
        .all()
    )
    received_cents = sum(x.amount_cents for x in payouts)
    totals = {
        "collected": sum(p.amount_cents - p.refunded_cents for p in paid) / 100,
        "commission": sum(p.agency_share_cents for p in paid) / 100,
        "earned": earned_cents / 100,
        "received": received_cents / 100,
        "owed": (earned_cents - received_cents) / 100,
        "paid": len(paid),
        "failed": sum(1 for p in rows if p.status == "failed"),
        "refunded": sum(1 for p in rows if p.status == "refunded"),
    }
    # One-off payment links (punch cards etc.): pending ones need chasing,
    # paid ones already appear in the ledger above via their Payment row.
    from ..models import OneOffCharge

    one_offs = (
        db.session.query(OneOffCharge)
        .filter(OneOffCharge.client_account_id == _cid(), OneOffCharge.status != "cancelled")
        .order_by(OneOffCharge.created_at.desc())
        .limit(50)
        .all()
    )
    for c in one_offs:
        if c.user_id not in members:
            members[c.user_id] = db.session.get(User, c.user_id)
    return render_template(
        "ops/payments.html", rows=rows, members=members, totals=totals,
        status=status, invite_segments=AD_INVITE_SEGMENTS, one_offs=one_offs,
        payouts=payouts, today=date.today().isoformat(),
    )


@bp.post("/payments/received")
@admin_required
def add_commission_payout():
    """Record money the gym has already paid us; it comes off "still owed"."""
    from decimal import Decimal, InvalidOperation

    from ..models import CommissionPayout

    back = url_for("ops_admin.payments")
    raw = (request.form.get("amount") or "").strip().replace("$", "").replace(",", "")
    try:
        cents = int((Decimal(raw) * 100).to_integral_value())
    except (InvalidOperation, ValueError):
        cents = 0
    if cents < 1 or cents > 10_000_000:
        flash("Enter the amount they paid you, e.g. 250.00.", "error")
        return redirect(back)
    try:
        paid_on = date.fromisoformat(request.form.get("paid_on") or "")
    except ValueError:
        paid_on = date.today()
    note = (request.form.get("note") or "").strip()[:200] or None
    db.session.add(CommissionPayout(
        client_account_id=_cid(), amount_cents=cents, paid_on=paid_on,
        note=note, created_by=current_user.email,
    ))
    db.session.commit()
    flash(f"Recorded ${cents / 100:,.2f} paid to you on {paid_on:%b %d}.", "success")
    return redirect(back)


@bp.post("/payments/received/<int:payout_id>/delete")
@admin_required
def delete_commission_payout(payout_id: int):
    from ..models import CommissionPayout

    row = db.session.get(CommissionPayout, payout_id)
    if row is None or row.client_account_id != _cid():
        abort(404)
    db.session.delete(row)
    db.session.commit()
    flash("Removed that payment.", "success")
    return redirect(url_for("ops_admin.payments"))


@bp.get("/reports")
@admin_required
def reports():
    start = today_local() - timedelta(days=28)
    instances = (
        db.session.query(ClassInstance)
        .filter(
            ClassInstance.client_account_id == _cid(),
            ClassInstance.local_date >= start,
            ClassInstance.local_date <= today_local(),
            ClassInstance.status == InstanceStatus.scheduled.value,
        )
        .all()
    )
    counts = booked_counts([i.id for i in instances])

    # fill heatmap: weekday × hour → avg fill %
    heat: dict = defaultdict(list)
    for i in instances:
        heat[(i.local_date.weekday(), i.local_time.hour)].append(
            min(1.0, counts.get(i.id, 0) / i.capacity) if i.capacity else 0
        )
    heatmap = {k: round(100 * sum(v) / len(v)) for k, v in heat.items()}
    hours = sorted({h for (_, h) in heatmap})

    # attendance trend, 8 weeks
    attended = (
        db.session.query(Booking)
        .join(ClassInstance)
        .filter(
            Booking.client_account_id == _cid(),
            Booking.status == BookingStatus.attended.value,
            ClassInstance.local_date >= today_local() - timedelta(weeks=8),
        )
        .all()
    )
    weekly: dict = defaultdict(int)
    for b in attended:
        y, w, _ = b.class_instance.local_date.isocalendar()
        weekly[f"{y}-W{w:02d}"] += 1
    trend = sorted(weekly.items())

    # churn by reason
    churn: dict = defaultdict(int)
    for s in (
        db.session.query(Subscription)
        .filter_by(client_account_id=_cid(), status=SubscriptionStatus.cancelled.value)
        .all()
    ):
        churn[s.cancel_reason or "unknown"] += 1

    # trial funnel by class type and trainer
    trials = (
        db.session.query(Booking)
        .join(ClassInstance)
        .filter(Booking.client_account_id == _cid(), Booking.kind.in_(["trial", "walkin"]))
        .all()
    )
    activated_attendees = {
        s.attendee_id
        for s in db.session.query(Subscription)
        .filter(Subscription.client_account_id == _cid(), Subscription.activated_at.isnot(None))
        .all()
    }
    tf: dict = defaultdict(lambda: {"booked": 0, "showed": 0, "converted": 0})
    tf_trainer: dict = defaultdict(lambda: {"booked": 0, "showed": 0, "converted": 0})
    for b in trials:
        keys = [b.class_instance.class_type.name]
        tkeys = [b.class_instance.trainer.name if b.class_instance.trainer else "—"]
        for k in keys:
            tf[k]["booked"] += 1
            if b.status == BookingStatus.attended.value:
                tf[k]["showed"] += 1
            if b.attendee_id in activated_attendees:
                tf[k]["converted"] += 1
        for k in tkeys:
            tf_trainer[k]["booked"] += 1
            if b.status == BookingStatus.attended.value:
                tf_trainer[k]["showed"] += 1
            if b.attendee_id in activated_attendees:
                tf_trainer[k]["converted"] += 1

    # no-show / late-cancel leaders (staff-only view, never member-facing)
    ns_rows = (
        db.session.query(Booking)
        .filter(
            Booking.client_account_id == _cid(),
            Booking.status.in_([BookingStatus.no_show.value]),
        )
        .all()
    )
    lc_rows = (
        db.session.query(Booking)
        .filter(Booking.client_account_id == _cid(), Booking.late_cancel.is_(True))
        .all()
    )
    per_member: dict = defaultdict(lambda: {"no_shows": 0, "late_cancels": 0})
    for b in ns_rows:
        per_member[b.attendee.display_name]["no_shows"] += 1
    for b in lc_rows:
        per_member[b.attendee.display_name]["late_cancels"] += 1
    ns_report = sorted(
        per_member.items(),
        key=lambda kv: -(kv[1]["no_shows"] + kv[1]["late_cancels"]),
    )[:15]

    mrr = sum(
        s.mrr_cents
        for s in db.session.query(Subscription)
        .filter_by(client_account_id=_cid(), status=SubscriptionStatus.active.value)
        .all()
    )
    return render_template(
        "ops/reports.html",
        heatmap=heatmap,
        hours=hours,
        trend=trend,
        churn=sorted(churn.items(), key=lambda kv: -kv[1]),
        trial_by_class=dict(tf),
        trial_by_trainer=dict(tf_trainer),
        ns_report=ns_report,
        mrr=mrr,
        weekdays=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    )


EXPORTS = {
    "members": (
        User,
        ["id", "name", "email", "phone", "role", "consent_email", "consent_sms", "created_at"],
    ),
    "leads": (
        Lead,
        ["id", "name", "email", "phone", "segment", "status", "utm_source",
         "utm_medium", "utm_campaign", "utm_content", "landing_variant",
         "referral_code", "created_at"],
    ),
    "bookings": (
        Booking,
        ["id", "attendee_id", "class_instance_id", "kind", "status", "late_cancel",
         "booked_at", "cancelled_at", "checked_in_at"],
    ),
    "payments": (
        Payment,
        ["id", "user_id", "subscription_id", "stripe_invoice_id", "amount_cents",
         "agency_share_cents", "refunded_cents", "status", "paid_at"],
    ),
    "subscriptions": (
        Subscription,
        ["id", "user_id", "attendee_id", "cohort_label", "status", "mrr_cents",
         "activated_at", "cancelled_at", "cancel_reason"],
    ),
    "calls": (
        Call,
        ["id", "tracking_number", "caller_number", "duration_sec", "started_at",
         "matched_lead_id", "outcome"],
    ),
}


@bp.get("/export/<name>.csv")
@admin_required
def export_csv(name: str):
    if name not in EXPORTS:
        abort(404)
    model, cols = EXPORTS[name]
    rows = db.session.query(model).filter_by(client_account_id=_cid()).all() \
        if hasattr(model, "client_account_id") else db.session.query(model).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(cols)
    for r in rows:
        writer.writerow([getattr(r, c) for c in cols])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={name}.csv"},
    )


# ----------------------------------------------------------- announcements ---
@bp.route("/announcements", methods=["GET", "POST"])
@staff_required
def announcements():
    from ..services.booking_flow import admin_alert_recipients

    if request.method == "POST":
        action = request.form.get("action")
        if action == "add_alert_email":
            email = (request.form.get("alert_email") or "").strip().lower()
            if "@" not in email or "." not in email.split("@")[-1]:
                flash("Enter a valid email address.", "error")
            else:
                emails = admin_alert_recipients()
                if email not in emails:
                    emails.append(email)
                    SiteSetting.set("admin_notify_emails", ",".join(emails))
                    db.session.commit()
                flash(f"{email} now receives new sign-up alerts.", "success")
            return redirect(url_for("ops_admin.announcements"))
        elif action == "remove_alert_email":
            email = (request.form.get("alert_email") or "").strip().lower()
            emails = [e for e in admin_alert_recipients() if e != email]
            SiteSetting.set("admin_notify_emails", ",".join(emails))
            db.session.commit()
            flash(
                f"{email} removed"
                + (" — no alert recipients remain!" if not emails else "."),
                "success" if emails else "error",
            )
            return redirect(url_for("ops_admin.announcements"))
        if action == "create":
            db.session.add(
                Announcement(
                    client_account_id=_cid(),
                    title=request.form.get("title", "").strip(),
                    body=request.form.get("body", "").strip(),
                    class_type_id=request.form.get("class_type_id", type=int) or None,
                    created_by=current_user.email,
                )
            )
            db.session.commit()
            flash("Announcement live — it now shows in the portal.", "success")
        elif action == "toggle":
            a = db.session.get(Announcement, request.form.get("id", type=int))
            if a and a.client_account_id == _cid():
                a.active = not a.active
                db.session.commit()
        elif action == "email":
            a = db.session.get(Announcement, request.form.get("id", type=int))
            if a and a.client_account_id == _cid():
                sent = _email_announcement(a)
                db.session.commit()
                flash(f"Announcement emailed to {sent} members (consent + news pref respected).", "success")
        return redirect(url_for("ops_admin.announcements"))
    rows = (
        db.session.query(Announcement)
        .filter_by(client_account_id=_cid())
        .order_by(Announcement.created_at.desc())
        .all()
    )
    class_types = db.session.query(ClassType).filter_by(client_account_id=_cid()).all()
    type_names = {c.id: c.name for c in class_types}
    return render_template(
        "ops/announcements.html",
        rows=rows,
        class_types=class_types,
        type_names=type_names,
        alert_emails=admin_alert_recipients(),
    )


def _email_announcement(a: Announcement) -> int:
    from ..services.unsubscribe import unsubscribe_url

    members = (
        db.session.query(User)
        .filter_by(client_account_id=_cid(), role=Role.member.value, active=True)
        .all()
    )
    sent = 0
    for m in members:
        prefs = {"news": True, **(m.notify_prefs or {})}
        if not prefs.get("news"):
            continue
        msg = send_email(
            m, m.email, a.title,
            render_template("emails/announcement.html", user=m, a=a, unsubscribe_url=unsubscribe_url(m)),
            "announcement", _cid(), transactional=False,  # respects CASL consent
            unsubscribe_link=unsubscribe_url(m),
        )
        if msg.delivery_status != "suppressed_no_consent":
            sent += 1
    a.emailed_at = utcnow()
    return sent


# ----------------------------------------------------------------- reviews ---
@bp.route("/reviews", methods=["GET", "POST"])
@staff_required
def reviews():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "save":
            rid = request.form.get("id", type=int)
            r = db.session.get(Review, rid) if rid else Review(client_account_id=_cid())
            if r.client_account_id != _cid():
                abort(404)
            r.reviewer_name = request.form.get("reviewer_name", "").strip()
            r.quote_text = request.form.get("quote_text", "").strip()  # verbatim!
            r.rating = request.form.get("rating", type=int) or 5
            r.segment_tags = request.form.get("segment_tags", "").strip()
            r.display_order = request.form.get("display_order", type=int) or 0
            r.active = request.form.get("active") == "on"
            if rid is None:
                db.session.add(r)
            db.session.commit()
            flash("Review saved.", "success")
        elif action == "badge":
            SiteSetting.set("google_rating", request.form.get("google_rating", "5.0"))
            SiteSetting.set(
                "google_review_count", request.form.get("google_review_count", "0")
            )
            db.session.commit()
            flash("Aggregate badge updated.", "success")
        return redirect(url_for("ops_admin.reviews"))
    rows = (
        db.session.query(Review)
        .filter_by(client_account_id=_cid())
        .order_by(Review.display_order, Review.id)
        .all()
    )
    return render_template(
        "ops/reviews.html",
        rows=rows,
        google_rating=SiteSetting.get("google_rating", "5.0"),
        google_review_count=SiteSetting.get("google_review_count", "0"),
    )


# ------------------------------------------------------------ one-off charges ---
@bp.post("/payments/one-off")
@admin_required
def send_one_off_charge():
    """Punch cards and other fixed amounts: staff type name, email, what it is
    and the pre-tax amount; the customer gets a signed link to pay on Stripe
    Checkout; staff are emailed when it lands. No usage tracking here."""
    from decimal import Decimal, InvalidOperation

    from ..services import billing, booking_flow
    from ..services.tax import fmt_cents

    back = url_for("ops_admin.payments")
    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    phone = (request.form.get("phone") or "").strip()
    description = (request.form.get("description") or "").strip()
    raw_amount = (request.form.get("amount") or "").strip().replace("$", "").replace(",", "")
    if not name or "@" not in email or "." not in email.split("@")[-1]:
        flash("A name and a valid email are required.", "error")
        return redirect(back)
    if not description:
        flash("Say what the payment is for (e.g. 10-class punch card).", "error")
        return redirect(back)
    try:
        cents = int((Decimal(raw_amount) * 100).to_integral_value())
    except (InvalidOperation, ValueError):
        cents = 0
    if cents < 100 or cents > 500000:
        flash("Enter an amount between $1 and $5,000 (before GST).", "error")
        return redirect(back)

    guardian = booking_flow.get_or_create_guardian(
        _cid(), name=name, email=email, phone=phone or "",
        consent_email=False, consent_sms=False,  # staff can't opt someone in
    )
    db.session.flush()
    charge = billing.create_one_off_charge(
        _cid(), guardian, description, cents, created_by=current_user.email
    )
    billing.send_one_off_link(charge, guardian)
    db.session.commit()
    flash(
        f"Payment link sent to {email}" + (" and texted" if phone else "")
        + f": {description}, {fmt_cents(charge.total_cents)} incl. GST. You'll get an email when it's paid.",
        "success",
    )
    return redirect(back)


@bp.post("/payments/one-off/<int:charge_id>/<string:what>")
@admin_required
def one_off_charge_action(charge_id: int, what: str):
    from ..models import OneOffCharge
    from ..services import billing

    charge = db.session.get(OneOffCharge, charge_id)
    if charge is None or charge.client_account_id != _cid():
        abort(404)
    guardian = db.session.get(User, charge.user_id)
    if what == "resend" and charge.status == "pending":
        billing.send_one_off_link(charge, guardian)
        flash(f"Payment link re-sent to {guardian.email}.", "success")
    elif what == "cancel" and charge.status == "pending":
        charge.status = "cancelled"
        flash("Payment link cancelled; it no longer works.", "success")
    db.session.commit()
    return redirect(url_for("ops_admin.payments"))
