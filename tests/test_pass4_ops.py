"""Pass 4: schedule builder + cancel-class notifications, substitutions,
member directory + notes + flags, reports + CSV, announcements, reviews,
outbox dispatch, call matching — and the FINAL full-platform E2E."""
import json
import re
from datetime import timedelta

from app.extensions import db
from app.models import (
    Announcement,
    Booking,
    BookingStatus,
    Call,
    ClassInstance,
    EventOutbox,
    InstanceStatus,
    Lead,
    MemberNote,
    Message,
    Payment,
    Review,
    Role,
    StripeCustomer,
    Subscription,
    SubscriptionStatus,
    User,
    WaitlistEntry,
    utcnow,
)
from app.services.dispatch import drain, hash_user_data

from test_pass1_e2e import _book_child, _child_form, _first_instance
from test_pass2_money import _vault_card, _webhook
from test_pass3_portal import _login, _make_member


def _admin(app):
    """A gym_admin staff client (reports are admin-only)."""
    u = User(
        client_account_id=1, email="admin@test.local", name="Gym Admin",
        role=Role.gym_admin.value,
    )
    u.set_password("pw")
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    c.post("/ops/login", data={"email": "admin@test.local", "password": "pw"})
    return c


# ----------------------------------------------------- schedule + trainers ---
def test_schedule_builder_and_cancel_class(app, client, client_account):
    staff = _admin(app)
    r = staff.get("/ops/schedule-builder")
    assert r.status_code == 200

    # add a template with a trainer conflict → rejected
    from app.models import ClassType, ScheduleTemplate, Trainer

    kids = db.session.query(ClassType).filter_by(key="kids_7_10").one()
    trainer = db.session.query(Trainer).one()
    existing = db.session.query(ScheduleTemplate).first()
    r = staff.post(
        "/ops/schedule-builder",
        data={
            "action": "add_template",
            "class_type_id": kids.id,
            "weekday": existing.weekday,
            "start_time": existing.start_time_local.strftime("%H:%M"),
            "trainer_id": trainer.id,
        },
        follow_redirects=True,
    )
    assert b"coach already leads" in r.data
    assert b"Nothing added" in r.data

    # cancel a class with a booking → member notified, waitlist dissolved
    instance = _first_instance(client_account)
    _book_child(client, instance)
    guardian, child = _make_member(client_account, email="wl@example.com")
    from app.services import waitlist as wl

    wl.join(instance, child)
    db.session.commit()

    r = staff.post(
        f"/ops/instances/{instance.id}",
        data={"action": "cancel_class"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    db.session.refresh(instance)
    assert instance.status == InstanceStatus.cancelled.value
    booking = db.session.query(Booking).filter_by(class_instance_id=instance.id).one()
    assert booking.status == BookingStatus.cancelled.value
    cancel_msgs = db.session.query(Message).filter_by(template="class_cancelled").all()
    assert len(cancel_msgs) == 2  # email + sms
    assert db.session.query(WaitlistEntry).one().status == "released"


def test_deactivate_template_removes_future_classes(app, client, client_account):
    from app.models import ScheduleTemplate
    from app.services.scheduling import upcoming_instances

    staff = _admin(app)
    instance = _first_instance(client_account, "kids_7_10")
    _book_child(client, instance)  # one booked occurrence + one empty next week
    tpl = db.session.get(ScheduleTemplate, instance.template_id)

    r = staff.post(
        "/ops/schedule-builder",
        data={"action": "toggle_template", "template_id": tpl.id},
        follow_redirects=True,
    )
    assert b"deactivated" in r.data

    # gone from every schedule surface
    with app.test_request_context():
        occ = upcoming_instances(client_account.id, segment_tag="youth")
    assert all(o["instance"].class_type.key != "kids_7_10" for o in occ)
    assert b"Kids Boxing" not in staff.get("/ops/schedule").data  # live tab
    assert b"Kids Boxing" not in client.get("/book/youth").data   # funnel picker

    # the booked occurrence was cancelled WITH member notification
    db.session.refresh(instance)
    assert instance.status == InstanceStatus.cancelled.value
    assert db.session.query(Message).filter_by(template="class_cancelled").count() >= 1

    # reactivating puts the classes back
    staff.post(
        "/ops/schedule-builder",
        data={"action": "toggle_template", "template_id": tpl.id},
    )
    with app.test_request_context():
        occ = upcoming_instances(client_account.id, segment_tag="youth")
    assert any(o["instance"].class_type.key == "kids_7_10" for o in occ)


def test_add_new_class_type_and_schedule_it(app, client, client_account):
    """The Dance example: define a brand-new class in the catalog, place it
    on the weekly schedule, see it live everywhere."""
    from app.models import ClassType

    staff = _admin(app)
    r = staff.post(
        "/ops/schedule-builder",
        data={
            "action": "save_type", "name": "Dance Fit", "age_min": "", "age_max": "",
            "duration_min": "50", "default_capacity": "15", "segment_tag": "",
            "accepts_trials": "on", "active": "on",
        },
        follow_redirects=True,
    )
    assert b"added to the class catalog" in r.data
    dance = db.session.query(ClassType).filter_by(name="Dance Fit").one()
    assert dance.key == "dance_fit"

    r = staff.post(
        "/ops/schedule-builder",
        data={
            "action": "add_template", "class_type_id": str(dance.id), "cohort": "",
            "weekday": "2", "start_time": "17:30", "capacity": "",
        },
        follow_redirects=True,
    )
    assert b"repeats every Wednesday at 5:30 PM" in r.data
    assert b"Dance Fit" in staff.get("/ops/schedule").data  # live schedule
    assert b"Dance Fit" in client.get("/schedule").data     # public schedule

    # deactivating the class type clears it back off the calendar
    r = staff.post(
        "/ops/schedule-builder",
        data={
            "action": "save_type", "type_id": str(dance.id), "name": "Dance Fit",
            "age_min": "", "age_max": "", "duration_min": "50",
            "default_capacity": "15", "segment_tag": "", "accepts_trials": "on",
            # active checkbox omitted → inactive
        },
        follow_redirects=True,
    )
    assert b"upcoming classes removed" in r.data
    assert b"Dance Fit" not in staff.get("/ops/schedule").data


def test_add_weekly_class_on_multiple_days(app, client, client_account):
    """Group-style scheduling: one add places the class on several days
    (e.g. Mon/Wed/Fri) in a single action."""
    from app.models import ClassType, ScheduleTemplate

    staff = _admin(app)
    she = ClassType(
        client_account_id=client_account.id, key="she_hits", name="She Hits",
        segment_tag="shehits", duration_min=60, default_capacity=16,
    )
    db.session.add(she)
    db.session.commit()

    from werkzeug.datastructures import MultiDict

    r = staff.post(
        "/ops/schedule-builder",
        data=MultiDict(
            [
                ("action", "add_template"),
                ("class_type_id", str(she.id)), ("cohort", ""),
                ("weekdays", "0"), ("weekdays", "2"), ("weekdays", "4"),
                ("start_time", "18:00"), ("capacity", ""), ("trainer_id", ""),
            ]
        ),
        follow_redirects=True,
    )
    assert b"repeats every Monday, Wednesday, Friday at 6:00 PM" in r.data
    tpls = db.session.query(ScheduleTemplate).filter_by(class_type_id=she.id).all()
    assert sorted(t.weekday for t in tpls) == [0, 2, 4]
    assert all(t.start_time_local.hour == 18 for t in tpls)

    # occurrences exist on all three weekdays
    rows = db.session.query(ClassInstance).filter_by(class_type_id=she.id).all()
    assert {i.local_date.weekday() for i in rows} == {0, 2, 4}

    # no days picked → friendly error
    r = staff.post(
        "/ops/schedule-builder",
        data={
            "action": "add_template", "class_type_id": str(she.id),
            "cohort": "", "start_time": "18:00", "capacity": "",
        },
        follow_redirects=True,
    )
    assert b"Pick at least one day" in r.data


def test_coach_login_invite_and_phone_view(app, client, client_account):
    """Trainers become gatekeepers: invite from the Trainers page, sign in,
    land on their own class view, mark attendance — but the wider back
    office stays desk-only."""
    import re

    from datetime import time as dtime

    from app.models import ClassType, Role, ScheduleTemplate, Trainer, User
    from app.services.tzutil import local_to_utc, today_local

    staff = _admin(app)
    trainer = db.session.query(Trainer).first()
    trainer.email = "coach.gate@test.local"
    db.session.commit()

    # invite creates the trainer login + emails a set-password link
    r = staff.post(
        "/ops/trainers",
        data={"action": "invite", "trainer_id": str(trainer.id)},
        follow_redirects=True,
    )
    assert b"Login invite sent" in r.data
    coach_user = db.session.query(User).filter_by(email="coach.gate@test.local").one()
    assert coach_user.role == Role.trainer.value
    db.session.refresh(trainer)
    assert trainer.user_id == coach_user.id
    invite = db.session.query(Message).filter_by(template="coach_invite").one()
    set_url = re.search(r"/portal/set-password/[\w\-\.]+", invite.body_preview).group(0)

    # setting the password signs the coach in and lands on the COACH view,
    # never the member portal
    cbrowser = app.test_client()
    r = cbrowser.post(set_url, data={"password": "coachpass123"}, follow_redirects=False)
    assert "/ops/coach" in r.headers["Location"]
    r = cbrowser.get("/portal/", follow_redirects=False)
    assert "/ops/coach" in r.headers["Location"]  # portal bounces staff home
    cbrowser.get("/portal/logout")
    r = cbrowser.post(
        "/ops/login",
        data={"email": "coach.gate@test.local", "password": "coachpass123"},
        follow_redirects=False,
    )
    assert "/ops/coach" in r.headers["Location"]

    # give the coach a class TODAY with a booking
    kids = db.session.query(ClassType).filter_by(key="kids_7_10").one()
    inst = ClassInstance(
        client_account_id=client_account.id, class_type_id=kids.id,
        trainer_id=trainer.id, cohort_label="Group A",
        starts_at_utc=local_to_utc(today_local(), dtime(23, 50)),
        local_date=today_local(), local_time=dtime(23, 50),
        duration_min=45, capacity=12,
    )
    db.session.add(inst)
    db.session.commit()
    other = _first_instance(client_account, "kids_7_10")
    _book_child(client, other)  # creates guardian+child; rebook onto today
    booking = db.session.query(Booking).one()
    booking.class_instance_id = inst.id
    db.session.commit()

    # a class later in the week shows up collapsed under Upcoming
    from datetime import timedelta

    later = ClassInstance(
        client_account_id=client_account.id, class_type_id=kids.id,
        trainer_id=trainer.id, cohort_label="Group A",
        starts_at_utc=local_to_utc(today_local() + timedelta(days=3), dtime(16, 0)),
        local_date=today_local() + timedelta(days=3), local_time=dtime(16, 0),
        duration_min=45, capacity=12,
    )
    db.session.add(later)
    db.session.commit()

    r = cbrowser.get("/ops/coach")
    assert b"Maya" in r.data
    assert b"Here" in r.data  # the big attendance button
    assert b"Upcoming" in r.data
    assert later.local_date.strftime("%A").encode() in r.data

    # coach marks attendance → bounced back to coach view, booking attended
    r = cbrowser.post(
        f"/ops/bookings/{booking.id}/attendance",
        data={"action": "attended"},
        follow_redirects=False,
    )
    assert "/ops/coach" in r.headers["Location"]
    db.session.refresh(booking)
    assert booking.status == BookingStatus.attended.value

    # the rest of the back office is closed to coaches
    for path in ("/ops/today", "/ops/members", "/ops/schedule-builder",
                 "/ops/kiosk", "/ops/announcements"):
        assert cbrowser.get(path).status_code == 403, path


def test_trial_followup_nudge_and_call_list(app, client, client_account):
    """Attended trials without a membership get exactly one next-day email
    nudge (TRIAL_FOLLOWUP_DAYS), and appear on the Today page's follow-up
    call list."""
    from datetime import time as dtime, timedelta

    from app.models import ClassType
    from app.services.tzutil import local_to_utc, today_local
    from app.tasks.jobs import send_trial_followups

    # attended trial exactly TRIAL_FOLLOWUP_DAYS ago, no membership
    kids = db.session.query(ClassType).filter_by(key="kids_7_10").one()
    past = today_local() - timedelta(days=app.config["TRIAL_FOLLOWUP_DAYS"])
    inst = ClassInstance(
        client_account_id=client_account.id, class_type_id=kids.id,
        cohort_label="Group A",
        starts_at_utc=local_to_utc(past, dtime(16, 0)),
        local_date=past, local_time=dtime(16, 0), duration_min=45, capacity=12,
    )
    db.session.add(inst)
    db.session.commit()
    other = _first_instance(client_account, "kids_7_10")
    _book_child(client, other)
    booking = db.session.query(Booking).one()
    booking.class_instance_id = inst.id
    booking.status = BookingStatus.attended.value
    db.session.commit()

    assert send_trial_followups.apply().get() == 1
    nudge = db.session.query(Message).filter_by(
        template="trial_followup", channel="email"
    ).one()
    assert "/activate/" in nudge.body_preview
    assert "still open" in nudge.subject

    # strictly once
    assert send_trial_followups.apply().get() == 0

    # and the Today page lists them for the front desk
    staff = _admin(app)
    r = staff.get("/ops/today")
    assert b"Trial follow-ups" in r.data
    assert b"Maya" in r.data


def test_staff_cancel_booking_from_member_page(app, client, client_account):
    """Ops member page can cancel a trial booking (e.g. an emailed
    cancellation request) — spot released, status recorded."""
    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    guardian_id = booking.attendee.user_id

    staff = _admin(app)
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={"action": "cancel_booking", "booking_id": str(booking.id)},
        follow_redirects=True,
    )
    assert b"Booking cancelled" in r.data
    db.session.refresh(booking)
    assert booking.status == BookingStatus.cancelled.value
    assert booking.cancelled_at is not None

    # cancelling again is refused gracefully
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={"action": "cancel_booking", "booking_id": str(booking.id)},
        follow_redirects=True,
    )
    assert b"cannot be cancelled" in r.data


