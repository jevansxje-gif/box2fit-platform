"""Someone other than the account holder pays for ONE membership (for example
a child's other parent). Three separate roles: account holder, member, payer.

- Each payer link gets its own Stripe customer, so the payer's card can never
  pay for a sibling, the account holder can never use it, and an old card on
  the account can never be charged for this arrangement.
- The payer agrees to an exact quote (amount, frequency, first charge). It is
  re-checked at agreement and again before anything starts.
- finish() does the money step once. The browser return and the
  setup_intent.succeeded webhook both call it, in any order.
- Staff send the link; an old unpaid amount on the account is never shown to
  or collected from a new payer. Decision: docs/decisions/2026-12-22-payer-card-link
"""
import hashlib
import logging
import secrets
from datetime import date, datetime, time, timedelta

from flask import current_app, render_template

from ..extensions import db
from ..models import (
    AttendeeKind,
    AttendeeProfile,
    PayerLink,
    Plan,
    Subscription,
    SubscriptionStatus,
    User,
    utcnow,
)
from . import stripe_service
from .messaging import send_email, send_sms
from .signed_links import make_token
from .tax import fmt_cents, gst_cents
from .tzutil import fmt_local, local_to_utc
from .urls import absolute_url

log = logging.getLogger(__name__)

LINK_DAYS = 14
CLAIM_MINUTES = 2  # a crashed attempt frees the link again after this
SALT_STOP = "payer-stop"
STOP_MAX_AGE = 60 * 60 * 24 * 365 * 10
# Every call names its version: other code changes the library-wide default.
# PINNED gives the shapes our handlers read, and subscriptions made with it can
# be changed by any version. MODERN is for ones other code created.
PINNED = "2019-09-09"
MODERN = "2025-06-30.basil"
LIVE = (
    SubscriptionStatus.pending.value,
    SubscriptionStatus.active.value,
    SubscriptionStatus.past_due.value,
)


class PayerError(Exception):
    """Can't quote or finish right now. The text is safe to show anyone."""


class Unavailable(PayerError):
    """Stripe couldn't be reached. Nothing is known to have changed."""


class Busy(Exception):
    """Another request is finishing this link; the caller should retry."""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _epoch(when: datetime) -> int:
    return int((when - datetime(1970, 1, 1)).total_seconds())


def _from_epoch(value) -> datetime:
    return datetime(1970, 1, 1) + timedelta(seconds=int(value))


def _lead_time() -> timedelta:
    return timedelta(hours=current_app.config["PRE_CHARGE_LEAD_HOURS"])


# ------------------------------------------------------------------ links ---
def create(account: User, attendee: AttendeeProfile, name: str, email: str,
           phone: str | None = None, first_charge_on: date | None = None,
           created_by: str | None = None) -> tuple[PayerLink, str]:
    """A new link replaces any unfinished one for the same member. A current
    payer's link to fix a failed payment keeps working until someone else has
    actually taken over."""
    revoke_open(attendee.id, kind="new")
    return _new(account, attendee, name, email, phone, first_charge_on, created_by)


def _new(account, attendee, name, email, phone=None, first_charge_on=None,
         created_by=None, **extra) -> tuple[PayerLink, str]:
    token = secrets.token_urlsafe(32)
    link = PayerLink(
        client_account_id=account.client_account_id, user_id=account.id,
        attendee_id=attendee.id, token_hash=_hash(token), name=name.strip()[:120],
        email=email.strip().lower()[:255], phone=(phone or "").strip()[:40] or None,
        first_charge_on=first_charge_on, created_by=created_by,
        expires_at=utcnow() + timedelta(days=LINK_DAYS), **extra,
    )
    db.session.add(link)
    db.session.flush()
    return link, token