def test_template_starts_on_gates_generation(app, client_account):
    """A template with starts_on (program launch date) generates no
    instances before that date — used when a class is announced ahead of
    its first session."""
    from datetime import timedelta

    from app.models import ClassInstance, ScheduleTemplate
    from app.services.scheduling import generate_instances
    from app.services.tzutil import today_local

    tpl = db.session.query(ScheduleTemplate).first()
    launch = today_local() + timedelta(days=7)
    # Gate the whole program, as production does (every template of the
    # class type), so the picker window test below sees a clean launch.
    siblings = (
        db.session.query(ScheduleTemplate)
        .filter_by(class_type_id=tpl.class_type_id)
        .all()
    )
    for t in siblings:
        t.starts_on = launch
        db.session.query(ClassInstance).filter_by(template_id=t.id).delete()
    db.session.commit()

    generate_instances(client_account.id)
    db.session.commit()
    dates = [
        i.local_date
        for i in db.session.query(ClassInstance).filter_by(template_id=tpl.id)
    ]
    assert dates, "expected instances after the launch date"
    assert min(dates) >= launch

    # The picker window anchors at the launch date: a program starting
    # beyond today+14 still shows a full run, not just its opening day.
    from app.services.scheduling import upcoming_instances

    shown = [
        o["instance"].local_date
        for o in upcoming_instances(
            client_account.id, class_type_id=tpl.class_type_id
        )
    ]
    assert shown and min(shown) == min(dates)
    assert max(shown) >= launch + timedelta(days=10)


def test_marketing_report_page(app, client, client_account, tmp_path, monkeypatch):
    """Marketing page: parses the access log, filters Meta bot ranges and
    internal test links, tracks funnel steps per visitor, saves spend, and
    stays admin-only."""
    log = tmp_path / "access.log"
    ua = "Mozilla/5.0 (iPhone)"
    log.write_text(
        # human: lands on c1, opens picker, reaches details
        f'9.9.9.9 - - [27/Aug/2026:10:00:00 -0700] "GET /kids?v=c1&utm_source=meta&utm_campaign=kids HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'9.9.9.9 - - [27/Aug/2026:10:01:00 -0700] "GET /book/kids HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'9.9.9.9 - - [27/Aug/2026:10:02:00 -0700] "GET /book/kids/details HTTP/1.1" 200 1 "-" "{ua}"\n'
        # human: c3 bounce
        f'8.8.4.4 - - [27/Aug/2026:11:00:00 -0700] "GET /kids?v=c3&utm_source=meta&utm_campaign=kids HTTP/1.1" 200 1 "-" "{ua}"\n'
        # Meta bot fleet — must be excluded
        f'173.252.70.5 - - [27/Aug/2026:10:00:00 -0700] "GET /kids?v=c1&utm_source=meta HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'7.7.7.7 - - [27/Aug/2026:10:00:00 -0700] "GET /kids?v=c1&utm_source=meta HTTP/1.1" 200 1 "-" "facebookexternalhit/1.1"\n'
        # internal test link — excluded
        f'6.6.6.6 - - [27/Aug/2026:10:00:00 -0700] "GET /kids?v=c1&utm_source=meta&fbclid=fbclid HTTP/1.1" 200 1 "-" "{ua}"\n'
    )
    monkeypatch.setenv("NGINX_ACCESS_LOG", str(log))

    from app.services.marketing_report import traffic_funnel

    t = traffic_funnel("kids")
    assert t["totals"] == {"visitors": 2, "landings": 2, "picker": 1, "details": 1}
    assert t["per_ad"]["c1"]["details"] == 1
    assert t["per_ad"]["c3"]["visitors"] == 1

    staff = _admin(app)
    r = staff.get("/ops/marketing")
    assert r.status_code == 200
    assert b"Funnel by ad" in r.data

    r = staff.post(
        "/ops/marketing", data={"action": "spend", "spend": "11.60"},
        follow_redirects=True,
    )
    assert b"$11.60" in r.data

    # campaign switcher: youth tab works, junk falls back to kids
    assert b"utm" not in staff.get("/ops/marketing?c=youth").data  # renders
    assert staff.get("/ops/marketing?c=youth").status_code == 200
    assert staff.get("/ops/marketing?c=evil").status_code == 200

    # admin-only: front desk is refused
    fd = app.test_client()
    fd.post("/ops/login", data={"email": "frontdesk@test.local", "password": "pw"})
    assert fd.get("/ops/marketing").status_code == 403


def test_delete_trainer_unassigns_and_removes(app, client, client_account):
    from app.models import ScheduleTemplate, Trainer

    staff = _admin(app)
    trainer = db.session.query(Trainer).first()  # seeded, assigned to templates
    tid = trainer.id
    r = staff.post(
        "/ops/trainers",
        data={"action": "delete", "trainer_id": str(tid)},
        follow_redirects=True,
    )
    assert b"deleted and unassigned" in r.data
    assert db.session.get(Trainer, tid) is None
    assert (
        db.session.query(ScheduleTemplate).filter_by(trainer_id=tid).count() == 0
    )
    assert db.session.query(ClassInstance).filter_by(trainer_id=tid).count() == 0


def test_bulk_assign_coach_and_daily_override(app, client, client_account):
    from app.models import ScheduleTemplate, Trainer

    staff = _admin(app)
    frankie = Trainer(
        client_account_id=client_account.id, name="Coach Frankie", active=True
    )
    db.session.add(frankie)
    # clear existing assignments so "unassigned" scope covers everything
    for tpl in db.session.query(ScheduleTemplate).all():
        tpl.trainer_id = None
    for inst in db.session.query(ClassInstance).all():
        inst.trainer_id = None
    db.session.commit()

    # 1. bulk assign to all unassigned classes — conflicts (same-time kids/
    #    teens templates) are skipped and reported, not silently doubled
    r = staff.post(
        "/ops/schedule-builder",
        data={
            "action": "bulk_assign",
            "bulk_trainer_id": str(frankie.id),
            "scope": "unassigned",
        },
        follow_redirects=True,
    )
    assert b"Coach Frankie assigned to 1 weekly classes" in r.data
    assert b"Skipped (time overlaps)" in r.data  # the overlapping second slot
    assigned = [
        t for t in db.session.query(ScheduleTemplate).all() if t.trainer_id == frankie.id
    ]
    assert len(assigned) == 1
    inst = (
        db.session.query(ClassInstance)
        .filter_by(template_id=assigned[0].id)
        .first()
    )
    assert inst.trainer_id == frankie.id  # future occurrences follow

    # 2. daily override: swap the coach for ONE day only, with a booking
    sub = Trainer(client_account_id=client_account.id, name="Coach Daysub", active=True)
    db.session.add(sub)
    db.session.commit()
    target = _first_instance(client_account, "kids_7_10")
    _book_child(client, target)
    tpl_id = target.template_id
    tpl_trainer_before = db.session.get(ScheduleTemplate, tpl_id).trainer_id

    r = staff.post(
        f"/ops/instances/{target.id}/coach",
        data={"trainer_id": str(sub.id)},
        follow_redirects=True,
    )
    assert b"this day only" in r.data
    db.session.refresh(target)
    assert target.trainer_id == sub.id
    # the weekly default did NOT change
    assert db.session.get(ScheduleTemplate, tpl_id).trainer_id == tpl_trainer_before
    # other occurrences of the same template untouched
    others = (
        db.session.query(ClassInstance)
        .filter(
            ClassInstance.template_id == tpl_id, ClassInstance.id != target.id
        )
        .all()
    )
    assert all(i.trainer_id != sub.id for i in others)
    # booked member notified of the substitution
    assert db.session.query(Message).filter_by(template="sub_notice").count() >= 1

    # 3. scope=all: same control makes the coach the weekly default going
    # forward — template updated, all future occurrences follow
    r = staff.post(
        f"/ops/instances/{target.id}/coach",
        data={"trainer_id": str(sub.id), "scope": "all"},
        follow_redirects=True,
    )
    assert b"every" in r.data
    assert db.session.get(ScheduleTemplate, tpl_id).trainer_id == sub.id
    future = (
        db.session.query(ClassInstance)
        .filter(
            ClassInstance.template_id == tpl_id,
            ClassInstance.local_date >= target.local_date,
        )
        .all()
    )
    assert future and all(i.trainer_id == sub.id for i in future)

    # 4. scope=all with Coach TBA removes the coach from every week
    r = staff.post(
        f"/ops/instances/{target.id}/coach",
        data={"trainer_id": "", "scope": "all"},
        follow_redirects=True,
    )
    assert b"coach set to TBA" in r.data
    assert db.session.get(ScheduleTemplate, tpl_id).trainer_id is None
    for i in future:
        db.session.refresh(i)
        assert i.trainer_id is None


def test_move_weekly_class_time_keeps_bookings_and_notifies(
    app, client, client_account
):
    from datetime import time as dtime

    from app.models import ScheduleTemplate

    instance = _first_instance(client_account, "kids_7_10")
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    tpl = db.session.get(ScheduleTemplate, instance.template_id)
    # clear the seeded coach off the OTHER template so the move can't hit the
    # (correct) trainer-overlap rejection
    for other in db.session.query(ScheduleTemplate).all():
        if other.id != tpl.id:
            other.trainer_id = None
    db.session.commit()
    old_date = instance.local_date
    new_time = dtime(tpl.start_time_local.hour, 30)  # +30 min, same day

    staff = _admin(app)
    r = staff.post(
        "/ops/schedule-builder",
        data={
            "action": "save_template", "template_id": str(tpl.id),
            "weekday": str(tpl.weekday),
            "start_time": new_time.strftime("%H:%M"),
            "cohort": tpl.cohort_label or "", "capacity": "",
            "trainer_id": str(tpl.trainer_id or ""),
        },
        follow_redirects=True,
    )
    assert b"moved to the new day/time" in r.data

    db.session.refresh(instance)
    db.session.refresh(booking)
    assert instance.local_time == new_time      # occurrence moved
    assert instance.local_date == old_date
    assert booking.status == BookingStatus.booked.value  # booking intact
    change = db.session.query(Message).filter_by(template="schedule_change").all()
    assert {m.channel for m in change} == {"email", "sms"}


def test_today_hides_and_prunes_legacy_inactive_template_instances(
    app, client, client_account
):
    """Instances generated BEFORE their template was deactivated (pre-update
    orphans) must not show on Today/kiosk, and the prune sweep removes them."""
    from datetime import time as dtime

    from app.models import ClassType, ScheduleTemplate
    from app.services.class_admin import prune_inactive_template_instances
    from app.services.tzutil import local_to_utc, today_local

    ct = ClassType(
        client_account_id=client_account.id,
        key="legacy", name="Legacy Orphan Boxing", segment_tag="strong",
        duration_min=45, default_capacity=10,
    )
    db.session.add(ct)
    db.session.flush()
    tpl = ScheduleTemplate(
        client_account_id=client_account.id, class_type_id=ct.id,
        weekday=today_local().weekday(), start_time_local=dtime(23, 50),
        active=False,  # deactivated — but its instance below already exists
    )
    db.session.add(tpl)
    db.session.flush()
    orphan = ClassInstance(
        client_account_id=client_account.id, template_id=tpl.id,
        class_type_id=ct.id, starts_at_utc=local_to_utc(today_local(), dtime(23, 50)),
        local_date=today_local(), local_time=dtime(23, 50),
        duration_min=45, capacity=10,
    )
    db.session.add(orphan)
    db.session.commit()

    staff = _admin(app)
    assert b"Legacy Orphan Boxing" not in staff.get("/ops/today").data
    assert b"Legacy Orphan Boxing" not in staff.get("/ops/schedule").data

    pruned = prune_inactive_template_instances(client_account.id)
    db.session.commit()
    assert pruned == 1
    assert db.session.get(ClassInstance, orphan.id) is None  # empty → deleted


def test_deactivate_trainer_unassigns_everywhere(app, client, client_account):
    from app.models import ScheduleTemplate, Trainer

    staff = _admin(app)
    trainer = db.session.query(Trainer).first()
    assert b"Coach Alex T." in staff.get("/ops/schedule").data

    # save with the Active checkbox unticked → deactivation
    r = staff.post(
        "/ops/trainers",
        data={
            "trainer_id": trainer.id, "name": trainer.name,
            "role_title": "", "certs": "", "bio": "",
        },
        follow_redirects=True,
    )
    assert b"unassigned" in r.data
    assert all(
        t.trainer_id != trainer.id
        for t in db.session.query(ScheduleTemplate).all()
    )
    page = staff.get("/ops/schedule").data
    assert b"Coach Alex T." not in page  # inactive coaches never render
    assert b"Coach TBA" in page  # slots fall back to the TBA option


def test_substitution_notifies_members(app, client, client_account):
    from app.models import Trainer

    staff = _admin(app)
    instance = _first_instance(client_account)
    _book_child(client, instance)
    new_trainer = Trainer(
        client_account_id=client_account.id, name="Coach Sub", active=True
    )
    db.session.add(new_trainer)
    db.session.commit()

    staff.post(
        f"/ops/instances/{instance.id}",
        data={"action": "override", "trainer_id": new_trainer.id, "capacity": instance.capacity},
    )
    db.session.refresh(instance)
    assert instance.trainer_id == new_trainer.id
    assert "sub:" in (instance.notes or "")  # history logged
    notice = db.session.query(Message).filter_by(template="sub_notice").one()
    assert "Coach Sub" in notice.body_preview


def test_today_view_shows_new_signups(app, client, client_account):
    instance = _first_instance(client_account)
    _book_child(client, instance)
    staff = app.test_client()
    staff.post("/ops/login", data={"email": "frontdesk@test.local", "password": "pw"})
    r = staff.get("/ops/today")
    assert b"New sign-ups" in r.data
    assert b"Maya" in r.data
    assert b"Guardian: Sam Parent" in r.data
    # shows which day they signed up for (the class date)
    assert instance.local_date.strftime("%a %b %d").encode() in r.data
    # a cancelled signup still shows, chipped as cancelled
    booking = db.session.query(Booking).one()
    booking.status = BookingStatus.cancelled.value
    db.session.commit()
    r = staff.get("/ops/today")
    assert b"cancelled" in r.data


# ------------------------------------------------- directory, notes, flags ---
def test_member_directory_flags_and_notes(app, client, client_account):
    instance = _first_instance(client_account)
    _book_child(client, instance)
    staff = _admin(app)

    r = staff.get("/ops/members")
    assert b"Sam Parent" in r.data
    assert b"Booked " in r.data  # next step shown instead of the old first-timer tag

    guardian = db.session.query(User).filter_by(email="sam.parent@example.com").one()
    r = staff.post(
        f"/ops/members/{guardian.id}",
        data={"action": "note", "body": "Maya has a peanut allergy — epipen in bag"},
        follow_redirects=True,
    )
    assert b"peanut allergy" in r.data
    note = db.session.query(MemberNote).one()
    assert note.user_id == guardian.id

    # source attribution visible read-only
    r = staff.get(f"/ops/members/{guardian.id}")
    assert b"source:" in r.data


# --------------------------------------------------- reports, CSV, reviews ---
def test_reports_and_csv_admin_only(app, client, client_account):
    staff = _admin(app)
    r = staff.get("/ops/reports")
    assert r.status_code == 200
    assert b"Fill heatmap" in r.data

    r = staff.get("/ops/export/leads.csv")
    assert r.status_code == 200
    assert r.mimetype == "text/csv"
    assert b"utm_campaign" in r.data

    # front desk cannot see reports
    fd = app.test_client()
    fd.post("/ops/login", data={"email": "frontdesk@test.local", "password": "pw"})
    assert fd.get("/ops/reports").status_code == 403
    assert fd.get("/ops/export/payments.csv").status_code == 403


def test_announcements_portal_banner_and_consented_email(app, client, client_account):
    staff = _admin(app)
    guardian, _ = _make_member(client_account, email="news@example.com")
    guardian.consent_email = True  # CASL consent for the marketing-ish email
    db.session.commit()

    staff.post(
        "/ops/announcements",
        data={"action": "create", "title": "Holiday schedule", "body": "Closed Aug 4."},
    )
    a = db.session.query(Announcement).one()

    # portal banner
    _login(client, guardian.email)
    r = client.get("/portal/")
    assert b"Holiday schedule" in r.data

    # email respects consent + news pref
    staff.post("/ops/announcements", data={"action": "email", "id": a.id})
    sent = db.session.query(Message).filter_by(template="announcement").all()
    assert any(m.recipient == "news@example.com" for m in sent)


def test_review_crud_and_badge(app, client, client_account):
    staff = _admin(app)
    staff.post(
        "/ops/reviews",
        data={
            "action": "save", "reviewer_name": "New P.", "rating": "5",
            "quote_text": "Verbatim words here.", "segment_tags": "youth",
            "display_order": "1", "active": "on",
        },
    )
    assert db.session.query(Review).filter_by(reviewer_name="New P.").count() == 1
    staff.post(
        "/ops/reviews",
        data={"action": "badge", "google_rating": "4.9", "google_review_count": "31"},
    )
    r = client.get("/youth")
    assert b"4.9" in r.data and b"31 Google reviews" in r.data


# ------------------------------------------------------- tracking + calls ---
def test_outbox_dispatch_and_hashing(app, client, client_account):
    instance = _first_instance(client_account)
    _book_child(client, instance)
    pending = db.session.query(EventOutbox).filter(
        EventOutbox.dispatched_at.is_(None)
    ).count()
    assert pending >= 2  # Lead + Schedule

    # unconfigured destinations → marked dispatched with note (dev behavior)
    with app.test_request_context():
        done = drain()
    db.session.commit()
    assert done == pending
    assert (
        db.session.query(EventOutbox).filter(EventOutbox.dispatched_at.is_(None)).count()
        == 0
    )

    hashed = hash_user_data({"email": " Sam.Parent@Example.com ", "phone": "+16045550123"})
    assert hashed["em"][0] == __import__("hashlib").sha256(
        b"sam.parent@example.com"
    ).hexdigest()
    assert hashed["ph"][0] == __import__("hashlib").sha256(b"16045550123").hexdigest()


def test_call_webhook_matching_and_attribution(app, client, client_account):
    instance = _first_instance(client_account)
    _book_child(client, instance)
    lead = db.session.query(Lead).one()
    lead.status = "activated"
    db.session.commit()

    # No/wrong token → closed (the endpoint requires the shared secret)
    app.config["CALLS_WEBHOOK_TOKEN"] = "test-token"
    assert client.post("/api/v1/webhooks/calls", json={}).status_code == 403

    r = client.post(
        "/api/v1/webhooks/calls?token=test-token",
        json={
            "customer_phone_number": "604-330-2671",
            "tracking_phone_number": "+16040001111",
            "duration": "95",
            "start_time": "2026-07-24T10:00:00Z",
        },
    )
    data = r.get_json()
    assert data["received"] is True
    call = db.session.query(Call).one()
    assert call.matched_lead_id == lead.id
    assert call.caller_number == "+16043302671"
    events = {e.event_name for e in db.session.query(EventOutbox).all()}
    assert "CallAttributedConversion" in events


# --------------------------------------------------------- FINAL E2E gate ---
def test_final_full_platform_e2e(app, client, client_account, monkeypatch):
    """funnel booking → activation → portal login → class book → kiosk
    check-in → attendance → reporting + command-center numbers reconcile."""
    # 1. funnel: ad click + child booking
    client.get("/youth?utm_source=meta&utm_campaign=final&utm_content=final-A")
    instance = _first_instance(client_account)
    _book_child(client, instance)
    guardian = db.session.query(User).filter_by(email="sam.parent@example.com").one()
    booking = db.session.query(Booking).one()
    _vault_card(guardian)

    # 2. attend + activate + first invoice paid
    staff = app.test_client()
    staff.post("/ops/login", data={"email": "frontdesk@test.local", "password": "pw"})
    staff.post(f"/ops/bookings/{booking.id}/attendance", data={"action": "attended"})
    staff.post(f"/ops/bookings/{booking.id}/activate")
    sub = db.session.query(Subscription).one()
    sub.stripe_subscription_id = "sub_final"
    db.session.commit()
    _webhook(client, "invoice.paid", {
        "id": "in_final_1", "subscription": "sub_final",
        "amount_paid": 18900, "currency": "cad", "charge": "ch_final_1",
    })

    # 3. portal: set password via the welcome invite, then book next class
    welcome = db.session.query(Message).filter_by(template="membership_welcome").one()
    invite = re.search(r"/portal/set-password/[\w\-\.]+", welcome.body_preview).group(0)
    r = client.post(invite, data={"password": "newpassword1"}, follow_redirects=False)
    assert r.status_code == 302  # logged in

    next_inst = [
        o["instance"]
        for o in __import__(
            "app.services.scheduling", fromlist=["upcoming_instances"]
        ).upcoming_instances(client_account.id, segment_tag="youth")
        if o["instance"].class_type.key == "kids_7_10" and o["instance"].id != instance.id
    ]
    if not next_inst:  # only one generated occurrence — create the next week's
        from datetime import time as dtime
        from app.services.tzutil import local_to_utc, today_local

        d = instance.local_date + timedelta(days=7)
        ni = ClassInstance(
            client_account_id=client_account.id,
            class_type_id=instance.class_type_id,
            cohort_label="Group A",
            starts_at_utc=local_to_utc(d, dtime(11, 0)),
            local_date=d, local_time=dtime(11, 0), duration_min=45, capacity=12,
        )
        db.session.add(ni)
        db.session.commit()
        next_inst = [ni]
    child = booking.attendee
    r = client.post(
        "/portal/bookings",
        data={"instance_id": next_inst[0].id, "attendee_id": child.id},
        follow_redirects=True,
    )
    assert b"booked" in r.data.lower()
    member_booking = (
        db.session.query(Booking)
        .filter_by(attendee_id=child.id, class_instance_id=next_inst[0].id)
        .one()
    )
    assert member_booking.kind == "member"

    # 4. kiosk check-in for the member booking (move class to today)
    from datetime import time as dtime
    from app.services.tzutil import local_to_utc, today_local

    ni = next_inst[0]
    ni.local_date = today_local()
    ni.local_time = dtime(23, 57)
    ni.starts_at_utc = local_to_utc(today_local(), dtime(23, 57))
    db.session.commit()
    r = staff.post("/ops/kiosk/search", data={"q": "maya"})
    assert b"Maya" in r.data
    r = staff.post(f"/ops/kiosk/checkin/{member_booking.id}")
    assert b"Welcome back" in r.data  # member now, not first-timer
    db.session.refresh(member_booking)
    assert member_booking.status == BookingStatus.attended.value

    # 5. reporting + command-center numbers reconcile
    admin = _admin(app)
    r = admin.get("/ops/reports")
    assert r.status_code == 200
    payment = db.session.query(Payment).one()
    assert payment.agency_share_cents == round(18900 * client_account.commission_rate)
    assert db.session.query(Lead).one().status == "activated"
    assert sub.status == SubscriptionStatus.active.value
    # trial conversion shows 1 booked / 1 showed / 1 converted for Kids Boxing
    assert b"Kids Boxing" in r.data

    # CSV exports reconcile with the DB
    r = admin.get("/ops/export/payments.csv")
    assert b"in_final_1" in r.data
    assert str(payment.agency_share_cents).encode() in r.data


def test_retroactive_checkin_from_member_page(app, client, client_account):
    """Coaches often skip live attendance marking, so an unmarked trial
    silently no-shows and the guardian never gets the payment link. The
    member page can check them in after the fact, re-firing the whole
    post-class flow (activation email / auto-start)."""
    from datetime import timedelta

    from app.models import Message, utcnow
    from app.services.tzutil import today_local

    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    guardian_id = booking.attendee.user_id
    # The class happened yesterday and the automark flagged a no-show.
    booking.class_instance.starts_at_utc = utcnow() - timedelta(days=1)
    booking.class_instance.local_date = today_local() - timedelta(days=1)
    booking.status = BookingStatus.no_show.value
    db.session.commit()

    staff = _admin(app)
    r = staff.get(f"/ops/members/{guardian_id}")
    assert b"Mark attended" in r.data

    r = staff.post(
        f"/ops/bookings/{booking.id}/attendance",
        data={"action": "attended", "return": "member"},
        follow_redirects=True,
    )
    assert b"marked attended" in r.data  # flash, back on the member page
    db.session.refresh(booking)
    assert booking.status == BookingStatus.attended.value
    assert db.session.get(Lead, booking.lead_id).status == "attended"
    sent = (
        db.session.query(Message)
        .filter_by(template="post_class", channel="email")
        .count()
    )
    assert sent >= 1

    # "I never got it": the member page can re-send the activation email
    r = staff.get(f"/ops/members/{guardian_id}")
    assert b"Resend membership email" in r.data
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={
            "action": "resend_membership_email",
            "booking_id": str(booking.id),
        },
        follow_redirects=True,
    )
    assert b"re-sent" in r.data
    assert (
        db.session.query(Message)
        .filter_by(template="post_class", channel="email")
        .count()
        == sent + 1
    )
    # the staff resend also composes the SMS with the activation link,
    # as transactional (the guardian asked for it)
    sms = (
        db.session.query(Message)
        .filter_by(template="post_class", channel="sms")
        .order_by(Message.id.desc())
        .first()
    )
    assert sms is not None and "/activate/" in sms.body_preview
    assert sms.delivery_status != "suppressed_no_consent"


def test_first_charge_date_override(app, client, client_account):
    """Staff-agreed payday ("take it on the 21st"): the date is set on the
    trial booking from the member page; activation charges on that date and
    the pre-charge reminder states the date instead of "in 48 hours"."""
    from datetime import timedelta

    from app.models import PaymentMethodStatus
    from app.services import billing
    from app.services.tzutil import today_local

    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    guardian = booking.attendee.guardian
    payday = today_local() + timedelta(days=17)

    staff = _admin(app)
    r = staff.post(
        f"/ops/members/{guardian.id}",
        data={
            "action": "set_first_charge",
            "booking_id": str(booking.id),
            "first_charge_on": payday.isoformat(),
        },
        follow_redirects=True,
    )
    assert b"First charge set for" in r.data
    db.session.refresh(booking)
    assert booking.first_charge_on == payday

    # a past date is refused
    r = staff.post(
        f"/ops/members/{guardian.id}",
        data={
            "action": "set_first_charge",
            "booking_id": str(booking.id),
            "first_charge_on": (today_local() - timedelta(days=1)).isoformat(),
        },
        follow_redirects=True,
    )
    assert b"future date" in r.data

    db.session.add(
        StripeCustomer(
            user_id=guardian.id,
            payment_method_status=PaymentMethodStatus.vaulted.value,
        )
    )
    db.session.commit()
    with app.test_request_context():
        sub = billing.activate_subscription(
            booking.attendee,
            cohort_label=None,
            first_charge_on=booking.first_charge_on,
        )
    db.session.commit()
    assert sub.first_charge_at.date() == payday
    reminder = (
        db.session.query(Message)
        .filter_by(template="pre_charge_reminder", channel="email")
        .one()
    )
    assert payday.strftime("%B") in reminder.subject
    assert "hours" not in reminder.subject