def revoke_open(attendee_id: int, keep_id: int | None = None, kind: str | None = None) -> None:
    q = db.session.query(PayerLink).filter(
        PayerLink.attendee_id == attendee_id,
        PayerLink.completed_at.is_(None), PayerLink.revoked_at.is_(None),
    )
    if kind:
        q = q.filter(PayerLink.kind == kind)
    if keep_id:
        q = q.filter(PayerLink.id != keep_id)
    q.update({PayerLink.revoked_at: utcnow()}, synchronize_session="fetch")


def find(token: str) -> PayerLink | None:
    return db.session.query(PayerLink).filter_by(token_hash=_hash(token)).one_or_none()


def is_open(link: PayerLink) -> bool:
    return not link.completed_at and not link.revoked_at and link.expires_at > utcnow()


def open_links(user_id: int) -> list[PayerLink]:
    return (
        db.session.query(PayerLink)
        .filter(PayerLink.user_id == user_id, PayerLink.kind == "new",
                PayerLink.completed_at.is_(None), PayerLink.revoked_at.is_(None),
                PayerLink.expires_at > utcnow())
        .order_by(PayerLink.id.desc()).all()
    )


def has_open(attendee_id: int) -> bool:
    return db.session.query(PayerLink).filter(
        PayerLink.attendee_id == attendee_id, PayerLink.kind == "new",
        PayerLink.completed_at.is_(None), PayerLink.revoked_at.is_(None),
        PayerLink.expires_at > utcnow()).count() > 0


def for_subscription(sub: Subscription | None) -> PayerLink | None:
    return db.session.get(PayerLink, sub.payer_link_id) if sub and sub.payer_link_id else None


def _attendee(link: PayerLink) -> AttendeeProfile:
    return db.session.get(AttendeeProfile, link.attendee_id)


# ------------------------------------------------------------------ quote ---
def live_subscription(attendee_id: int) -> Subscription | None:
    return (
        db.session.query(Subscription)
        .filter(Subscription.attendee_id == attendee_id, Subscription.status.in_(LIVE))
        .order_by(Subscription.id.desc()).first()
    )


def _invoices(stripe, stripe_sub_id: str, status: str) -> list[dict]:
    return stripe_service._d(stripe.Invoice.list(
        subscription=stripe_sub_id, status=status, limit=10, stripe_version=PINNED,
    ))["data"]


def quote(link: PayerLink) -> dict:
    """Exactly what the payer would be agreeing to right now."""
    from .billing import default_plan, family_price_cents, interval_label

    attendee = _attendee(link)
    sub = live_subscription(attendee.id)
    due, invoices, base = 0, [], None

    if link.kind == "fix" and (
        sub is None or sub.id != link.subscription_id
        or getattr(for_subscription(sub), "stripe_customer_id", None) != link.stripe_customer_id
    ):
        raise PayerError("This membership is no longer paid by this card. There's nothing to do here.")

    if sub is None:
        mode = "restart"
        plan = default_plan(attendee.client_account_id)
        if plan is None:
            raise PayerError("Memberships aren't available right now. Please call the gym.")
        siblings = db.session.query(Subscription).filter(
            Subscription.user_id == link.user_id,
            Subscription.attendee_id != attendee.id, Subscription.status.in_(LIVE),
        ).count()
        cents = family_price_cents(siblings, plan)
        if link.first_charge_on:
            base = local_to_utc(link.first_charge_on, time(10, 0))
    else:
        mode = "fix" if link.kind == "fix" else "switch"
        plan, cents = db.session.get(Plan, sub.plan_id), sub.mrr_cents
        if not sub.stripe_subscription_id:
            raise PayerError("This membership can't be changed online. Please call the gym.")
        stripe = stripe_service.stripe_client()
        try:
            ss = stripe_service._d(stripe.Subscription.retrieve(
                sub.stripe_subscription_id, stripe_version=PINNED))
            if mode == "fix":
                invoices = _invoices(stripe, sub.stripe_subscription_id, "open")
            renewing = mode == "switch" and any(
                i.get("auto_advance", True) for i in _invoices(stripe, sub.stripe_subscription_id, "draft"))
        except Exception as exc:
            log.exception("payer quote: subscription %s", sub.id)
            raise Unavailable("We couldn't check the membership just now. Please try again in a minute.") from exc
        stopped = getattr(for_subscription(sub), "stopped_at", None)
        if mode == "fix" and stopped:
            raise PayerError("You've stopped paying for this membership, so there's nothing to do here.")
        # Someone fixing their own missed payment may do so even if it's ending.
        if mode == "switch" and (sub.cancel_requested_at or (
            (ss.get("cancel_at_period_end") or ss.get("cancel_at")) and not stopped
        )):
            raise PayerError("This membership is already set to end. Please call the gym.")
        if renewing:  # the draft of this month's charge belongs to the current payer
            raise PayerError("This month's payment is being processed right now. Please try again in a few hours.")
        if ss.get("pause_collection"):
            raise PayerError("Payments on this membership are paused. Please call the gym.")
        if ss.get("status") not in ("active", "trialing", "past_due") or not ss.get("current_period_end"):
            raise PayerError("This membership can't be changed right now. Please call the gym.")
        # The current period belongs to whoever pays now, paid or not: a new
        # payer starts at its end and never picks up an old amount.
        base = _from_epoch(ss["current_period_end"])
        due = sum(i.get("amount_due") or 0 for i in invoices)

    earliest = utcnow().replace(microsecond=0) + _lead_time()
    first = base if mode == "fix" else max(base or earliest, earliest)
    return {
        "mode": mode, "sub_id": sub.id if sub else None,
        "stripe_sub_id": sub.stripe_subscription_id if sub else None,
        "plan_id": plan.id, "cents": cents, "tax": gst_cents(cents),
        "total": cents + gst_cents(cents), "every": interval_label(plan),
        "base": _epoch(base) if base else None, "first": _epoch(first),
        "first_day": fmt_local(first, "%A, %B %d, %Y"),
        "due": due, "invoices": sorted(i["id"] for i in invoices),
    }


_TERMS = ("mode", "sub_id", "stripe_sub_id", "plan_id", "cents", "every", "base", "due", "invoices")


def fingerprint(q: dict) -> str:
    """What the payer saw. A different day or price needs a fresh look."""
    return hashlib.sha256(repr([q[k] for k in (*_TERMS, "first_day")]).encode()).hexdigest()


# ------------------------------------------------------------ card + agree ---
def prepare_card(link: PayerLink) -> str:
    """The payer's own Stripe customer and card form. Returns client_secret."""
    stripe = stripe_service.stripe_client()
    if not link.stripe_customer_id:
        cus = stripe.Customer.create(
            name=link.name, email=link.email, phone=link.phone,
            metadata={"payer_link_id": str(link.id)},
            idempotency_key=f"payer-customer-{link.id}",
        )
        link.stripe_customer_id = cus.id
        db.session.commit()
    if link.stripe_setup_intent_id:
        si = stripe_service._d(stripe.SetupIntent.retrieve(link.stripe_setup_intent_id))
        if si.get("status") in ("requires_payment_method", "requires_confirmation", "requires_action"):
            return si["client_secret"]
    si = stripe.SetupIntent.create(
        customer=link.stripe_customer_id, usage="off_session",
        payment_method_types=["card"], metadata={"payer_link_id": str(link.id)},
    )
    link.stripe_setup_intent_id = si.id
    link.agreed = None
    db.session.commit()
    return si.client_secret


def agree(link: PayerLink, seen: str, ip: str | None) -> bool:
    """Record the authorisation. False if the terms moved since they looked."""
    q = quote(link)
    if fingerprint(q) != seen:
        return False
    link.agreed = q
    link.agreed_at = utcnow()
    link.problem = None
    link.agreed_ip = (ip or "")[:64] or None
    return True