def test_stop_trial_followups(app, client, client_account):
    """A family that bows out (injury, changed mind) gets an off switch:
    Stop follow-ups silences the nudge email and removes them from the
    Today call list; Resume undoes it."""
    from datetime import time as dtime, timedelta

    from app.models import ClassType
    from app.services.tzutil import local_to_utc, today_local
    from app.tasks.jobs import send_trial_followups

    kids = db.session.query(ClassType).filter_by(key="kids_7_10").one()
    past = today_local() - timedelta(days=app.config["TRIAL_FOLLOWUP_DAYS"])
    inst = ClassInstance(
        client_account_id=client_account.id, class_type_id=kids.id,
        starts_at_utc=local_to_utc(past, dtime(16, 0)),
        local_date=past, local_time=dtime(16, 0), duration_min=45, capacity=12,
    )
    db.session.add(inst)
    db.session.commit()
    other = _first_instance(client_account, "kids_7_10")
    _book_child(client, other)
    booking = db.session.query(Booking).one()
    booking.class_instance_id = inst.id
    booking.status = BookingStatus.attended.value
    db.session.commit()
    guardian_id = booking.attendee.user_id

    staff = _admin(app)
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={
            "action": "close_trial",
            "attendee_id": str(booking.attendee_id),
            "reason": "broken wrist",
        },
        follow_redirects=True,
    )
    assert b"Follow-ups stopped" in r.data
    assert b"broken wrist" in r.data  # reason chip on the member page

    # nudge suppressed, call list empty
    assert send_trial_followups.apply().get() == 0
    assert b"Trial follow-ups" not in staff.get("/ops/today").data

    # resume brings the machinery back
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={"action": "reopen_trial", "attendee_id": str(booking.attendee_id)},
        follow_redirects=True,
    )
    assert b"Follow-ups resumed" in r.data
    assert send_trial_followups.apply().get() == 1
    assert b"Trial follow-ups" in staff.get("/ops/today").data


def test_card_save_return_shows_success_and_next_step(
    app, client, client_account, monkeypatch
):
    """Stripe bounces back to the card page after a save; that landing must
    say the card saved and hand over the one remaining tap (start the
    membership) - not re-render a blank form (prod confusion 2026-09-08)."""
    from app.services import stripe_service
    from app.services.signed_links import SALT_UPDATE_CARD, make_token

    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    booking.status = BookingStatus.attended.value
    guardian = booking.attendee.guardian
    sc = StripeCustomer(user_id=guardian.id, stripe_customer_id="cus_test1")
    db.session.add(sc)
    db.session.commit()

    class FakeSI:
        status = "succeeded"
        customer = "cus_test1"
        payment_method = "pm_test1"

    class FakeStripe:
        class SetupIntent:
            @staticmethod
            def retrieve(_id):
                return FakeSI()

    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "stripe_client", lambda: FakeStripe)

    with app.test_request_context():
        tok = make_token(guardian.id, SALT_UPDATE_CARD)
    r = client.get(
        f"/portal/card/{tok}?setup_intent=seti_1&redirect_status=succeeded"
    )
    assert b"Your card is saved" in r.data
    assert b"/activate/" in r.data  # the onward tap
    db.session.refresh(sc)
    assert sc.payment_method_status == "vaulted"


def test_edit_attendee_name_and_birth_year(app, client, client_account):
    """Front desk can fix a child's name/birth year (browser autofill
    mangles these). First name is required; a bad birth year is ignored."""
    from app.models import AttendeeProfile

    instance = _first_instance(client_account)
    _book_child(client, instance)
    child = db.session.query(AttendeeProfile).filter_by(kind="child").one()
    guardian_id = child.user_id
    assert child.first_name == "Maya"

    staff = _admin(app)
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={
            "action": "edit_attendee",
            "attendee_id": str(child.id),
            "first_name": "Mia",
            "last_name": "Parent",
            "birth_year": "2016",
        },
        follow_redirects=True,
    )
    assert b"Details updated" in r.data
    db.session.refresh(child)
    assert child.first_name == "Mia"
    assert child.last_name == "Parent"
    assert child.birth_year == 2016

    # blank first name refused
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={
            "action": "edit_attendee",
            "attendee_id": str(child.id),
            "first_name": "  ",
        },
        follow_redirects=True,
    )
    assert b"first name is required" in r.data
    db.session.refresh(child)
    assert child.first_name == "Mia"  # unchanged

    # nonsense birth year ignored, name still saved
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={
            "action": "edit_attendee",
            "attendee_id": str(child.id),
            "first_name": "Mia",
            "birth_year": "3999",
        },
        follow_redirects=True,
    )
    db.session.refresh(child)
    assert child.birth_year == 2016


def test_ad_invite_flow_attributes_to_campaign(app, client, client_account):
    """Off-flow ad enquiries: staff invite by email; the signed link seeds
    campaign attribution server-side; a booking through it becomes a lead
    tagged meta / referral / <segment> / gym-referral (transparent it was a
    gym referral, not a pixel click) with no phantom lead created up front."""
    from app.models import Message

    staff = _admin(app)
    r = staff.post(
        "/ops/members/invite",
        data={
            "email": "Walkin.Parent@Example.com",
            "first_name": "Jordan",
            "segment": "kids",
        },
        follow_redirects=True,
    )
    assert b"Invite sent" in r.data
    invite = (
        db.session.query(Message).filter_by(template="ad_invite").one()
    )
    assert invite.recipient == "walkin.parent@example.com"
    # no lead conjured before they actually book
    assert db.session.query(Lead).count() == 0
    link = re.search(r"/invite/([\w.\-]+)", invite.body_preview).group(0)

    # The invited person clicks the link → attribution cookie seeded, then
    # books a class through the normal funnel.
    visitor = app.test_client()
    r = visitor.get(link)
    assert r.status_code == 302 and "/kids" in r.location
    instance = _first_instance(client_account, "kids_7_10")
    r = visitor.post("/book/youth", data={"instance_id": str(instance.id)})
    assert r.status_code == 302
    r = visitor.post(
        "/book/youth/details", data=_child_form(instance), follow_redirects=False
    )
    assert r.status_code == 302

    lead = db.session.query(Lead).one()
    assert lead.utm_source == "meta"
    assert lead.utm_medium == "referral"
    assert lead.utm_campaign == "kids"
    assert lead.utm_content == "gym-referral"

    # a tampered/garbage invite token 404s
    assert visitor.get("/invite/not-a-real-token").status_code == 404


def test_payment_health_check_flags_and_alerts(app, client, client_account, monkeypatch):
    """The daily self-audit flags a Stripe-charged invoice with no local
    Payment (the silent-webhook failure) and emails the ops mailbox; it
    stays silent when everything reconciles."""
    import json as _json

    from app.models import Payment, Subscription, SubscriptionStatus, Plan
    from app.services import stripe_service
    from app.tasks import jobs

    # A subscription that Stripe says was charged, but we recorded nothing.
    guardian, child = _make_member(client_account, email="audit@example.com")
    sub = db.session.query(Subscription).filter_by(user_id=guardian.id).one()
    sub.stripe_subscription_id = "sub_audit1"
    db.session.commit()

    class FakeInvoice:
        def __init__(self, d):
            self._d = d
        def __str__(self):
            return _json.dumps(self._d)

    class FakeList:
        def __init__(self, items):
            self._items = items
        def auto_paging_iter(self):
            return iter(self._items)

    paid = FakeInvoice({"id": "in_audit1", "amount_paid": 19845, "tax": 945})

    class FakeStripe:
        api_version = None
        class Invoice:
            @staticmethod
            def list(**kw):
                return FakeList([paid])

    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "stripe_client", lambda: FakeStripe)

    sent = []
    monkeypatch.setattr(
        jobs, "send_email",
        lambda *a, **k: sent.append((a[1], a[2])),  # (recipient, subject)
    )
    monkeypatch.setitem(app.config, "ADMIN_NOTIFY_EMAIL", "ops@box2fit.local")

    n = jobs.payment_health_check()
    assert n >= 1
    assert sent and "payment issue" in sent[0][1].lower()

    # Now record the payment — the audit goes quiet.
    db.session.add(
        Payment(
            client_account_id=client_account.id, user_id=guardian.id,
            subscription_id=sub.id, stripe_invoice_id="in_audit1",
            amount_cents=19845, tax_cents=945, currency="CAD", status="paid",
            agency_share_cents=4725,
        )
    )
    db.session.commit()
    sent.clear()
    assert jobs.payment_health_check() == 0
    assert sent == []


def test_rebook_no_show_into_next_slot(app, client, client_account):
    """A no-show can be rebooked into the next occurrence of the same
    weekly slot, with a fresh confirmation and original attribution kept."""
    from app.models import Message

    instance = _first_instance(client_account, "kids_7_10")
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    booking.status = BookingStatus.no_show.value
    db.session.commit()
    guardian_id = booking.attendee.user_id
    lead_id = booking.lead_id
    before = (
        db.session.query(Message)
        .filter_by(template="booking_confirmation", channel="email")
        .count()
    )

    staff = _admin(app)
    r = staff.get(f"/ops/members/{guardian_id}")
    assert b"Rebook" in r.data

    # Default rebook (no instance chosen) → next occurrence of the same slot
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={"action": "rebook", "booking_id": str(booking.id)},
        follow_redirects=True,
    )
    assert b"rebooked into" in r.data

    booked = (
        db.session.query(Booking)
        .filter_by(attendee_id=booking.attendee_id, status=BookingStatus.booked.value)
        .all()
    )
    assert len(booked) == 1
    new = booked[0]
    assert new.class_instance_id != instance.id  # a future instance
    assert new.class_instance.template_id == instance.template_id  # same slot
    assert new.lead_id == lead_id  # attribution preserved

    # Selectable rebook: staff picks a specific upcoming instance
    pick_id = new.class_instance_id  # the slot they were just booked into
    new.status = BookingStatus.cancelled.value  # free them up again
    db.session.commit()
    pick = db.session.get(ClassInstance, pick_id)
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={
            "action": "rebook",
            "booking_id": str(booking.id),
            "instance_id": str(pick.id),
        },
        follow_redirects=True,
    )
    assert b"rebooked into" in r.data
    assert (
        db.session.query(Booking)
        .filter_by(attendee_id=booking.attendee_id, class_instance_id=pick.id,
                   status=BookingStatus.booked.value)
        .count()
        == 1
    )
    after = (
        db.session.query(Message)
        .filter_by(template="booking_confirmation", channel="email")
        .count()
    )
    assert after == before + 2  # a fresh confirmation for each rebook


def test_reschedule_upcoming_booking_releases_old_seat(app, client, client_account):
    """A still-upcoming booked class can be rescheduled to another class:
    the member moves, the original seat is released, one fresh confirmation."""
    from app.services.scheduling import upcoming_instances

    instance = _first_instance(client_account, "kids_7_10")
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    assert booking.status == BookingStatus.booked.value  # upcoming, live
    guardian_id = booking.attendee.user_id

    # pick a different upcoming instance of the same type
    with app.test_request_context():
        occ = upcoming_instances(client_account.id, class_type_id=instance.class_type_id)
    target = next(o["instance"] for o in occ if o["instance"].id != instance.id)

    staff = _admin(app)
    r = staff.get(f"/ops/members/{guardian_id}")
    assert b"Reschedule" in r.data
    r = staff.post(
        f"/ops/members/{guardian_id}",
        data={
            "action": "rebook",
            "booking_id": str(booking.id),
            "instance_id": str(target.id),
        },
        follow_redirects=True,
    )
    assert b"rescheduled to" in r.data

    db.session.refresh(booking)
    assert booking.status == BookingStatus.cancelled.value  # old seat released
    moved = (
        db.session.query(Booking)
        .filter_by(attendee_id=booking.attendee_id, class_instance_id=target.id)
        .one()
    )
    assert moved.status == BookingStatus.booked.value
    # exactly one live booking for this attendee
    assert (
        db.session.query(Booking)
        .filter_by(attendee_id=booking.attendee_id, status=BookingStatus.booked.value)
        .count()
        == 1
    )