# ----------------------------------------------------------------- finish ---
def _claim(link: PayerLink) -> bool:
    now = utcnow()
    got = db.session.query(PayerLink).filter(
        PayerLink.id == link.id, PayerLink.completed_at.is_(None),
        PayerLink.revoked_at.is_(None),
        db.or_(PayerLink.claimed_at.is_(None),
               PayerLink.claimed_at < now - timedelta(minutes=CLAIM_MINUTES)),
    ).update({PayerLink.claimed_at: now}, synchronize_session=False)
    db.session.commit()
    db.session.refresh(link)
    return got == 1


def _made_by(link: PayerLink) -> list[dict]:
    """Live Stripe subscriptions this link created, whether or not we managed
    to save that. This is what makes a retry safe after a crash."""
    if link.kind != "new" or not link.stripe_customer_id:
        return []
    found = stripe_service._d(stripe_service.stripe_client().Subscription.list(
        customer=link.stripe_customer_id, status="all", limit=100, stripe_version=PINNED))["data"]
    return [
        s for s in found
        if (s.get("metadata") or {}).get("payer_link_id") == str(link.id)
        and s.get("status") not in ("canceled", "incomplete_expired")
    ]


def _undo(link: PayerLink) -> None:
    for s in _made_by(link):
        stripe_service.stripe_client().Subscription.cancel(s["id"], stripe_version=PINNED)


def finish(link: PayerLink, setup_intent_id: str) -> str:
    """Start (or move, or repair) the membership on the card just saved.

    Returns done | closed | stale | declined | not_ready. Raises Busy while
    another request is on it, and lets Stripe errors out so a webhook is
    retried. Safe to call any number of times, including after a crash at
    any point: Stripe is asked what already exists before anything is made."""
    if link.completed_at:
        _retire_old(link)
        return "done"
    if link.revoked_at:
        if link.agreed:
            if link.claimed_at and link.claimed_at > utcnow() - timedelta(minutes=CLAIM_MINUTES):
                raise Busy()
            _undo(link)
            link.agreed = None
            db.session.commit()
        return "closed"
    if not link.agreed or setup_intent_id != link.stripe_setup_intent_id:
        return "not_ready"
    stripe = stripe_service.stripe_client()
    si = stripe_service._d(stripe.SetupIntent.retrieve(setup_intent_id))
    pm = si.get("payment_method")
    if (
        si.get("status") != "succeeded" or not pm
        or si.get("customer") != link.stripe_customer_id
        or (si.get("metadata") or {}).get("payer_link_id") != str(link.id)
    ):
        return "not_ready"
    if not _claim(link):
        if link.completed_at:
            return "done"
        if link.revoked_at:
            return "closed"
        raise Busy()
    if not link.agreed or setup_intent_id != link.stripe_setup_intent_id:
        link.claimed_at = None  # another request just set the agreement aside
        db.session.commit()
        return "not_ready"

    try:
        card = stripe_service._d(stripe.PaymentMethod.retrieve(pm)).get("card") or {}
        card = {"card_brand": card.get("brand"), "card_last4": card.get("last4")}
        step = _repair if link.kind == "fix" else _start
        result = step(stripe, link, dict(link.agreed), pm, card)
        if result != "done":
            # The payer may have closed the page: the daily check tells staff.
            link.agreed, link.claimed_at, link.problem = None, None, result
            db.session.commit()
            return result
    except Exception:
        db.session.rollback()
        db.session.query(PayerLink).filter(
            PayerLink.id == link.id, PayerLink.completed_at.is_(None)
        ).update({PayerLink.claimed_at: None}, synchronize_session=False)
        db.session.commit()
        raise
    if link.kind == "new":
        _confirm(link)
        db.session.commit()
    _retire_old(link)
    return "done"