def test_payment_link_creates_billed_membership(app, client, client_account):
    """Send-payment-link makes a member + attributed lead + payment-setup
    link; following it with a card on file starts a recurring membership
    (tracked, commissionable) — no class booking involved."""
    from app.models import (
        AttendeeProfile,
        Lead,
        Message,
        PaymentMethodStatus,
        StripeCustomer,
        Subscription,
        User,
    )
    from app.services.signed_links import SALT_MEMBERSHIP_SETUP, read_payload_token

    staff = _admin(app)
    r = staff.get("/ops/members")
    assert b"Send payment link" in r.data

    r = staff.post(
        "/ops/members/payment-link",
        data={"name": "Casey Caller", "email": "casey@example.com",
              "phone": "", "segment": "beast"},
        follow_redirects=True,
    )
    assert b"Payment link sent" in r.data
    guardian = db.session.query(User).filter_by(email="casey@example.com").one()
    att = db.session.query(AttendeeProfile).filter_by(user_id=guardian.id).one()
    assert att.kind == "self"
    lead = db.session.query(Lead).filter_by(user_id=guardian.id).one()
    assert lead.utm_source == "meta" and lead.utm_medium == "phone"
    assert lead.utm_campaign == "beast" and lead.utm_content == "call-in"

    msg = db.session.query(Message).filter_by(template="payment_link").one()
    token = re.search(r"/membership/start/([\w.\-]+)", msg.body_preview).group(1)
    assert read_payload_token(token, SALT_MEMBERSHIP_SETUP)["aid"] == att.id

    # No subscription until a card is on file
    assert db.session.query(Subscription).filter_by(user_id=guardian.id).count() == 0

    # Simulate the member having saved a card (Stripe unconfigured in tests,
    # so activation creates the local subscription without live Stripe calls).
    db.session.add(
        StripeCustomer(
            user_id=guardian.id, stripe_customer_id="cus_pl",
            payment_method_status=PaymentMethodStatus.vaulted.value,
        )
    )
    db.session.commit()

    visitor = app.test_client()
    r = visitor.get(f"/membership/start/{token}", follow_redirects=True)
    assert b"all set" in r.data.lower()
    subs = db.session.query(Subscription).filter_by(user_id=guardian.id).all()
    assert len(subs) == 1 and subs[0].attendee_id == att.id
    assert subs[0].mrr_cents == 18900  # Gold plan, billed through us

    # Idempotent: revisiting doesn't double-subscribe
    visitor.get(f"/membership/start/{token}", follow_redirects=True)
    assert db.session.query(Subscription).filter_by(user_id=guardian.id).count() == 1


def test_payments_page_failed_then_paid_and_reconcile(app, client, client_account):
    """Failed charges are recorded (past_due + a 'failed' payment row); a
    retry that succeeds promotes the same row to paid with commission; the
    admin Payments page and its CSV show it for reconciliation."""
    from app.models import Payment, Subscription

    guardian, child = _make_member(client_account, email="pay@example.com")
    sub = db.session.query(Subscription).filter_by(user_id=guardian.id).one()
    sub.stripe_subscription_id = "sub_pay1"
    db.session.commit()

    # a failed invoice → past_due + a 'failed' payment row (no commission)
    _webhook(client, "invoice.payment_failed", {
        "id": "in_pay1", "subscription": "sub_pay1",
        "amount_due": 19845, "tax": 945,
    })
    p = db.session.query(Payment).filter_by(stripe_invoice_id="in_pay1").one()
    assert p.status == "failed" and p.amount_cents == 19845
    assert p.agency_share_cents == 0
    db.session.refresh(sub)
    assert sub.status == SubscriptionStatus.past_due.value

    # the retry succeeds → SAME row promoted to paid, commission booked
    _webhook(client, "invoice.paid", {
        "id": "in_pay1", "subscription": "sub_pay1",
        "amount_paid": 19845, "tax": 945, "charge": "ch_1",
    })
    assert db.session.query(Payment).filter_by(stripe_invoice_id="in_pay1").count() == 1
    db.session.refresh(p)
    assert p.status == "paid" and p.agency_share_cents == 4725

    # admin Payments page shows it; CSV exports for reconciliation
    staff = _admin(app)
    r = staff.get("/ops/payments")
    assert b"Payments" in r.data and b"pay@example.com" in r.data
    r = staff.get("/ops/payments?format=csv")
    assert b"your_25pct" in r.data and b"in_pay1" in r.data


def test_payment_link_from_payments_page_returns_there(app, client, client_account):
    """The payment-link tool on the Payments screen returns to Payments."""
    staff = _admin(app)
    r = staff.get("/ops/payments")
    assert b"Send a payment link" in r.data
    r = staff.post(
        "/ops/members/payment-link",
        data={"name": "Dana Dialer", "email": "dana@example.com",
              "phone": "", "segment": "", "return_to": "payments"},
        follow_redirects=True,
    )
    assert b"Payment link sent" in r.data
    # landed back on the Payments ledger, not the Members directory
    assert b"reconciling against Stripe" in r.data


def test_send_card_update_link_from_member_page(app, client, client_account):
    """A member phones the desk to change their card: one click on the member
    page emails (and texts) the same secure signed card page the dunning flow
    uses — no failed payment or password required, neutral wording."""
    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    guardian = db.session.get(User, booking.attendee.user_id)

    staff = _admin(app)
    r = staff.get(f"/ops/members/{guardian.id}")
    assert b"Send card update link" in r.data

    r = staff.post(
        f"/ops/members/{guardian.id}",
        data={"action": "send_card_link"},
        follow_redirects=True,
    )
    assert b"Card update link sent" in r.data
    email = db.session.query(Message).filter_by(template="card_update", channel="email").one()
    assert "/portal/card/" in email.body_preview
    assert "didn't go through" not in email.body_preview  # not a dunning
    token = re.search(r"/portal/card/([\w\-\.]+)", email.body_preview).group(1)
    r = client.get(f"/portal/card/{token}")  # link works without login
    assert r.status_code == 200
    if guardian.phone:
        sms = db.session.query(Message).filter_by(template="card_update", channel="sms").one()
        assert "/portal/card/" in sms.body_preview


def test_new_card_becomes_charging_card_and_retries_past_due(
    app, client, client_account, monkeypatch
):
    """A replacement card must be the card Stripe CHARGES, not just a row on
    our side: subscriptions are pinned to the card they were created with,
    so a member who updated their card was still being retried on the old
    one (Sep 2026). Saving a card now sets it as the customer default and on
    every live subscription, and pays a past-due invoice on it immediately."""
    from app.services import stripe_service
    from app.services.signed_links import SALT_UPDATE_CARD, make_token

    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    guardian = booking.attendee.guardian
    sc = StripeCustomer(
        user_id=guardian.id, stripe_customer_id="cus_t2",
        stripe_payment_method_id="pm_old",
    )
    db.session.add(sc)
    from app.models import Plan
    plan = db.session.query(Plan).filter_by(client_account_id=client_account.id).first()
    db.session.add(Subscription(
        client_account_id=client_account.id, user_id=guardian.id,
        attendee_id=booking.attendee_id, plan_id=plan.id,
        stripe_subscription_id="sub_t2", status=SubscriptionStatus.past_due.value,
        mrr_cents=18900,
    ))
    db.session.commit()

    calls = []

    class FakeSI:
        status = "succeeded"
        customer = "cus_t2"
        payment_method = "pm_new"

    class FakeStripe:
        class SetupIntent:
            @staticmethod
            def retrieve(_id):
                return FakeSI()

        class Customer:
            @staticmethod
            def modify(cus, **kw):
                calls.append(("customer", cus, kw))

        class Subscription:
            @staticmethod
            def modify(sid, **kw):
                calls.append(("sub", sid, kw))

        class Invoice:
            @staticmethod
            def list(**kw):
                class R:
                    data = [type("Inv", (), {"id": "in_open_1"})()]
                return R()

            @staticmethod
            def pay(inv_id, **kw):
                calls.append(("pay", inv_id, kw))
                return {"status": "paid"}

    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "stripe_client", lambda: FakeStripe)

    with app.test_request_context():
        tok = make_token(guardian.id, SALT_UPDATE_CARD)
    r = client.get(f"/portal/card/{tok}?setup_intent=seti_2&redirect_status=succeeded")
    assert r.status_code == 200
    db.session.refresh(sc)
    assert sc.stripe_payment_method_id == "pm_new"
    assert ("customer", "cus_t2", {"invoice_settings": {"default_payment_method": "pm_new"}}) in calls
    assert ("sub", "sub_t2", {"default_payment_method": "pm_new"}) in calls
    assert ("pay", "in_open_1", {"payment_method": "pm_new"}) in calls


def test_member_page_shows_card_on_file_live_from_stripe(
    app, client, client_account, monkeypatch
):
    """"Did my card go through?" is answerable on the member page: every
    card Stripe holds, which one it will charge, and a failed payment
    awaiting retry — live, not our cached status."""
    import json

    from app.models import Plan
    from app.services import stripe_service

    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    guardian = booking.attendee.guardian
    db.session.add(StripeCustomer(
        user_id=guardian.id, stripe_customer_id="cus_t3",
        stripe_payment_method_id="pm_new",
    ))
    plan = db.session.query(Plan).filter_by(client_account_id=client_account.id).first()
    db.session.add(Subscription(
        client_account_id=client_account.id, user_id=guardian.id,
        attendee_id=booking.attendee_id, plan_id=plan.id,
        stripe_subscription_id="sub_t3", status=SubscriptionStatus.past_due.value,
        mrr_cents=18900,
    ))
    db.session.commit()

    class J(dict):  # str() -> JSON, like a StripeObject
        def __str__(self):
            return json.dumps(self)

    class FakeStripe:
        class PaymentMethod:
            @staticmethod
            def list(**kw):
                return J(data=[
                    {"id": "pm_old", "created": 100, "card": {"brand": "mastercard", "last4": "6210", "exp_month": 4, "exp_year": 2030}},
                    {"id": "pm_new", "created": 200, "card": {"brand": "visa", "last4": "6118", "exp_month": 8, "exp_year": 2031}},
                ])

        class Customer:
            @staticmethod
            def retrieve(_id):
                return J(invoice_settings={"default_payment_method": "pm_new"})

        class Subscription:
            @staticmethod
            def retrieve(_id, **kw):
                return J(status="past_due", default_payment_method="pm_new", current_period_end=1792000000)

        class Invoice:
            @staticmethod
            def list(**kw):
                return J(data=[{"id": "in_open", "amount_due": 19845, "attempt_count": 1, "next_payment_attempt": 1790000000}])

    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "stripe_client", lambda: FakeStripe)

    r = _admin(app).get(f"/ops/members/{guardian.id}")
    html = r.data.decode()
    assert "Card on file" in html
    assert "6118" in html and "6210" in html
    # the chip sits on the new Visa, not the old Mastercard
    assert html.index("6118") < html.index("charges this card") < html.index("6210")
    assert "$198.45 payment failed" in html
    assert "Stripe retries it" in html


def test_end_membership_now_for_refund_case(app, client, client_account):
    """A goodwill/refund cancellation must end the membership immediately with
    no 30-day notice, so no further charge follows the refund. The default
    staff cancel keeps the terms' notice period."""
    from app.models import Plan
    from app.services import billing

    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    guardian = booking.attendee.guardian
    plan = db.session.query(Plan).filter_by(client_account_id=client_account.id).first()
    sub = Subscription(
        client_account_id=client_account.id, user_id=guardian.id,
        attendee_id=booking.attendee_id, plan_id=plan.id,
        status=SubscriptionStatus.active.value, mrr_cents=18900,
        activated_at=utcnow(),
    )
    db.session.add(sub); db.session.commit()

    staff = _admin(app)
    r = staff.post(f"/ops/members/{guardian.id}", data={"action": "cancel_sub_now", "sub_id": str(sub.id)}, follow_redirects=True)
    assert b"ended now" in r.data
    db.session.refresh(sub)
    assert sub.status == SubscriptionStatus.cancelled.value
    assert sub.cancelled_at is not None
    assert sub.cancel_requested_at is None  # no notice period recorded
    assert sub.cancel_reason == "goodwill"

    # default path on another activated sub: notice, not immediate
    sub2 = Subscription(
        client_account_id=client_account.id, user_id=guardian.id,
        attendee_id=booking.attendee_id, plan_id=plan.id,
        status=SubscriptionStatus.active.value, mrr_cents=18900, activated_at=utcnow(),
    )
    db.session.add(sub2); db.session.commit()
    billing.cancel_subscription(sub2, reason="staff_initiated")
    assert sub2.status == SubscriptionStatus.active.value
    assert sub2.cancel_requested_at is not None and sub2.cancel_effective_at is not None