def _still_agreed(link: PayerLink, agreed: dict) -> bool:
    try:
        now_q = quote(link)
    except Unavailable:
        raise  # Stripe is unreachable: try again later, don't discard the agreement
    except PayerError:
        return False
    soonest = _epoch(utcnow() + _lead_time() - timedelta(hours=1))
    return all(now_q[k] == agreed[k] for k in _TERMS) and agreed["first"] >= soonest


def _start(stripe, link, agreed, pm, card) -> str:
    """A new Stripe subscription on the payer's own customer. A Stripe
    subscription can't change customer, so a live membership keeps its record
    here and is pointed at the new one. Order matters: create (first charge is
    always 48 hours or more away), save, and only then retire the old one."""
    from .billing import ensure_stripe_price_cents
    from .tax import ensure_stripe_gst_rate

    made = _made_by(link)
    if made:
        new = made[0]
        for extra in made[1:]:
            stripe.Subscription.cancel(extra["id"], stripe_version=PINNED)
    else:
        if not _still_agreed(link, agreed):
            return "stale"
        price = ensure_stripe_price_cents(db.session.get(Plan, agreed["plan_id"]), agreed["cents"])
        rate = ensure_stripe_gst_rate(stripe)
        db.session.commit()  # hold no database lock while waiting on Stripe
        new = stripe_service._d(stripe.Subscription.create(
            customer=link.stripe_customer_id, items=[{"price": price}],
            default_tax_rates=[rate], default_payment_method=pm,
            trial_end=agreed["first"], payment_behavior="allow_incomplete",
            metadata={"attendee_id": str(link.attendee_id), "payer_link_id": str(link.id)},
            idempotency_key=f"payer-start-{link.id}-{link.stripe_setup_intent_id}",
            stripe_version=PINNED,
        ))
    if _save(link, agreed, new, card):
        return "done"
    db.session.rollback()
    db.session.refresh(link)
    if link.completed_at:  # another request got there first with the same one
        return "done"
    _undo(link)
    return "stale"


def _save(link, agreed, new, card) -> bool:
    """Point our records at the new subscription, all or nothing. False if
    the membership changed hands while Stripe was working."""
    from .billing import _lead_for
    from .tracking import enqueue_event

    first = _from_epoch(new.get("trial_end") or agreed["first"])
    if agreed["mode"] == "restart":
        last = (
            db.session.query(Subscription).filter_by(attendee_id=link.attendee_id)
            .order_by(Subscription.id.desc()).first()
        )
        sub = Subscription(
            client_account_id=link.client_account_id, user_id=link.user_id,
            attendee_id=link.attendee_id, plan_id=agreed["plan_id"],
            cohort_label=last.cohort_label if last else None,
            status=SubscriptionStatus.pending.value, mrr_cents=agreed["cents"],
            stripe_subscription_id=new["id"], payer_link_id=link.id,
            first_charge_at=first, pre_charge_reminder_sent_at=utcnow(),
        )
        db.session.add(sub)
        db.session.flush()
        # The insert holds the write lock, so this also catches a membership
        # someone else started a moment ago.
        if db.session.query(Subscription).filter(
            Subscription.attendee_id == link.attendee_id, Subscription.status.in_(LIVE),
        ).count() != 1:
            return False
        sub_id = sub.id
        enqueue_event("MembershipActivationStarted", link.client_account_id,
                      _lead_for(db.session.get(User, link.user_id)), subscription_id=sub_id)
    else:
        sub_id = agreed["sub_id"]
        sub = db.session.get(Subscription, sub_id)
        values = {"stripe_subscription_id": new["id"], "payer_link_id": link.id}
        if sub.activated_at is None:
            values.update(status=SubscriptionStatus.pending.value, first_charge_at=first,
                          pre_charge_reminder_sent_at=utcnow())
        else:
            values.update(status=SubscriptionStatus.active.value, current_period_end=first)
            if sub.first_charge_at and sub.first_charge_at > utcnow():
                values["first_charge_at"] = first  # challenge: its renewal date
        if db.session.query(Subscription).filter(
            Subscription.id == sub_id, Subscription.status.in_(LIVE),
            Subscription.stripe_subscription_id == agreed["stripe_sub_id"],
            Subscription.cancel_requested_at.is_(None),
        ).update(values, synchronize_session=False) != 1:
            return False
    if not _complete(link, subscription_id=sub_id, replaced_stripe_id=agreed["stripe_sub_id"], **card):
        return False
    revoke_open(link.attendee_id, keep_id=link.id)
    db.session.commit()
    db.session.expire_all()
    return True


def _complete(link, **values) -> bool:
    return db.session.query(PayerLink).filter(
        PayerLink.id == link.id, PayerLink.completed_at.is_(None), PayerLink.revoked_at.is_(None),
    ).update({"completed_at": utcnow(), "claimed_at": None, **values}, synchronize_session=False) == 1


def _retire_old(link: PayerLink) -> None:
    """End the subscription this one replaced and stop any retry of its unpaid
    invoice, so the previous card is never charged again. Repeats until it
    works: webhook retries, a page reload, or the daily check."""
    if not link.replaced_stripe_id or link.replaced_done_at:
        return
    stripe, old = stripe_service.stripe_client(), link.replaced_stripe_id
    if stripe_service._d(stripe.Subscription.retrieve(old, stripe_version=PINNED)).get("status") not in (
        "canceled", "incomplete_expired"
    ):
        # First, so nothing can get in its way. Stripe stops collecting the
        # subscription's unpaid invoices when it is cancelled.
        stripe.Subscription.cancel(old, stripe_version=MODERN)
    for inv in _invoices(stripe, old, "open"):
        if inv.get("auto_advance"):
            stripe.Invoice.modify(inv["id"], auto_advance=False, stripe_version=PINNED)
    link.replaced_done_at = utcnow()
    db.session.commit()


def _repair(stripe, link, agreed, pm, card) -> str:
    """The payer's own payment failed: new card, then exactly the invoices
    they were shown. Ones already paid (by an earlier try) are left alone."""
    sub = db.session.get(Subscription, agreed["sub_id"])
    current = for_subscription(sub)
    if (
        current is None or sub.status not in LIVE or current.stopped_at
        or sub.stripe_subscription_id != agreed["stripe_sub_id"]
        or current.stripe_customer_id != link.stripe_customer_id
    ):
        return "stale"
    stripe.Subscription.modify(agreed["stripe_sub_id"], default_payment_method=pm, stripe_version=PINNED)
    for inv in agreed["invoices"]:
        if stripe_service._d(stripe.Invoice.retrieve(inv, stripe_version=PINNED)).get("status") != "open":
            continue
        try:
            paid = stripe_service._d(stripe.Invoice.pay(inv, payment_method=pm, stripe_version=PINNED))
        except Exception as exc:
            if type(exc).__name__ not in ("CardError", "InvalidRequestError"):
                raise  # not a decline: the outcome is unknown, so check again later
            log.warning("payer repair: invoice %s not paid", inv, exc_info=True)
            return "declined"
        if paid.get("status") != "paid":
            return "declined"
    current.card_brand, current.card_last4 = card["card_brand"], card["card_last4"]
    # The money has moved, so this is done even if the link was just replaced.
    link.completed_at, link.claimed_at, link.revoked_at = utcnow(), None, None
    link.card_brand, link.card_last4 = card["card_brand"], card["card_last4"]
    revoke_open(link.attendee_id, keep_id=link.id, kind="fix")
    db.session.commit()
    db.session.refresh(link)
    return "done"