def test_one_off_charge_link_and_payment(app, client, client_account):
    """Punch card: staff type an amount, the customer gets a signed pay link
    (GST added and shown), Stripe's checkout.session.completed records the
    payment with commission and emails the staff alert list. Idempotent."""
    import json as _json

    from app.models import Message, OneOffCharge, User

    staff = _admin(app)
    r = staff.get("/ops/payments")
    assert b"Charge a one-off amount" in r.data
    r = staff.post(
        "/ops/payments/one-off",
        data={"name": "Pat Punch", "email": "pat@example.com", "phone": "",
              "description": "10-class punch card", "amount": "150"},
        follow_redirects=True,
    )
    assert b"Payment link sent to pat@example.com" in r.data
    charge = db.session.query(OneOffCharge).one()
    assert (charge.amount_cents, charge.tax_cents, charge.total_cents, charge.status) == (15000, 750, 15750, "pending")
    guardian = db.session.query(User).filter_by(email="pat@example.com").one()
    link_msg = db.session.query(Message).filter_by(template="one_off_link", channel="email").one()
    token = re.search(r"/pay/([\w\-\.]+)", link_msg.body_preview).group(1)

    # public page shows the breakdown, no login
    r = client.get(f"/pay/{token}")
    assert r.status_code == 200 and b"157.50" in r.data and b"10-class punch card" in r.data
    # pending link is listed on the Payments page
    r = staff.get("/ops/payments")
    assert b"pending" in r.data and b"Pat Punch" in r.data

    # Stripe tells us it was paid
    event = {"type": "checkout.session.completed", "data": {"object": {
        "id": "cs_test_1", "payment_status": "paid", "payment_intent": "pi_test_1",
        "metadata": {"one_off_charge_id": str(charge.id)},
    }}}
    r = client.post("/api/v1/webhooks/stripe", data=_json.dumps(event), content_type="application/json")
    assert r.status_code == 200
    db.session.refresh(charge)
    assert charge.status == "paid" and charge.payment_id
    pay = db.session.query(Payment).filter_by(user_id=guardian.id).one()
    assert pay.status == "paid" and pay.amount_cents == 15750 and pay.tax_cents == 750
    assert pay.agency_share_cents == round(15000 * 0.25)  # commission on pre-tax
    assert pay.note.startswith("one-off")
    assert db.session.query(Message).filter_by(template="one_off_paid_admin", recipient="staff-alerts@test.local").count() == 1
    assert db.session.query(Message).filter_by(template="one_off_receipt", recipient="pat@example.com").count() == 1

    # redelivery changes nothing
    client.post("/api/v1/webhooks/stripe", data=_json.dumps(event), content_type="application/json")
    assert db.session.query(Payment).filter_by(user_id=guardian.id).count() == 1
    assert db.session.query(Message).filter_by(template="one_off_paid_admin").count() == 1

    # the link now shows paid, and the ledger has the row
    r = client.get(f"/pay/{token}")
    assert b"Paid. Thank you" in r.data
    r = staff.get("/ops/payments")
    assert b"one-off: 10-class punch card" in r.data


def test_suggest_another_time_is_recorded_and_reported(app, client, client_account):
    """Landing pages ask "Time doesn't work? Tell us when you could train";
    the answer is stored with the ad that brought the visitor and summarised
    on the Marketing page, so we can see if the schedule is the blocker."""
    from app.models import TimeSuggestion

    r = client.get("/challenge?v=g4&utm_source=meta&utm_campaign=guided&utm_content=guided-g4")
    assert r.status_code == 200 and b"Tell us when you could train" in r.data
    r = client.post(
        "/suggest-time",
        data={"program": "guided-boxing", "times": ["morning", "evening"], "other": "7:30 after nights",
              "name": "Nia", "contact": "nia@example.com"},
        follow_redirects=True,
    )
    assert b"Thank you, noted" in r.data
    s = db.session.query(TimeSuggestion).one()
    assert s.program == "guided-boxing" and s.times == "morning,evening" and s.other == "7:30 after nights"
    assert s.utm_campaign == "guided" and s.utm_content == "guided-g4"

    # nothing picked: asked again, nothing stored; honeypot: silently dropped
    r = client.post("/suggest-time", data={"program": "bootcamp"}, follow_redirects=True)
    assert b"Pick at least one time" in r.data
    client.post("/suggest-time", data={"program": "bootcamp", "times": ["late"], "website": "spam"})
    assert db.session.query(TimeSuggestion).count() == 1

    r = _admin(app).get("/ops/marketing")
    assert b"Times people asked for" in r.data and b"Morning (7 to 9)" in r.data and b"7:30 after nights" in r.data


def test_five_week_challenge_signup_payment_reminder_and_cancel(app, client, client_account):
    """The 5-Week Guided Boxing Challenge: landing page with spots left, a
    sign-up that captures the waiver, a first payment that sends the
    challenge welcome + staff alert (not the membership welcome), a renewal
    reminder before the membership continues, and a cancel-before-renewal
    that stops the renewal without a notice period."""
    import json as _json
    from datetime import timedelta

    from app.models import Lead, Message, User, WaiverSignature
    from app.services import challenge as ch
    from app.services.signed_links import SALT_CANCEL_BEFORE_CHARGE, make_token
    from app.tasks.jobs import send_challenge_renewal_reminders

    r = client.get("/challenge?utm_source=meta&utm_campaign=guided&utm_content=guided-g1")
    assert r.status_code == 200
    assert b"5-Week Guided Boxing Challenge" in r.data and b"12 spots" in r.data
    assert b"spots left" not in r.data  # count hidden until 3 spots are taken
    assert b"Tell us when you could train" in r.data and b"261.45" in r.data

    base = {"name": "Sam Starter", "email": "sam@example.com", "phone": "604-330-2671",
            "goal": "finish a full class", "notes": "left knee"}
    r = client.post("/challenge/join", data=base)
    assert b"tick the box" in r.data and db.session.query(Subscription).count() == 0

    r = client.post("/challenge/join", data={**base, "waiver_agree": "1", "signature": "Sam Starter"})
    assert b"You're in, Sam" in r.data
    g = db.session.query(User).filter_by(email="sam@example.com").one()
    sub = db.session.query(Subscription).one()
    assert sub.challenge_key == ch.CHALLENGE["key"] and sub.status == "pending"
    assert sub.first_charge_at == ch.renew_at_utc()
    assert db.session.query(WaiverSignature).filter_by(signed_by_user_id=g.id).count() == 1
    lead = db.session.query(Lead).filter_by(user_id=g.id).one()
    assert lead.segment == "guided" and lead.utm_content == "guided-g1"

    # Stripe: the first invoice ($249 + GST) is paid
    sub.stripe_subscription_id = "sub_ch_1"
    db.session.commit()
    event = {"type": "invoice.paid", "data": {"object": {
        "id": "in_ch_1", "subscription": "sub_ch_1", "amount_paid": 26145, "tax": 1245,
        "currency": "cad", "charge": "ch_ch_1"}}}
    client.post("/api/v1/webhooks/stripe", data=_json.dumps(event), content_type="application/json")
    db.session.refresh(sub)
    assert sub.status == "active"
    pay = db.session.query(Payment).filter_by(user_id=g.id).one()
    assert pay.amount_cents == 26145 and pay.agency_share_cents == round(24900 * 0.25)
    assert db.session.query(Message).filter_by(template="challenge_welcome", channel="email").count() == 1
    assert db.session.query(Message).filter_by(template="challenge_admin", recipient="staff-alerts@test.local").count() == 1
    assert db.session.query(Message).filter_by(template="membership_welcome").count() == 0
    assert ch.spots_left(client_account.id) == 11
    assert b"1 <span" in _admin(app).get("/ops/marketing").data  # "1 of 12 spots taken"
    assert b"spots left" not in client.get("/challenge").data  # 1 taken: still hidden
    from unittest import mock
    with mock.patch.object(ch, "spots_left", return_value=9):  # 3 taken: shown
        assert b"9 of 12 spots left" in client.get("/challenge").data
        assert b"9 of 12 spots left" in client.get("/challenge/join").data

    # renewal reminder: only inside the notice window, and only once
    sub.first_charge_at = utcnow() + timedelta(days=10)
    db.session.commit()
    assert send_challenge_renewal_reminders.apply().get() == 0
    sub.first_charge_at = utcnow() + timedelta(hours=48)
    db.session.commit()
    assert send_challenge_renewal_reminders.apply().get() == 1
    assert send_challenge_renewal_reminders.apply().get() == 0
    reminder = db.session.query(Message).filter_by(template="pre_charge_reminder", channel="email").one()
    assert "cancel-membership" in reminder.body_preview

    # one-click cancel before the renewal: no notice period, renewal stopped
    with app.test_request_context():
        tok = make_token(sub.id, SALT_CANCEL_BEFORE_CHARGE)
    r = client.get(f"/cancel-membership/{tok}")
    assert b"won't renew" in r.data
    db.session.refresh(sub)
    assert sub.status == "active" and sub.cancel_effective_at == sub.first_charge_at
    assert send_challenge_renewal_reminders.apply().get() == 0


def test_free_week_and_she_hits_intro_pass(app, client, client_account):
    """Adults and kids get a free WEEK (any classes within 7 days of the first
    trial class); She Hits sells a paid 2-week intro that grants a class pass;
    members are sent to the portal. /beast redirects to the challenge."""
    from datetime import timedelta

    from app.models import AttendeeProfile, ClassInstance, Message, User
    from app.services import booking_flow

    assert client.get("/beast").status_code == 302
    # Bootcamp and Technical live on as Guided Boxing (5 PM / 6 PM), one page
    r = client.get("/bootcamp?v=g7")
    assert r.status_code == 301 and r.headers["Location"].endswith("/guided-boxing?v=g7")
    assert client.get("/book/technical").status_code == 301
    r = client.get("/guided-boxing")
    assert r.status_code == 302 and "/challenge" in r.headers["Location"]
    r = client.get("/challenge")
    assert b"5 PM" not in r.data and b"6 PM" not in r.data and b"free week" not in r.data
    r = client.get("/kids")
    assert b"Book their free week" in r.data
    r = client.get("/shehits")
    # call-first since 2026-10-26: the button opens the short form
    assert b"9 AM" in r.data and b'href="/start/shehits">Save my spot' in r.data and b"try one class first" in r.data

    # free week rule
    instance = _first_instance(client_account)
    _book_child(client, instance)
    booking = db.session.query(Booking).one()
    att = booking.attendee
    others = (
        db.session.query(ClassInstance)
        .filter(ClassInstance.client_account_id == client_account.id, ClassInstance.id != instance.id)
        .order_by(ClassInstance.starts_at_utc).limit(2).all()
    )
    within, later = others
    within.local_date = instance.local_date + timedelta(days=3)
    later.local_date = instance.local_date + timedelta(days=9)
    db.session.commit()
    assert booking_flow.trial_window_error(att, within) is None
    assert "free week ran" in booking_flow.trial_window_error(att, later)

    # She Hits paid intro -> subscription that renews on day 15 + a 14-day pass
    r = client.get("/shehits/start")
    assert r.status_code == 200 and b"94.50" in r.data and b"From day 15" in r.data and b"six quick questions" in r.data
    r = client.post("/shehits/start", data={"name": "Ana Intro", "email": "ana@example.com", "phone": "604-330-2671",
                                            "waiver_agree": "1", "signature": "Ana Intro"},
                    follow_redirects=True)
    assert b"You're in" in r.data
    g = db.session.query(User).filter_by(email="ana@example.com").one()
    a = db.session.query(AttendeeProfile).filter_by(user_id=g.id).one()
    sub = db.session.query(Subscription).filter_by(user_id=g.id).one()
    assert sub.challenge_key == "shehits-intro" and sub.status == "pending" and sub.first_charge_at is not None
    assert a.pass_segment == "shehits" and a.pass_until is not None
    # Stripe pays the first invoice ($94.50 + GST) -> welcome + staff alert, no membership welcome
    import json as _json
    sub.stripe_subscription_id = "sub_sh_1"
    db.session.commit()
    client.post("/api/v1/webhooks/stripe", content_type="application/json", data=_json.dumps({"type": "invoice.paid", "data": {"object": {
        "id": "in_sh_1", "subscription": "sub_sh_1", "amount_paid": 9923, "tax": 473, "currency": "cad", "charge": "ch_sh_1"}}}))
    db.session.refresh(sub)
    assert sub.status == "active"
    assert db.session.query(Message).filter_by(template="shehits_admin").count() == 1
    assert db.session.query(Message).filter_by(template="membership_welcome").count() == 0
    # the welcome email carries the Guided Start link; answering it lands on the attendee and the member page
    welcome = db.session.query(Message).filter_by(template="shehits_welcome", channel="email").one()
    tok = re.search(r"/guided/([\w\-\.]+)", welcome.body_preview).group(1)
    assert b"What do you want out of this?" in client.get(f"/guided/{tok}").data
    r = client.post(f"/guided/{tok}", data={"g_goals": ["stress"], "g_level": "none", "g_before": ["watched"], "g_notes": "left knee"})
    assert b"Thank you, Ana" in r.data
    db.session.refresh(a)
    assert a.health_json["guided"]["before"] == ["watched"] and "watched" in _admin(app).get(f"/ops/members/{g.id}").data.decode()
    sh = (
        db.session.query(ClassInstance).join(ClassInstance.class_type)
        .filter(ClassInstance.client_account_id == client_account.id)
        .all()
    )
    sh_inst = next((i for i in sh if getattr(i.class_type, "segment_tag", None) == "shehits" and i.local_date <= a.pass_until), None)
    if sh_inst is not None:
        assert booking_flow.trial_window_error(a, sh_inst) is None
    # the class picker carries the time suggestion
    r = client.get("/book/shehits")
    assert b"None of these times work?" in r.data