def sweep() -> list[str]:
    """Daily: finish or undo anything a crash left half done. Returns lines
    for the staff alert."""
    issues = []
    links = db.session.query(PayerLink).filter(
        PayerLink.created_at > utcnow() - timedelta(days=60),
        db.or_(
            db.and_(PayerLink.replaced_stripe_id.isnot(None), PayerLink.replaced_done_at.is_(None)),
            db.and_(PayerLink.completed_at.is_(None), PayerLink.agreed_at.isnot(None)),
            db.and_(PayerLink.kind == "new", PayerLink.confirmed_at.is_(None),
                    PayerLink.completed_at < utcnow() - timedelta(minutes=10)),
        ),
    ).all()
    for link in links:
        try:
            if link.completed_at or link.agreed:
                finish(link, link.stripe_setup_intent_id)
            if link.completed_at and link.kind == "new" and not link.confirmed_at and not link.stopped_at:
                _confirm(link)
                db.session.commit()
                if not link.confirmed_at:
                    issues.append(f"The confirmation email to {link.name} isn't sending. Check the address.")
            if link.problem and is_open(link):
                kid = _attendee(link).first_name
                issues.append(
                    f"{link.name}'s new card for {kid}'s membership was declined. Ask them to open their link again."
                    if link.problem == "declined" else
                    f"{link.name} saved a card for {kid}'s membership but the details had changed, so it "
                    "didn't start. Open the member page and send them the link again.")
        except Busy:
            continue
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            log.exception("payer sweep: link %s", link.id)
            issues.append(f"{link.name}'s payment set-up for {_attendee(link).first_name} "
                          f"is not finished in Stripe yet ({type(exc).__name__}).")
    return issues


# ------------------------------------------------------------ stop paying ---
def stop(link: PayerLink) -> datetime | None:
    """The payer withdraws their card. No further charge; the membership
    itself stays until the paid time runs out, so the account holder and the
    gym can arrange another payer. Returns when that is."""
    sub = db.session.query(Subscription).filter(
        Subscription.payer_link_id == link.id, Subscription.status.in_(LIVE)).first()
    if sub is None:
        return None
    ends = sub.current_period_end if sub.activated_at else sub.first_charge_at
    if link.stopped_at:
        return ends
    stripe = stripe_service.stripe_client()
    ss = stripe_service._d(stripe.Subscription.modify(
        sub.stripe_subscription_id, cancel_at_period_end=True, stripe_version=PINNED))
    # A renewal sits as a draft for about an hour before it charges.
    for status in ("draft", "open"):
        for inv in _invoices(stripe, sub.stripe_subscription_id, status):
            stripe.Invoice.modify(inv["id"], auto_advance=False, stripe_version=PINNED)
    if ss.get("current_period_end"):
        ends = _from_epoch(ss["current_period_end"])
    # A link already sent to someone who will take over must keep working.
    link.stopped_at = utcnow()
    if sub.cancel_requested_at and ends:
        sub.cancel_effective_at = ends
    revoke_open(link.attendee_id, kind="fix")

    from .booking_flow import admin_alert_recipients

    account = db.session.get(User, link.user_id)
    kid = _attendee(link).first_name
    ctx = dict(link=link, kid=kid, ends=fmt_local(ends, "%A, %B %d") if ends else None)
    send_email(account, account.email, f"Payment for {kid}'s membership has been stopped",
               render_template("emails/payer_stopped.html", staff=False, **ctx),
               "payer_stopped", link.client_account_id, attendee_id=link.attendee_id)
    for to in admin_alert_recipients():
        send_email(None, to, f"{link.name} stopped paying for {kid}",
                   render_template("emails/payer_stopped.html", staff=True, account=account, **ctx),
                   "payer_stopped", link.client_account_id)
    return ends


# --------------------------------------------------------------- messages ---
def _owner_of(attendee: AttendeeProfile) -> str:
    return f"{attendee.first_name}'s"