def test_marketing_page_reads_october_campaigns(app, client, client_account, tmp_path, monkeypatch):
    """October 2026 links (utm_campaign=families|guided|shehits,
    utm_content=<campaign>-<ad>) show per ad as F1 / A4 / S1, leads are
    credited to them, and a paid Challenge sign-up counts as Paid."""
    from app.models import AttendeeProfile, Lead, User
    from app.services import challenge as ch
    from app.services.marketing_report import ad_label, db_funnel, traffic_funnel

    assert ad_label("families-f1") == "F1"
    assert ad_label("guided-g4") == "A4"
    assert ad_label("shehits-s2") == "S2"
    assert ad_label(None, "c1") == "c1"
    assert ad_label("gym-referral") == "gym-referral"

    ua = "Mozilla/5.0 (iPhone)"
    log = tmp_path / "access.log"
    log.write_text(
        f'9.9.9.9 - - [17/Oct/2026:10:00:00 -0700] "GET /kids?v=f2&utm_source=meta&utm_campaign=families&utm_content=families-f2 HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'9.9.9.9 - - [17/Oct/2026:10:01:00 -0700] "GET /book/kids HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'9.9.9.9 - - [17/Oct/2026:10:02:00 -0700] "GET /book/kids/details HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'8.8.4.4 - - [17/Oct/2026:11:00:00 -0700] "GET /youth?v=f5&utm_source=meta&utm_campaign=families&utm_content=families-f5 HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'7.7.7.7 - - [17/Oct/2026:11:00:00 -0700] "GET /guided-boxing?v=g7&utm_source=meta&utm_campaign=guided&utm_content=guided-g7 HTTP/1.1" 302 1 "-" "{ua}"\n'
        f'7.7.7.7 - - [17/Oct/2026:11:00:01 -0700] "GET /challenge?v=g7&utm_source=meta&utm_campaign=guided&utm_content=guided-g7 HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'7.7.7.7 - - [17/Oct/2026:11:01:00 -0700] "GET /challenge/join HTTP/1.1" 200 1 "-" "{ua}"\n'
        f'7.7.7.7 - - [17/Oct/2026:11:02:00 -0700] "POST /challenge/join HTTP/1.1" 303 1 "-" "{ua}"\n'
    )
    monkeypatch.setenv("NGINX_ACCESS_LOG", str(log))

    fam = traffic_funnel("families")
    assert fam["totals"] == {"visitors": 2, "landings": 2, "picker": 1, "details": 1}
    assert fam["per_ad"]["F2"]["details"] == 1 and fam["per_ad"]["F5"]["visitors"] == 1
    gb = traffic_funnel("guided")
    assert gb["totals"]["visitors"] == 1 and gb["per_ad"]["A7"]["details"] == 1

    # a Families lead and a paid Challenge lead
    cid = client_account.id
    db.session.add(Lead(client_account_id=cid, name="Cat", email="cat@x.test", phone="", segment="kids",
                        status="booked", utm_source="meta", utm_campaign="families", utm_content="families-f2"))
    u = User(email="gb@x.test", name="Gee Bee", client_account_id=cid)
    db.session.add(u)
    db.session.flush()
    att = AttendeeProfile(client_account_id=cid, user_id=u.id, kind="adult", first_name="Gee")
    db.session.add(att)
    db.session.add(Lead(client_account_id=cid, user_id=u.id, name="Gee Bee", email="gb@x.test", phone="",
                        segment="guided", status="new", utm_source="meta", utm_campaign="guided",
                        utm_content="guided-g4"))
    db.session.flush()
    ch._local_sub(att, None)
    db.session.commit()

    f = db_funnel(cid, "families")
    assert f["per_ad"]["F2"]["booked"] == 1 and f["recent"][0]["ad"] == "F2"
    g = db_funnel(cid, "guided")
    assert g["totals"]["paid"] == 1 and g["per_ad"]["A4"]["paid"] == 1

    staff = _admin(app)
    r = staff.get("/ops/marketing")
    assert r.status_code == 200 and b"Families" in r.data and b"F2" in r.data
    r = staff.get("/ops/marketing?c=guided")
    assert b"Paid" in r.data and b"A4" in r.data and b"Gee Bee" in r.data


def test_payments_already_paid_comes_off_owed(app, client, client_account):
    """Owner 2026-11-04: record what the gym has already paid us; it is
    taken off the commission earned to show what is still owed."""
    from app.models import Payment

    guardian, _child = _make_member(client_account, email="owed@example.com")
    db.session.add(Payment(
        client_account_id=client_account.id, user_id=guardian.id,
        stripe_invoice_id="in_owed1", amount_cents=19845, tax_cents=945,
        status="paid", agency_share_cents=4725,
    ))
    db.session.commit()
    staff = _admin(app)
    r = staff.get("/ops/payments")
    assert b"Still owed to you" in r.data and b"$47.25" in r.data

    r = staff.post("/ops/payments/received",
                   data={"amount": "20.00", "paid_on": "2026-11-01", "note": "e-Transfer"},
                   follow_redirects=True)
    assert b"Recorded $20.00" in r.data
    assert b"$27.25" in r.data and b"e-Transfer" in r.data

    from app.models import CommissionPayout
    row = db.session.query(CommissionPayout).one()
    staff.post(f"/ops/payments/received/{row.id}/delete", follow_redirects=True)
    r = staff.get("/ops/payments")
    assert db.session.query(CommissionPayout).count() == 0
    assert b"Already paid to you" in r.data


def test_member_sections_rules():
    """Owner 2026-11-04: Paying / Working on / Lapsed, 30 days to lapse."""
    from datetime import date, datetime
    from app.services.member_sections import classify

    today = date(2026, 11, 4)
    base = dict(paying=False, marked_lapsed_at=None, keep_until=None, upcoming=None,
                closed=False, cancelled=False, last_signal=None, today=today)
    assert classify(**base, last_activity=today - timedelta(days=30)) == "working"
    assert classify(**base, last_activity=today - timedelta(days=31)) == "lapsed"
    old = today - timedelta(days=90)
    assert classify(**{**base, "paying": True}, last_activity=old) == "paying"
    assert classify(**{**base, "upcoming": today}, last_activity=old) == "working"
    assert classify(**{**base, "keep_until": today}, last_activity=old) == "working"
    assert classify(**{**base, "closed": True}, last_activity=today) == "lapsed"
    assert classify(**{**base, "cancelled": True}, last_activity=today) == "lapsed"
    # A manual lapse holds until something new happens after it.
    marked = datetime(2026, 11, 1)
    assert classify(**{**base, "marked_lapsed_at": marked,
                       "last_signal": datetime(2026, 10, 30)}, last_activity=today) == "lapsed"
    assert classify(**{**base, "marked_lapsed_at": marked,
                       "last_signal": datetime(2026, 11, 2)}, last_activity=today) == "working"


def test_members_page_sections_search_and_overrides(app, client, client_account):
    from datetime import datetime

    _make_member(client_account, email="newbie@example.com")
    old = User(client_account_id=client_account.id, email="oldie@example.com", name="Olive Oldie",
               role=Role.member.value, created_at=datetime.utcnow() - timedelta(days=60))
    db.session.add(old)
    db.session.commit()
    staff = _admin(app)

    working = staff.get("/ops/members?show=working").data
    lapsed = staff.get("/ops/members?show=lapsed").data
    assert b"oldie@example.com" not in working and b"oldie@example.com" in lapsed
    assert b"first-timer" not in working
    # search crosses sections
    assert b"oldie@example.com" in staff.get("/ops/members?q=olive").data

    # keep working brings them back; mark lapsed sends them away again
    staff.post(f"/ops/members/{old.id}/section/keep", data={"show": "lapsed"})
    assert b"oldie@example.com" in staff.get("/ops/members?show=working").data
    staff.post(f"/ops/members/{old.id}/section/lapse", data={"show": "working"})
    assert b"oldie@example.com" in staff.get("/ops/members?show=lapsed").data
    assert staff.post("/ops/members/999999/section/keep").status_code == 404


def test_tidied_duplicate_does_not_lapse_and_awaiting_payment_tracks_email(
    app, client, client_account, monkeypatch
):
    """Judy's case: a duplicate marked not interested must not lapse someone
    with an open Call list row. Once a payment email goes out they wait in
    Awaiting payment, with opens and clicks from the provider's log."""
    from datetime import date

    from app.models import Enquiry, Message

    u = User(client_account_id=client_account.id, email="judy@example.com", name="Judy Example",
             role=Role.member.value)
    db.session.add(u)
    db.session.flush()
    for status, booked in (("agreed", date(2026, 11, 3)), ("not_interested", None)):
        db.session.add(Enquiry(
            client_account_id=client_account.id, offer="challenge", first_name="Judy",
            last_name="Example", phone="6045550111", email="judy@example.com",
            status=status, user_id=u.id, booked_for=booked,
        ))
    db.session.commit()
    staff = _admin(app)
    assert b"judy@example.com" in staff.get("/ops/members?show=working").data
    assert b"judy@example.com" not in staff.get("/ops/members?show=lapsed").data

    # The Call list logs its email with no user; the address still links it.
    sent = utcnow() - timedelta(hours=1)
    db.session.add(Message(
        client_account_id=client_account.id, user_id=None, channel="email",
        template="enquiry_card_link", recipient="Judy@example.com",
        subject="Box2Fit: add your card to keep your spot",
        sent_at=sent, delivery_status="sent",
    ))
    db.session.commit()

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            when = (sent + timedelta(minutes=10)).isoformat() + "Z"
            subject = "Box2Fit: add your card to keep your spot"
            return {"events": [
                {"event": "delivered", "email": "judy@example.com", "subject": subject, "date": when},
                {"event": "clicks", "email": "judy@example.com", "subject": subject, "date": when},
                {"event": "clicks", "email": "other@example.com", "subject": subject, "date": when},
            ]}

    monkeypatch.setitem(app.config, "BREVO_API_KEY", "test-key")
    monkeypatch.setattr("requests.get", lambda *a, **k: Resp())
    page = staff.get("/ops/members?show=awaiting").data
    assert b"judy@example.com" in page and b"Clicked" in page
    assert b"judy@example.com" not in staff.get("/ops/members?show=working").data

    # Marking them lapsed clears the tab; a new payment email brings them back.
    staff.post(f"/ops/members/{u.id}/section/lapse", data={"show": "awaiting"})
    assert b"judy@example.com" not in staff.get("/ops/members?show=awaiting").data
    assert b"judy@example.com" in staff.get("/ops/members?show=lapsed").data


def test_email_status_furthest_step():
    from datetime import datetime
    from types import SimpleNamespace as N

    from app.services.email_tracking import email_status

    def m(**k):
        base = dict(sent_at=datetime(2026, 11, 1), delivered_at=None, opened_at=None,
                    clicked_at=None, failed_at=None)
        return N(**{**base, **k})

    assert email_status([m()])[0] == "Sent"
    assert email_status([m(delivered_at=datetime(2026, 11, 1))])[0] == "Delivered, not opened"
    assert email_status([m(failed_at=datetime(2026, 11, 1))])[0] == "Not delivered"
    assert email_status([m(opened_at=datetime(2026, 11, 1))])[0] == "Opened"
    assert email_status([m(clicked_at=datetime(2026, 11, 1)), m(sent_at=datetime(2026, 11, 3))])[0] == "Clicked"


def test_row_payment_link_sends_the_right_link_and_moves_to_awaiting(
    app, client, client_account, monkeypatch
):
    """Each row's button: membership link with no history, moving them to
    Awaiting payment. Nothing starts, and no ad lead is invented for them."""
    from app.models import Lead, Message, Subscription

    u = User(client_account_id=client_account.id, email="row@example.com", name="Rowan Row",
             role=Role.member.value)
    db.session.add(u)
    db.session.commit()
    monkeypatch.setitem(app.config, "BREVO_API_KEY", "test-key")
    monkeypatch.setattr("app.services.messaging._send_via_brevo_api", lambda *a, **k: None)
    monkeypatch.setattr("requests.get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no network")))
    staff = _admin(app)

    page = staff.get("/ops/members?show=working").data
    assert b"Send payment link" in page

    r = staff.post(f"/ops/members/{u.id}/send-payment-link", data={"show": "working"},
                   follow_redirects=True)
    assert b"Payment link sent to row@example.com" in r.data
    msg = db.session.query(Message).filter_by(recipient="row@example.com").one()
    assert msg.template == "payment_link"
    assert db.session.query(Subscription).filter_by(user_id=u.id).count() == 0
    assert db.session.query(Lead).filter_by(user_id=u.id).count() == 0

    page = staff.get("/ops/members?show=awaiting").data
    assert b"row@example.com" in page and b"Resend payment link" in page

    # A failed send says so.
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr("app.services.messaging._send_via_brevo_api", boom)
    r = staff.post(f"/ops/members/{u.id}/send-payment-link", follow_redirects=True)
    assert b"failed to send" in r.data
    assert staff.post("/ops/members/999999/send-payment-link").status_code == 404