def send_link(link: PayerLink, token: str) -> tuple[bool, bool | None]:
    """Returns (emailed, texted); texted is None when there's no number."""
    kid = _attendee(link)
    url = absolute_url("payer.page", token=token)
    # No user_id: this isn't the account holder's message.
    mail = send_email(
        None, link.email, f"Pay for {_owner_of(kid)} Box2Fit membership",
        render_template("emails/payer_link.html", link=link, kid=kid, url=url),
        "payer_link", link.client_account_id, attendee_id=kid.id,
    )
    texted = None
    if link.phone:
        texted = send_sms(
            None, link.phone,
            f"Box2Fit: here's your secure link to pay for {_owner_of(kid)} membership: {url}",
            "payer_link", link.client_account_id, attendee_id=kid.id,
        ).delivery_status == "sent"
    return not mail.delivery_status.startswith("error"), texted


def _confirm(link: PayerLink) -> None:
    kid, account = _attendee(link), db.session.get(User, link.user_id)
    ctx = dict(link=link, kid=kid, q=link.agreed, fmt=fmt_cents,
               is_child=kid.kind == AttendeeKind.child.value)
    mail = send_email(
        None, link.email, f"You're paying for {_owner_of(kid)} Box2Fit membership",
        render_template("emails/payer_confirmed.html", stop_url=stop_url(link), **ctx),
        "payer_confirmed", link.client_account_id, attendee_id=kid.id,
    )
    if not mail.delivery_status.startswith("error"):
        link.confirmed_at = utcnow()
    send_email(
        account, account.email, f"{_owner_of(kid)} membership payments are set up",
        render_template("emails/payer_confirmed_account.html", **ctx),
        "payer_confirmed_account", link.client_account_id, attendee_id=kid.id,
    )


def stop_url(link: PayerLink) -> str:
    return absolute_url("payer.stop_paying", token=make_token(link.id, SALT_STOP))


def payment_failed(sub: Subscription) -> None:
    """The payer's own payment failed: they get a link to fix it, the account
    holder is told without a card link (theirs wouldn't help)."""
    link = for_subscription(sub)
    account, kid = db.session.get(User, sub.user_id), _attendee(link)
    fix, token = _new(account, kid, link.name, link.email, link.phone, created_by="payment failed",
                      kind="fix", subscription_id=sub.id, stripe_customer_id=link.stripe_customer_id)
    url = absolute_url("payer.page", token=token)
    send_email(
        None, link.email, "A Box2Fit payment didn't go through",
        render_template("emails/payer_failed.html", link=link, kid=kid, url=url, account=False),
        "payer_failed", sub.client_account_id, attendee_id=kid.id,
    )
    if link.phone:
        send_sms(None, link.phone,
                 f"Box2Fit: a payment for {_owner_of(kid)} membership didn't go through. "
                 f"Fix it here: {url}", "payer_failed", sub.client_account_id, attendee_id=kid.id)
    send_email(
        account, account.email, f"A payment for {_owner_of(kid)} membership didn't go through",
        render_template("emails/payer_failed.html", link=link, kid=kid, url=None, account=True),
        "payer_failed_account", sub.client_account_id, attendee_id=kid.id,
    )


def remind(sub: Subscription) -> None:
    """Notice before a challenge membership's first monthly charge."""
    link, first = for_subscription(sub), sub.first_charge_at
    sub.pre_charge_reminder_sent_at = utcnow()
    if link.stopped_at or not first:
        return
    kid = _attendee(link)
    send_email(
        None, link.email, f"Your payment for {_owner_of(kid)} membership is coming up",
        render_template("emails/payer_reminder.html", link=link, kid=kid, day=fmt_local(first, "%A, %B %d"),
                        total=fmt_cents(sub.mrr_cents + gst_cents(sub.mrr_cents)), stop_url=stop_url(link)),
        "payer_reminder", sub.client_account_id, attendee_id=kid.id,
    )


def payment_recovered(sub: Subscription) -> None:
    link = for_subscription(sub)
    kid = _attendee(link)
    send_email(
        None, link.email, "Your Box2Fit payment went through",
        render_template("emails/payer_recovered.html", link=link, kid=kid),
        "payer_recovered", sub.client_account_id, attendee_id=kid.id,
    )