def test_row_rebook_tool(app, client, client_account, monkeypatch):
    """Owner 2026-11-04: Rebook on each row books or moves someone, keeps the
    Call list in step, and saves what they said as a staff note."""
    from datetime import date

    from app.models import Enquiry, MemberNote

    instance = _first_instance(client_account)
    _book_child(client, instance)
    guardian = db.session.query(User).filter_by(email="sam.parent@example.com").one()
    first = db.session.query(Booking).filter_by(class_instance_id=instance.id).one()
    first.status = BookingStatus.no_show.value
    later = (
        db.session.query(ClassInstance)
        .filter(ClassInstance.id != instance.id, ClassInstance.class_type_id == instance.class_type_id,
                ClassInstance.starts_at_utc > instance.starts_at_utc)
        .order_by(ClassInstance.starts_at_utc).first()
    )
    db.session.add(Enquiry(
        client_account_id=client_account.id, offer="kids", first_name="Sam", last_name="Parent",
        phone="6045550112", email="sam.parent@example.com", status="no_answer", user_id=guardian.id,
    ))
    db.session.commit()
    staff = _admin(app)

    page = staff.get("/ops/members?show=working").data
    assert b"No-show" in page and b"Rebook" in page and b"class-options" in page
    assert f'<option value="{later.id}"'.encode() in page  # the dropdown lists real classes

    # Nothing entered: told so, nothing changes.
    r = staff.post(f"/ops/members/{guardian.id}/rebook", data={}, follow_redirects=True)
    assert b"Pick a class or a date" in r.data

    # Note on its own.
    r = staff.post(f"/ops/members/{guardian.id}/rebook", data={"note": "Sick, try next week"},
                   follow_redirects=True)
    assert b"No class was changed" in r.data
    assert db.session.query(MemberNote).filter_by(user_id=guardian.id).one().body == "Sick, try next week"

    # Into a class, without an email.
    r = staff.post(f"/ops/members/{guardian.id}/rebook",
                   data={"instance_id": later.id, "attendee_id": first.attendee_id},
                   follow_redirects=True)
    assert b"booked into" in r.data and b"No email sent" in r.data
    new = db.session.query(Booking).filter_by(class_instance_id=later.id).one()
    assert new.status == BookingStatus.booked.value and new.attendee_id == first.attendee_id
    enq = db.session.query(Enquiry).filter_by(user_id=guardian.id).one()
    assert enq.booked_for == later.local_date and enq.status == "agreed"

    # The same class again is refused.
    r = staff.post(f"/ops/members/{guardian.id}/rebook",
                   data={"instance_id": later.id, "attendee_id": first.attendee_id},
                   follow_redirects=True)
    assert b"already booked" in r.data

    # Moving releases the old seat.
    third = ClassInstance(
        client_account_id=client_account.id, class_type_id=later.class_type_id,
        starts_at_utc=later.starts_at_utc + timedelta(days=7),
        local_date=later.local_date + timedelta(days=7), local_time=later.local_time,
        duration_min=later.duration_min, capacity=later.capacity,
    )
    db.session.add(third)
    db.session.commit()
    r = staff.post(f"/ops/members/{guardian.id}/rebook",
                   data={"instance_id": third.id, "attendee_id": first.attendee_id,
                         "replace_booking_id": new.id, "notify": "1"},
                   follow_redirects=True)
    assert b"moved to" in r.data and b"Confirmation sent" in r.data
    db.session.refresh(new)
    assert new.status == BookingStatus.cancelled.value

    # A date only updates the Call list; past dates are refused.
    r = staff.post(f"/ops/members/{guardian.id}/rebook", data={"date_only": "2020-01-01"},
                   follow_redirects=True)
    assert b"today or a later date" in r.data
    assert staff.post("/ops/members/999999/rebook", data={"note": "x"}).status_code == 404


def test_unsubscribe_stops_marketing_but_not_service_email(app, client, client_account, monkeypatch):
    from app.models import Message
    from app.services.messaging import send_email
    from app.services.unsubscribe import unsubscribe_url

    u = User(client_account_id=client_account.id, email="unsub@example.com", name="Una Sub",
             role=Role.member.value, consent_email=True)
    db.session.add(u)
    db.session.commit()
    with app.test_request_context():
        link = unsubscribe_url(u)
        test_link = unsubscribe_url(None)
    path = link.split("//", 1)[1].split("/", 1)[1]

    # Opening the link changes nothing (mail scanners open links).
    r = client.get("/" + path)
    assert b"Unsubscribe from Box2Fit emails?" in r.data
    assert db.session.get(User, u.id).unsubscribed_at is None

    # The button works with no session or CSRF token.
    plain = app.test_client()
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        r = plain.post("/" + path)
    finally:
        app.config["WTF_CSRF_ENABLED"] = False
    assert r.status_code == 200 and b"unsubscribed" in r.data
    db.session.refresh(u)
    assert u.unsubscribed_at and u.consent_email is False

    # Marketing is stopped even on implied consent; service email still goes.
    m = send_email(u, u.email, "Offer", "<p>x</p>", "lapsed_offer", client_account.id,
                   transactional=False, implied_consent=True)
    assert m.delivery_status == "suppressed_no_consent"
    m = send_email(u, u.email, "Your booking", "<p>x</p>", "booking_confirmation", client_account.id)
    assert m.delivery_status != "suppressed_no_consent"

    # The staff test link can't unsubscribe anyone, and a junk link is handled.
    assert b"didn't work" in client.get("/" + test_link.split("//", 1)[1].split("/", 1)[1]).data
    assert b"didn't work" in client.get("/unsubscribe/junk").data


def test_short_form_only_opts_in_on_a_real_tick(app, client, client_account):
    from app.models import Enquiry

    def submit(phone, email, **extra):
        page = client.get("/start/kids")
        assert page.status_code == 200
        client.post("/start/kids", data={
            "first_name": "Tick", "last_name": "Test", "phone": phone, "email": email,
            "child_first_name": "Kid", "child_dob": "2018-01-01",
            "waiver_agree": "1", "signature": "Tick Test", **extra,
        })
        return db.session.query(User).filter_by(email=email).one_or_none()

    page = client.get("/start/kids").data
    assert b'name="consent_email"' in page
    assert b'name="consent_email" value="1" checked' not in page
    no_tick = submit("6045550121", "notick@example.com")
    assert no_tick is not None and no_tick.consent_email is False
    ticked = submit("6045550122", "ticked@example.com", consent_email="1")
    assert ticked.consent_email is True
    assert db.session.query(Enquiry).count() >= 2


def test_lapsed_email_only_goes_to_people_the_rules_allow(app, client, client_account, monkeypatch):
    from app.models import Enquiry, Message

    now = utcnow()

    def member(email, name, days, **kw):
        u = User(client_account_id=client_account.id, email=email, name=name,
                 role=Role.member.value, created_at=now - timedelta(days=days), **kw)
        db.session.add(u)
        db.session.flush()
        return u

    ok = member("ok@example.com", "Okay Person", 60)
    member("old@example.com", "Too Old", 200)
    member("gone@example.com", "Gone Person", 60, unsubscribed_at=now)
    no = member("no@example.com", "No Thanks", 60)
    db.session.add(Enquiry(client_account_id=client_account.id, offer="kids", first_name="No",
                           last_name="Thanks", phone="6045550123", status="not_interested",
                           user_id=no.id, created_at=now - timedelta(days=60)))
    paid = member("paid@example.com", "Paid Once", 300)
    db.session.add(Payment(client_account_id=client_account.id, user_id=paid.id, amount_cents=19845,
                           tax_cents=945, status="paid", agency_share_cents=4725,
                           stripe_invoice_id="in_lapsed1", created_at=now - timedelta(days=300)))
    fresh = member("fresh@example.com", "Fresh Signup", 3)
    db.session.commit()

    sends = []
    monkeypatch.setitem(app.config, "BREVO_API_KEY", "test-key")
    monkeypatch.setattr("app.services.messaging._send_via_brevo_api",
                        lambda to, subject, html, link=None: sends.append((to, subject, html, link)))
    staff = _admin(app)

    page = staff.get("/ops/members/lapsed-email").data
    assert b"Send to 2 people" in page
    for reason in (b"Unsubscribed", b"Said not interested", b"Over 6 months"):
        assert reason in page
    assert b"fresh@example.com" not in page  # not lapsed, so not on this list

    form = {"subject": "Black Friday", "body": "An offer.", "expected": "2"}

    # Preview and test send nobody on the list.
    assert b"srcdoc" in staff.post("/ops/members/lapsed-email", data={**form, "action": "preview"}).data
    staff.post("/ops/members/lapsed-email", data={**form, "action": "test"})
    assert [s[0] for s in sends] == ["admin@test.local"] and "[TEST]" in sends[0][1]
    sends.clear()

    # A stale count sends nothing.
    r = staff.post("/ops/members/lapsed-email", data={**form, "expected": "9", "action": "send"})
    assert b"Nothing was sent" in r.data and not sends

    r = staff.post("/ops/members/lapsed-email", data={**form, "action": "send"}, follow_redirects=True)
    assert b"Sent to 2 people" in r.data
    assert {s[0] for s in sends} == {"ok@example.com", "paid@example.com"}
    to, _subject, html, link = sends[0]
    assert "Unsubscribe" in html and "1522 Finlay St" in html and "/unsubscribe/" in link
    assert "\u2014" not in html  # no em dashes in customer email

    # The same email can't go twice.
    page = staff.post("/ops/members/lapsed-email", data={**form, "action": "preview"}).data
    assert b"Send to 0 people" in page and b"Already sent this email" in page


def test_cancel_after_next_charge(app, client, client_account, monkeypatch):
    from datetime import datetime as dt

    from app.models import Plan, Subscription
    from app.services import billing, stripe_service

    u = User(client_account_id=client_account.id, email="leaving@example.com", name="Robin Leaving",
             role=Role.member.value)
    db.session.add(u)
    db.session.flush()
    from app.models import AttendeeProfile
    kid = AttendeeProfile(client_account_id=client_account.id, user_id=u.id, first_name="Sam")
    db.session.add(kid)
    db.session.flush()
    plan = db.session.query(Plan).first()
    nxt = utcnow().replace(microsecond=0) + timedelta(days=6)
    s = Subscription(client_account_id=client_account.id, user_id=u.id, plan_id=plan.id,
                     status="active", mrr_cents=18900, current_period_end=nxt,
                     activated_at=utcnow() - timedelta(days=60), stripe_subscription_id="sub_leave1", attendee_id=kid.id)
    db.session.add(s)
    db.session.commit()

    calls = []

    class FakeSub:
        @staticmethod
        def modify(sid, **kw):
            calls.append((sid, kw))

    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "stripe_client",
                        lambda: type("S", (), {"Subscription": FakeSub}))

    assert billing._add_month(dt(2026, 1, 31)) == dt(2026, 2, 28)
    assert billing._add_month(dt(2026, 12, 23)) == dt(2027, 1, 23)

    staff = _admin(app)
    page = staff.get(f"/ops/members/{u.id}").data
    assert b"Cancel after next charge" in page
    r = staff.post(f"/ops/members/{u.id}", data={"action": "cancel_after_next", "sub_id": s.id},
                   follow_redirects=True)
    assert b"then the membership ends" in r.data
    db.session.refresh(s)
    assert s.status == "active" and s.cancel_effective_at == billing._add_month(nxt)
    sid, kw = calls[0]
    assert sid == "sub_leave1" and kw["proration_behavior"] == "none"
    assert kw["cancel_at"] == int((billing._add_month(nxt) - dt(1970, 1, 1)).total_seconds())
    page = staff.get(f"/ops/members/{u.id}").data
    assert b"Cancelled: ends" in page and b"Cancel after next charge" not in page


def test_sell_punch_pass_on_card_and_use_sessions(app, client, client_account, monkeypatch):
    from app.models import AttendeeProfile, OneOffCharge, StripeCustomer
    from app.services import billing, stripe_service

    u = User(client_account_id=client_account.id, email="punchy@example.com", name="Pat Punchy",
             role=Role.member.value)
    db.session.add(u)
    db.session.flush()
    kid = AttendeeProfile(client_account_id=client_account.id, user_id=u.id, first_name="Sky")
    db.session.add(kid)
    db.session.add(StripeCustomer(user_id=u.id, stripe_customer_id="cus_punch1"))
    db.session.commit()

    card = {"id": "pm_123", "brand": "visa", "last4": "4242", "exp": "1/30", "added": None,
            "is_charging": True}
    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "card_summary",
                        lambda user: {"cards": [card], "charging": card, "subs": [], "error": None})
    created = []

    class FakePI:
        @staticmethod
        def create(**kw):
            created.append(kw)
            return '{"id": "pi_punch", "status": "succeeded"}'

    monkeypatch.setattr(stripe_service, "stripe_client", lambda: type("S", (), {"PaymentIntent": FakePI}))

    staff = _admin(app)
    page = staff.get(f"/ops/members/{u.id}").data
    assert b"Sell punch pass: charge Visa" in page and b'value="250.00"' in page

    r = staff.post(f"/ops/members/{u.id}", data={"action": "sell_punch", "how": "card",
                                                 "attendee_id": kid.id, "amount": "250"},
                   follow_redirects=True)
    assert b"now has 10 sessions" in r.data
    kw = created[0]
    assert kw["amount"] == 26250 and kw["payment_method"] == "pm_123" and kw["off_session"]
    p = db.session.query(OneOffCharge).filter_by(user_id=u.id).one()
    assert p.status == "paid" and p.sessions == 10 and p.attendee_id == kid.id and p.payment_id

    for _ in range(3):
        staff.post(f"/ops/members/{u.id}", data={"action": "use_punch", "charge_id": p.id})
    r = staff.post(f"/ops/members/{u.id}", data={"action": "undo_punch", "charge_id": p.id},
                   follow_redirects=True)
    db.session.refresh(p)
    assert p.sessions_used == 2 and b"8 of 10" in r.data


def test_sell_punch_pass_decline_charges_nothing(app, client, client_account, monkeypatch):
    from app.models import OneOffCharge, Payment, StripeCustomer
    from app.services import stripe_service

    u = User(client_account_id=client_account.id, email="declined@example.com", name="Dee Clined",
             role=Role.member.value)
    db.session.add(u)
    db.session.flush()
    db.session.add(StripeCustomer(user_id=u.id, stripe_customer_id="cus_dec1"))
    db.session.commit()
    card = {"id": "pm_dec", "brand": "visa", "last4": "0002", "exp": "1/30", "added": None,
            "is_charging": True}
    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "card_summary",
                        lambda user: {"cards": [card], "charging": card, "subs": [], "error": None})

    class Declined(Exception):
        user_message = "Your card was declined."

    class FakePI:
        @staticmethod
        def create(**kw):
            raise Declined()

    monkeypatch.setattr(stripe_service, "stripe_client", lambda: type("S", (), {"PaymentIntent": FakePI}))
    staff = _admin(app)
    r = staff.post(f"/ops/members/{u.id}", data={"action": "sell_punch", "how": "card", "amount": "150"},
                   follow_redirects=True)
    assert b"Your card was declined" in r.data
    assert db.session.query(OneOffCharge).filter_by(user_id=u.id).one().status == "cancelled"
    assert db.session.query(Payment).filter_by(user_id=u.id).count() == 0
