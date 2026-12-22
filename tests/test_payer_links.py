"""Someone else pays for one member. The fake Stripe records every call, so
each test can also prove what was NOT charged."""
import re
from datetime import datetime, timedelta

import pytest

from app.extensions import db
from app.models import (
    AttendeeProfile,
    Message,
    PayerLink,
    Payment,
    Plan,
    Role,
    StripeCustomer,
    Subscription,
    User,
    utcnow,
)
from app.services import payer, stripe_service
from test_pass2_money import _webhook
from test_pass4_ops import _admin


def epoch(when):
    return int((when - datetime(1970, 1, 1)).total_seconds())


class CardError(Exception):
    pass


class Obj(dict):
    __getattr__ = dict.__getitem__

    def __str__(self):
        import json

        return json.dumps(self)


class FakeStripe:
    api_key = "sk_test_x"

    def __init__(self):
        self.calls, self.subs, self.sis, self.invoices = [], {}, {}, {}
        self.fail_create = self.fail_cancel = self.decline = False
        self.after_create = None
        self._keys = {}
        f = self

        class Customer:
            @staticmethod
            def create(**kw):
                f.calls.append(("customer", kw))
                return Obj(id=f"cus_payer{len([c for c in f.calls if c[0] == 'customer'])}")

        class SetupIntent:
            @staticmethod
            def create(**kw):
                i = f"seti_{len(f.sis) + 1}"
                f.sis[i] = Obj(id=i, client_secret=i + "_secret", status="requires_payment_method",
                               customer=kw["customer"], metadata=kw["metadata"], payment_method=None)
                return f.sis[i]

            @staticmethod
            def retrieve(i, **kw):
                return f.sis[i]

        class PaymentMethod:
            @staticmethod
            def retrieve(i, **kw):
                return Obj(id=i, card={"brand": "visa", "last4": "4242"})

        class Subscription_:
            @staticmethod
            def create(**kw):
                f.calls.append(("sub_create", kw))
                if f.fail_create:
                    raise RuntimeError("stripe is down")
                key = kw["idempotency_key"]
                if key not in f._keys:
                    i = f"sub_new{len(f._keys) + 1}"
                    f._keys[key] = f.subs[i] = Obj(id=i, status="trialing", current_period_end=kw["trial_end"], trial_end=kw["trial_end"],
                                                   metadata=kw["metadata"], customer=kw["customer"], made_with=kw["stripe_version"])
                if f.after_create:
                    f.after_create()
                return f._keys[key]

            @staticmethod
            def list(customer=None, **kw):
                return Obj(data=[s for s in f.subs.values() if s.get("customer") == customer])

            @staticmethod
            def retrieve(i, **kw):
                return f.subs[i]

            @staticmethod
            def modify(i, **kw):
                f.calls.append(("sub_modify", i, kw))
                assert kw["stripe_version"]  # never whatever version a worker last set
                f.subs[i].update({k: v for k, v in kw.items() if k != "stripe_version"})
                return f.subs[i]

            @staticmethod
            def cancel(i, **kw):
                f.calls.append(("sub_cancel", i))
                if f.fail_cancel:
                    raise RuntimeError("stripe is down")
                f.subs[i]["status"] = "canceled"
                return f.subs[i]

        class Invoice:
            @staticmethod
            def list(subscription=None, status="open", **kw):
                return Obj(data=[i for i in f.invoices.get(subscription, []) if i.get("status", "open") == status])

            @staticmethod
            def _get(i):
                return next(x for rows in f.invoices.values() for x in rows if x["id"] == i)

            @staticmethod
            def retrieve(i, **kw):
                return Obj(id=i, status=Invoice._get(i).get("status", "open"))

            @staticmethod
            def modify(i, **kw):
                f.calls.append(("inv_modify", i, kw["auto_advance"]))
                Invoice._get(i)["auto_advance"] = kw["auto_advance"]
                return Obj(id=i)

            @staticmethod
            def pay(i, **kw):
                f.calls.append(("pay", i, kw["payment_method"]))
                if f.decline is True or f.decline == i:
                    raise CardError("card declined")
                Invoice._get(i)["status"] = "paid"
                return Obj(id=i, status="paid")

        class Price:
            @staticmethod
            def create(**kw):
                return Obj(id="price_1")

        class TaxRate:
            @staticmethod
            def create(**kw):
                return Obj(id="txr_1")

        self.Customer, self.SetupIntent, self.PaymentMethod = Customer, SetupIntent, PaymentMethod
        self.Subscription, self.Invoice, self.Price, self.TaxRate = Subscription_, Invoice, Price, TaxRate
        self.Product = Price

    def named(self, kind):
        return [c for c in self.calls if c[0] == kind]


@pytest.fixture()
def fs(monkeypatch):
    f = FakeStripe()
    monkeypatch.setattr(stripe_service, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_service, "stripe_client", lambda: f)
    monkeypatch.setattr(stripe_service, "card_summary", lambda u: None)
    monkeypatch.setattr("app.services.billing.ensure_stripe_price_cents", lambda plan, cents: f"price_{cents}")
    return f


@pytest.fixture()
def family(client_account):
    """Account holder with an old saved card and two kids. No membership."""
    u = User(client_account_id=client_account.id, email="mom@secret.test", name="Morgan Holder",
             phone="+16045550001", role=Role.member.value)
    db.session.add(u)
    db.session.flush()
    kids = [AttendeeProfile(client_account_id=client_account.id, user_id=u.id, kind="child",
                            first_name=n, birth_year=2014) for n in ("Alex", "Robin")]
    db.session.add_all(kids)
    db.session.add(StripeCustomer(user_id=u.id, stripe_customer_id="cus_mom", stripe_payment_method_id="pm_old",
                                  payment_method_status="vaulted"))
    db.session.commit()
    return u, kids[0], kids[1]


def _sub(u, kid, fs=None, status="active", sid="sub_old", days=10, **kw):
    s = Subscription(client_account_id=u.client_account_id, user_id=u.id, attendee_id=kid.id,
                     plan_id=db.session.query(Plan).first().id, status=status, mrr_cents=18900,
                     stripe_subscription_id=sid, activated_at=utcnow() - timedelta(days=60), **kw)
    db.session.add(s)
    db.session.commit()
    if fs is not None:
        fs.subs[sid] = Obj(id=sid, status=status, current_period_end=epoch(utcnow() + timedelta(days=days)))
    return s


def _link(u, kid, name="Pat Payer", email="pat@payer.test", **kw):
    link, token = payer.create(u, kid, name, email, **kw)
    db.session.commit()
    return link, token


def _agree(client, token):
    html = client.get(f"/pay-for/{token}").data.decode()
    seen = re.search(r"'seen', \"([0-9a-f]{64})\"", html).group(1)
    return client.post(f"/pay-for/{token}/agree", data={"seen": seen}), html


def _save_card(fs, link, pm="pm_new"):
    db.session.refresh(link)
    fs.sis[link.stripe_setup_intent_id].update(status="succeeded", payment_method=pm)
    return link.stripe_setup_intent_id


def _pay(client, fs, link, token, pm="pm_new"):
    assert _agree(client, token)[0].status_code == 200
    _save_card(fs, link, pm)
    r = client.get(f"/pay-for/{token}")
    db.session.refresh(link)
    return r


def _si_event(client, fs, si_id):
    return _webhook(client, "setup_intent.succeeded", dict(fs.sis[si_id]))


def test_staff_send_link_and_account_holder_is_untouched(app, client, client_account, fs, family):
    u, alex, _ = family
    staff = _admin(app)
    r = staff.post(f"/ops/members/{u.id}", data={
        "action": "send_payer_link", "attendee_id": alex.id, "payer_name": "Pat Payer",
        "payer_email": "Pat@Payer.test", "payer_phone": "6045550002"}, follow_redirects=True)
    assert b"waiting for Pat Payer" in r.data
    mail = db.session.query(Message).filter_by(template="payer_link", channel="email").one()
    assert mail.recipient == "pat@payer.test" and mail.user_id is None
    assert "mom@secret.test" not in mail.body_preview and "Morgan" not in mail.body_preview
    assert db.session.query(Message).filter_by(template="payer_link", channel="sms").one().recipient == "+16045550002"
    db.session.refresh(u)
    assert (u.email, u.phone) == ("mom@secret.test", "+16045550001")
    assert db.session.query(User).filter_by(email="pat@payer.test").count() == 0  # no account, no marketing
    # only the hash is kept on the record
    token = re.search(r"/pay-for/([\w-]+)", mail.body_preview).group(1)
    assert db.session.query(PayerLink).one().token_hash != token


def test_opening_link_starts_nothing_even_with_an_old_card(client, fs, family):
    u, alex, _ = family
    _, token = _link(u, alex)
    r = client.get(f"/pay-for/{token}")
    html = r.data.decode()
    assert "Alex" in html and "$198.45 every month" in html and "Due today" in html and "First payment" in html
    for secret in ("mom@secret.test", "5550001", "Morgan", "cus_mom", "pm_old", "fbevents", "gtag"):
        assert secret not in html
    assert r.headers["Referrer-Policy"] == "same-origin" and "no-store" in r.headers["Cache-Control"]
    assert not fs.named("sub_create") and not fs.named("pay")
    assert db.session.query(Subscription).count() == 0


def test_restart_uses_only_the_new_card_and_runs_once(client, fs, family):
    u, alex, _ = family
    _sub(u, alex, status="cancelled")
    link, token = _link(u, alex)
    r = _pay(client, fs, link, token)
    assert "You&#39;re paying for" in r.data.decode() or "You're paying for" in r.data.decode()
    (_, kw), = fs.named("sub_create")
    assert kw["customer"] == link.stripe_customer_id != "cus_mom" and kw["default_payment_method"] == "pm_new"
    assert kw["trial_end"] >= epoch(utcnow() + timedelta(hours=47))
    s = db.session.query(Subscription).filter_by(status="pending").one()
    assert (s.payer_link_id, s.attendee_id, s.user_id, s.mrr_cents) == (link.id, alex.id, u.id, 18900)
    assert link.agreed["total"] == 19845 and link.agreed_at and link.card_last4 == "4242"
    # reload + late webhook: still one
    client.get(f"/pay-for/{token}")
    assert _si_event(client, fs, link.stripe_setup_intent_id).status_code == 200
    assert len(fs.named("sub_create")) == 1 and db.session.query(Subscription).count() == 2
    to = {m.recipient for m in db.session.query(Message).filter(Message.template.like("payer_confirmed%"))}
    assert to == {"pat@payer.test", "mom@secret.test"}
    assert not fs.named("pay")


def test_webhook_alone_finishes_when_the_browser_never_returns(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    _agree(client, token)
    si = _save_card(fs, link)
    _si_event(client, fs, si)
    db.session.refresh(link)
    assert link.completed_at and db.session.query(Subscription).one().payer_link_id == link.id


def test_card_that_was_never_agreed_or_belongs_elsewhere_starts_nothing(client, fs, family):
    u, alex, robin = family
    link, token = _link(u, alex)
    client.get(f"/pay-for/{token}")  # looked, never agreed
    _si_event(client, fs, _save_card(fs, link))
    other, other_token = _link(u, robin)
    _agree(client, other_token)
    other_si = _save_card(fs, other)
    db.session.refresh(link)
    link.agreed = {"mode": "restart"}
    db.session.commit()
    assert payer.finish(link, other_si) == "not_ready"          # another link's card
    fs.sis[link.stripe_setup_intent_id]["customer"] = "cus_mom"
    assert payer.finish(link, link.stripe_setup_intent_id) == "not_ready"  # another customer's
    fs.sis[link.stripe_setup_intent_id].update(customer=link.stripe_customer_id, status="requires_action")
    assert payer.finish(link, link.stripe_setup_intent_id) == "not_ready"  # bank check unfinished
    assert not fs.named("sub_create")


def test_live_membership_moves_and_sibling_is_left_alone(client, fs, family):
    u, alex, robin = family
    s = _sub(u, alex, fs)
    sibling = _sub(u, robin, fs, sid="sub_sib", status="past_due")
    fs.invoices["sub_sib"] = [{"id": "in_sib", "amount_due": 19845}]
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    db.session.refresh(s), db.session.refresh(sibling)
    assert s.stripe_subscription_id == "sub_new1" and s.status == "active" and s.payer_link_id == link.id
    assert fs.named("sub_create")[0][1]["trial_end"] == fs.subs["sub_old"]["current_period_end"]
    assert ("sub_cancel", "sub_old") in fs.calls
    assert sibling.stripe_subscription_id == "sub_sib" and sibling.payer_link_id is None
    assert not fs.named("pay") and not any("sub_sib" in c for c in fs.calls)
    # Stripe's notice about the old subscription must not end the membership
    _webhook(client, "customer.subscription.deleted", {"id": "sub_old"})
    db.session.refresh(s)
    assert s.status == "active"


def test_old_debt_is_never_shown_or_collected(client, fs, family):
    u, alex, _ = family
    _sub(u, alex, fs, status="past_due")
    fs.invoices["sub_old"] = [{"id": "in_old", "amount_due": 77700, "auto_advance": True}]
    link, token = _link(u, alex)
    html = client.get(f"/pay-for/{token}").data.decode()
    assert "777" not in html and "$0" in html
    _pay(client, fs, link, token)
    assert not fs.named("pay")
    assert ("inv_modify", "in_old", False) in fs.calls  # nor from the old card


def test_change_after_agreeing_needs_a_fresh_look(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    _agree(client, token)
    _sub(u, alex, fs)  # account holder restarted it themselves meanwhile
    _save_card(fs, link)
    html = client.get(f"/pay-for/{token}").data.decode()
    assert "Something about the membership changed" in html
    assert not fs.named("sub_create") and db.session.query(Subscription).count() == 1


def test_stale_page_cannot_agree(client, fs, family):
    u, alex, _ = family
    _, token = _link(u, alex)
    assert client.post(f"/pay-for/{token}/agree", data={"seen": "0" * 64}).status_code == 409


def test_links_are_single_use_replaced_revoked_and_expire(app, client, client_account, fs, family):
    u, alex, _ = family
    first, t1 = _link(u, alex)
    _agree(client, t1)
    _save_card(fs, first)
    second, t2 = _link(u, alex, name="Sam Second", email="sam@second.test")
    assert client.get(f"/pay-for/{t1}").status_code == 410
    _si_event(client, fs, first.stripe_setup_intent_id)  # late webhook of a replaced link
    assert not fs.named("sub_create")
    _pay(client, fs, second, t2, pm="pm_sam")
    s = db.session.query(Subscription).one()
    s.status = "cancelled"
    db.session.commit()
    client.get(f"/pay-for/{t2}")  # reopened after a later cancellation
    assert len(fs.named("sub_create")) == 1
    third, t3 = _link(u, alex)
    _admin(app).post(f"/ops/members/{u.id}", data={"action": "revoke_payer_link", "link_id": third.id})
    assert client.get(f"/pay-for/{t3}").status_code == 410
    fourth, t4 = _link(u, alex)
    fourth.expires_at = utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert client.get(f"/pay-for/{t4}").status_code == 410


def test_stripe_failure_leaves_nothing_half_started_then_recovers(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    _agree(client, token)
    si = _save_card(fs, link)
    fs.fail_create = True
    assert b"Please don't enter it again" in client.get(f"/pay-for/{token}").data.replace(b"&#39;", b"'")
    assert db.session.query(Subscription).count() == 0
    fs.fail_create = False
    _si_event(client, fs, si)
    db.session.refresh(link)
    assert link.completed_at and db.session.query(Subscription).count() == 1


def test_only_one_request_finishes_at_a_time(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    _agree(client, token)
    si = _save_card(fs, link)
    link.claimed_at = utcnow()
    db.session.commit()
    with pytest.raises(payer.Busy):
        payer.finish(link, si)
    assert b"Finishing up" in client.get(f"/pay-for/{token}").data
    assert not fs.named("sub_create")


def test_two_kids_two_payers(client, fs, family):
    u, alex, robin = family
    a, ta = _link(u, alex)
    b, tb = _link(u, robin, name="Gran", email="gran@payer.test")
    _pay(client, fs, a, ta, "pm_a")
    _pay(client, fs, b, tb, "pm_b")
    rows = {kw["metadata"]["attendee_id"]: (kw["customer"], kw["default_payment_method"])
            for _, kw in fs.named("sub_create")}
    assert rows[str(alex.id)][1] == "pm_a" and rows[str(robin.id)][1] == "pm_b"
    assert rows[str(alex.id)][0] != rows[str(robin.id)][0]


def test_account_holders_new_card_never_touches_the_payers_membership(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    s = db.session.query(Subscription).one()
    s.status = "past_due"
    db.session.commit()
    fs.Customer.modify = staticmethod(lambda *a, **k: Obj(id="cus_mom"))
    before = len(fs.calls)
    res = stripe_service.make_default_card(db.session.query(StripeCustomer).one(), "pm_mom2")
    assert res["subs"] == 0 and len(fs.calls) == before


def test_failed_payment_goes_to_the_payer_who_pays_exactly_that(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    s = db.session.query(Subscription).one()
    s.activated_at = utcnow()
    db.session.commit()
    fs.subs["sub_new1"].update(status="past_due", current_period_end=epoch(utcnow() + timedelta(days=30)))
    fs.invoices["sub_new1"] = [{"id": "in_miss", "amount_due": 19845}]
    _webhook(client, "invoice.payment_failed", {"id": "in_miss", "subscription": "sub_new1", "amount_due": 19845})
    assert db.session.query(Message).filter_by(template="dunning").count() == 0
    mail = db.session.query(Message).filter_by(template="payer_failed", channel="email").one()
    assert mail.recipient == "pat@payer.test" and "mom@" not in mail.body_preview
    holder = db.session.query(Message).filter_by(template="payer_failed_account").one()
    assert holder.recipient == u.email and "/pay-for/" not in holder.body_preview and "/card/" not in holder.body_preview
    fix_token = re.search(r"/pay-for/([\w-]+)", mail.body_preview).group(1)
    fix = payer.find(fix_token)
    fs.decline = True
    r = _pay(client, fs, fix, fix_token, "pm_bad")
    assert b"card was declined" in r.data and not fix.completed_at
    fs.decline = False
    r = _pay(client, fs, fix, fix_token, "pm_good")
    assert b"$198.45 payment went through" in r.data
    assert fs.named("pay")[-1] == ("pay", "in_miss", "pm_good")
    assert len(fs.named("sub_create")) == 1
    _webhook(client, "invoice.paid", {"id": "in_miss", "subscription": "sub_new1", "amount_paid": 19845, "tax": 945})
    db.session.refresh(s)
    assert s.status == "active" and db.session.query(Payment).one().status == "paid"
    assert db.session.query(Message).filter_by(template="payer_recovered").one().recipient == "pat@payer.test"
    assert db.session.query(Message).filter_by(template="payment_recovered").count() == 0


def test_payer_can_stop_without_cancelling_the_membership(client, fs, family):
    u, alex, _ = family
    s = _sub(u, alex, fs)
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    url = payer.stop_url(link)
    path = url[url.index("/stop-paying/"):]
    assert b"Stop paying for" in client.get(path).data
    db.session.refresh(link)
    assert link.stopped_at is None  # opening the page does nothing
    assert b"stopped paying" in client.post(path).data
    db.session.refresh(s), db.session.refresh(link)
    assert s.status == "active" and s.cancel_requested_at is None and link.stopped_at
    assert fs.subs["sub_new1"]["cancel_at_period_end"] is True
    assert db.session.query(Message).filter_by(template="payer_stopped", recipient=u.email).count() == 1
    # someone else can take over before it runs out
    other, t2 = _link(u, alex, name="Sam", email="sam@second.test")
    _pay(client, fs, other, t2, "pm_sam")
    db.session.refresh(s)
    assert s.payer_link_id == other.id and s.status == "active"


def test_membership_ends_if_nobody_takes_over(client, fs, family):
    u, alex, _ = family
    s = _sub(u, alex, fs)
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    payer.stop(link)
    db.session.commit()
    _webhook(client, "customer.subscription.deleted", {"id": "sub_new1"})
    db.session.refresh(s)
    assert (s.status, s.cancel_reason) == ("cancelled", "payer_stopped")


@pytest.mark.parametrize("state", [{"pause_collection": {"behavior": "void"}}, {"cancel_at": 1999999999}])
def test_paused_or_ending_membership_is_not_moved(app, client, client_account, fs, family, state):
    u, alex, _ = family
    _sub(u, alex, fs)
    fs.subs["sub_old"].update(state)
    r = _admin(app).post(f"/ops/members/{u.id}", data={
        "action": "send_payer_link", "attendee_id": alex.id, "payer_name": "Pat",
        "payer_email": "pat@payer.test"}, follow_redirects=True)
    assert b"Link not sent" in r.data and db.session.query(PayerLink).count() == 0


def test_chosen_first_payment_date_and_family_rate(client, fs, family):
    from app.services.tzutil import today_local

    u, alex, robin = family
    _sub(u, robin, fs, sid="sub_sib")
    day = today_local() + timedelta(days=9)
    link, token = _link(u, alex, first_charge_on=day)
    html = client.get(f"/pay-for/{token}").data.decode()
    assert day.strftime("%B") in html and "$198.45" not in html  # the family rate, not the full price
    _pay(client, fs, link, token)
    s = db.session.query(Subscription).filter_by(attendee_id=alex.id).one()
    assert s.mrr_cents < 18900 and s.first_charge_at.date() in (day, day + timedelta(days=1))


# ---- faults at each step, races, and what the rest of the app does with it ---
def _ready(client, fs, link, token):
    _agree(client, token)
    return _save_card(fs, link)


def _fail_next_commit_after_create(monkeypatch, fs):
    """Stripe makes the subscription, then our save dies."""
    real = payer._save

    def boom(*a):
        monkeypatch.setattr(payer, "_save", real)
        raise RuntimeError("server died")
    monkeypatch.setattr(payer, "_save", boom)


def test_switch_survives_stripe_failing_to_create(client, fs, family):
    u, alex, _ = family
    s = _sub(u, alex, fs)
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    fs.fail_create = True
    with pytest.raises(RuntimeError):
        payer.finish(link, si)
    db.session.refresh(s)
    assert s.stripe_subscription_id == "sub_old" and "cancel_at_period_end" not in fs.subs["sub_old"]
    assert not fs.named("sub_cancel")  # the old membership carries on untouched
    fs.fail_create = False
    assert payer.finish(link, si) == "done"
    db.session.refresh(s)
    assert s.stripe_subscription_id == "sub_new1" and fs.subs["sub_old"]["status"] == "canceled"


@pytest.mark.parametrize("live", [True, False])
def test_crash_before_saving_is_adopted_not_repeated(client, fs, family, monkeypatch, live):
    u, alex, _ = family
    if live:
        _sub(u, alex, fs)
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    _fail_next_commit_after_create(monkeypatch, fs)
    with pytest.raises(RuntimeError):
        payer.finish(link, si)
    assert db.session.query(Subscription).filter_by(stripe_subscription_id="sub_new1").count() == 0
    # hours later: the agreed date is now too close for a fresh start
    monkeypatch.setattr(payer, "_lead_time", lambda: timedelta(hours=400))
    fs._keys.clear()  # Stripe forgets idempotency keys after a day
    assert payer.finish(link, si) == "done"
    assert len(fs.named("sub_create")) == 1
    assert db.session.query(Subscription).filter(Subscription.status.in_(payer.LIVE)).one().stripe_subscription_id == "sub_new1"


def test_unreachable_stripe_keeps_the_agreement(client, fs, family, monkeypatch):
    u, alex, _ = family
    _sub(u, alex, fs)
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    monkeypatch.setattr(fs.Subscription, "retrieve", staticmethod(lambda *a, **k: 1 / 0))
    with pytest.raises(payer.Unavailable):
        payer.finish(link, si)
    db.session.refresh(link)
    assert link.agreed and link.claimed_at is None


def test_old_subscription_is_retired_later_if_stripe_refuses_at_first(client, fs, family):
    u, alex, _ = family
    s = _sub(u, alex, fs)
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    fs.fail_cancel = True
    assert b"paying for" in client.get(f"/pay-for/{token}").data
    db.session.refresh(link), db.session.refresh(s)
    assert link.completed_at and not link.replaced_done_at and s.stripe_subscription_id == "sub_new1"
    assert len(payer.sweep()) == 1  # staff hear about it
    fs.fail_cancel = False
    assert payer.sweep() == [] and fs.subs["sub_old"]["status"] == "canceled"
    db.session.refresh(link)
    assert link.replaced_done_at and payer.finish(link, si) == "done"
    assert len(fs.named("sub_create")) == 1


def test_our_record_moves_before_the_old_one_is_cancelled(client, fs, family, monkeypatch):
    """Stripe's 'deleted' event can arrive the instant we cancel."""
    u, alex, _ = family
    s = _sub(u, alex, fs)
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    real, seen = fs.Subscription.cancel, []

    def cancel(i, **kw):
        seen.append(db.session.query(Subscription.stripe_subscription_id).filter_by(id=s.id).scalar())
        _webhook(client, "customer.subscription.deleted", {"id": i})
        return real(i, **kw)
    monkeypatch.setattr(fs.Subscription, "cancel", staticmethod(cancel))
    payer.finish(link, si)
    db.session.refresh(s)
    assert seen == ["sub_new1"] and s.status == "active"


def test_membership_started_elsewhere_while_stripe_was_working(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    fs.after_create = lambda: _sub(u, alex, fs, sid="sub_mom")
    assert payer.finish(link, si) == "stale"
    assert db.session.query(Subscription).one().stripe_subscription_id == "sub_mom"
    assert fs.subs["sub_new1"]["status"] == "canceled"  # the payer isn't left paying


def test_link_cancelled_by_staff_while_stripe_was_working(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)

    def revoke():
        payer.revoke_open(alex.id)
        db.session.commit()
    fs.after_create = revoke
    payer.finish(link, si)
    assert db.session.query(Subscription).count() == 0 and fs.subs["sub_new1"]["status"] == "canceled"


def test_crashed_then_replaced_link_leaves_nothing_charging(client, fs, family, monkeypatch):
    u, alex, _ = family
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    _fail_next_commit_after_create(monkeypatch, fs)
    with pytest.raises(RuntimeError):
        payer.finish(link, si)
    _link(u, alex, name="Sam", email="sam@second.test")
    payer.sweep()
    assert fs.subs["sub_new1"]["status"] == "canceled"


def test_account_holders_start_steps_back_if_payer_got_there(client, fs, family, monkeypatch):
    from app.services import billing

    u, alex, _ = family
    real = billing.family_price_cents

    def slow(*a):  # the payer finishes while this one is mid-way
        _sub(u, alex, sid="sub_payer")
        return real(*a)
    monkeypatch.setattr(billing, "family_price_cents", slow)
    with pytest.raises(billing.ActivationError):
        billing.activate_subscription(alex)
    db.session.commit()
    assert db.session.query(Subscription).one().stripe_subscription_id == "sub_payer"
    assert not fs.named("sub_create")


def test_subscriptions_are_made_on_a_version_every_later_change_accepts(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    assert fs.subs["sub_new1"]["made_with"] == "2019-09-09"


def test_stop_then_cancel_never_brings_the_card_back(client, fs, family):
    from app.services import billing

    u, alex, _ = family
    s = _sub(u, alex, fs)
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    fs.invoices["sub_new1"] = [{"id": "in_draft", "status": "draft"}]
    payer.stop(link)
    db.session.commit()
    assert ("inv_modify", "in_draft", False) in fs.calls  # stopping just after renewal
    before = len(fs.calls)
    db.session.refresh(s)
    assert billing.cancel_after_next_charge(s) is None
    billing.cancel_subscription(s, reason="moving")
    assert len(fs.calls) == before and s.cancel_effective_at == s.current_period_end


def test_no_switch_while_this_months_charge_is_processing(client, fs, family):
    u, alex, _ = family
    _sub(u, alex, fs)
    fs.invoices["sub_old"] = [{"id": "in_d", "status": "draft"}]
    _, token = _link(u, alex)
    assert b"being processed right now" in client.get(f"/pay-for/{token}").data


def test_takeover_after_a_failed_first_charge_unblocks_booking(client, fs, family):
    from app.services.billing import past_due_block

    u, alex, _ = family
    s = _sub(u, alex, fs, status="past_due")
    s.activated_at = None
    db.session.commit()
    assert past_due_block(alex) == "account"
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    db.session.refresh(s)
    assert s.status == "pending" and past_due_block(alex) is None


def test_missed_payment_only_blocks_its_own_member(app, client, fs, family):
    from app.services.billing import past_due_block

    u, alex, robin = family
    mine = _sub(u, robin, fs, sid="sub_sib")
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    s = db.session.query(Subscription).filter_by(attendee_id=alex.id).one()
    s.status = "past_due"
    db.session.commit()
    assert past_due_block(alex) == "payer" and past_due_block(robin) is None
    c = app.test_client()
    u.set_password("pw")
    db.session.commit()
    c.post("/portal/login", data={"email": u.email, "password": "pw"})
    page = c.get("/portal/", follow_redirects=True).data
    assert b"Alex" in page and b"/portal/card/" not in page
    s.status, mine.status = "active", "past_due"
    db.session.commit()
    assert past_due_block(alex) is None and past_due_block(robin) == "account"


def test_resend_with_a_first_payment_date(app, client, client_account, fs, family):
    from app.services.tzutil import today_local

    u, alex, _ = family
    day = today_local() + timedelta(days=9)
    link, _ = _link(u, alex, first_charge_on=day)
    r = _admin(app).post(f"/ops/members/{u.id}", data={"action": "resend_payer_link", "link_id": link.id})
    assert r.status_code == 302
    db.session.refresh(link)
    new = db.session.query(PayerLink).filter_by(revoked_at=None).one()
    assert link.revoked_at and new.first_charge_on == day and new.email == link.email


def test_trial_auto_start_waits_for_the_payer(client, fs, family):
    from types import SimpleNamespace

    from app.blueprints import ops

    u, alex, _ = family
    _link(u, alex)
    assert payer.has_open(alex.id)
    fn = next(f for n, f in vars(ops).items() if callable(f) and "vaulted card" in (getattr(f, "__doc__", "") or ""))
    from flask import current_app
    with current_app.test_request_context():
        assert fn(SimpleNamespace(attendee=alex, first_charge_on=None, class_instance=None)) is False
    assert db.session.query(Subscription).count() == 0


def test_challenge_reminder_goes_to_the_payer(client, fs, family):
    from app.services import billing

    u, alex, _ = family
    s = _sub(u, alex, fs, challenge_key="c1", first_charge_at=utcnow() + timedelta(days=10))
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    db.session.refresh(s)
    assert s.pre_charge_reminder_sent_at is None
    billing._send_pre_charge_reminder(s)
    m = db.session.query(Message).filter_by(template="payer_reminder").one()
    assert m.recipient == "pat@payer.test" and "/stop-paying/" in m.body_preview and s.pre_charge_reminder_sent_at


def _missed(client, fs, family, invoices, **sub_state):
    u, alex, _ = family
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    s = db.session.query(Subscription).one()
    s.activated_at = utcnow()
    fs.subs["sub_new1"].update(status="past_due", current_period_end=epoch(utcnow() + timedelta(days=30)))
    fs.invoices["sub_new1"] = invoices
    for k, v in sub_state.items():
        setattr(s, k, v)
    db.session.commit()
    payer.payment_failed(s)
    db.session.commit()
    mail = db.session.query(Message).filter_by(template="payer_failed", channel="email").one()
    token = re.search(r"/pay-for/([\w-]+)", mail.body_preview).group(1)
    return s, payer.find(token), token


def test_missed_payment_can_be_fixed_during_a_notice_period(client, fs, family):
    s, fix, token = _missed(client, fs, family, [{"id": "in_1", "amount_due": 19845}], cancel_requested_at=utcnow())
    _pay(client, fs, fix, token, "pm_good")
    assert fix.completed_at and fs.named("pay") == [("pay", "in_1", "pm_good")]


def test_fix_link_survives_until_someone_else_really_takes_over(client, fs, family):
    u, alex, _ = family
    s, fix, token = _missed(client, fs, family, [{"id": "in_1", "amount_due": 19845}])
    sam, sam_token = _link(u, alex, name="Sam", email="sam@second.test")
    assert client.get(f"/pay-for/{token}").status_code == 200
    _pay(client, fs, sam, sam_token, "pm_sam")
    assert client.get(f"/pay-for/{token}").status_code == 410


def test_repair_never_pays_twice_and_says_what_is_left(client, fs, family, monkeypatch):
    s, fix, token = _missed(client, fs, family, [{"id": "in_1", "amount_due": 19845}, {"id": "in_2", "amount_due": 10000}])
    fs.decline = "in_2"
    page = _pay(client, fs, fix, token, "pm_a").data.decode()
    assert "still unpaid" in page and "Save card and pay $100" in page
    fs.decline = False
    # paid at Stripe, then we crash before saving
    _agree(client, token)
    si = _save_card(fs, fix, "pm_b")
    real = payer.revoke_open
    monkeypatch.setattr(payer, "revoke_open", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        payer.finish(fix, si)
    monkeypatch.setattr(payer, "revoke_open", real)
    assert payer.finish(fix, si) == "done"
    assert [c[1] for c in fs.named("pay")] == ["in_1", "in_2", "in_2"]


def test_late_payment_on_the_replaced_subscription_is_still_recorded(client, fs, family):
    u, alex, _ = family
    s = _sub(u, alex, fs)
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    db.session.refresh(s)
    ends = s.current_period_end
    _webhook(client, "invoice.paid", {"id": "in_late", "subscription": "sub_old", "amount_paid": 19845, "tax": 945,
                                      "period_end": 1})
    db.session.refresh(s)
    assert db.session.query(Payment).one().subscription_id == s.id and s.current_period_end == ends


def test_stopping_keeps_the_link_already_sent_to_the_next_payer(client, fs, family):
    u, alex, _ = family
    _sub(u, alex, fs)
    link, token = _link(u, alex)
    _pay(client, fs, link, token)
    _, sam_token = _link(u, alex, name="Sam", email="sam@second.test")
    payer.stop(link)
    db.session.commit()
    assert client.get(f"/pay-for/{sam_token}").status_code == 200


def test_staff_hear_when_a_closed_page_ends_in_nothing(client, fs, family):
    u, alex, _ = family
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    s = _sub(u, alex, fs)
    _si_event(client, fs, si)
    (line,) = payer.sweep()
    assert "didn't start" in line
    s.status = "cancelled"
    db.session.commit()
    _pay(client, fs, link, token)  # they come back and it works
    assert link.completed_at and payer.sweep() == []


def test_lost_confirmation_email_is_sent_later(client, fs, family, monkeypatch):
    u, alex, _ = family
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    real = payer._confirm
    monkeypatch.setattr(payer, "_confirm", lambda l: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        payer.finish(link, si)
    monkeypatch.setattr(payer, "_confirm", real)
    assert b"emailed the details" not in client.get(f"/pay-for/{token}").data
    db.session.refresh(link)
    link.completed_at -= timedelta(minutes=20)
    db.session.commit()
    assert payer.sweep() == [] and payer.sweep() == []
    assert db.session.query(Message).filter_by(template="payer_confirmed").count() == 1


def test_agreement_set_aside_by_a_parallel_request(client, fs, family, monkeypatch):
    u, alex, _ = family
    link, token = _link(u, alex)
    si = _ready(client, fs, link, token)
    real = payer._claim

    def claim(l):
        l.agreed = None
        db.session.commit()
        return real(l)
    monkeypatch.setattr(payer, "_claim", claim)
    assert payer.finish(link, si) == "not_ready"
    db.session.refresh(link)
    assert link.claimed_at is None and not fs.named("sub_create")


@pytest.mark.parametrize("now", [True, False])
def test_cancel_follows_a_switch_that_lands_mid_way(client, fs, family, monkeypatch, now):
    from app.services import billing

    u, alex, _ = family
    s = _sub(u, alex, fs)
    fs.subs["sub_pat"] = Obj(id="sub_pat", status="trialing")
    real = {n: getattr(fs.Subscription, n) for n in ("cancel", "modify")}

    def during(name):
        def call(i, **kw):
            if i == "sub_old":
                db.session.execute(db.text("update subscriptions set stripe_subscription_id='sub_pat'"))
                return fs.subs[i]
            return real[name](i, **kw)
        return staticmethod(call)
    for n in real:
        monkeypatch.setattr(fs.Subscription, n, during(n))
    billing.cancel_subscription(s, reason="moving", immediate=now)
    db.session.commit()
    if now:
        assert fs.subs["sub_pat"]["status"] == "canceled"
    else:
        assert fs.subs["sub_pat"]["cancel_at"] == epoch(s.cancel_effective_at.replace(microsecond=0))
    assert s.stripe_subscription_id == "sub_pat"


def test_resend_does_not_claim_a_send_while_waiting_for_the_payer(app, client, client_account, fs, family, monkeypatch):
    from app.blueprints import ops

    u, alex, _ = family
    monkeypatch.setattr(ops, "_post_class_followup", lambda *a, **k: False)
    from app.models import Booking
    from test_pass1_e2e import _first_instance
    b = Booking(client_account_id=1, attendee_id=alex.id, class_instance_id=_first_instance(client_account).id,
                kind="trial", status="attended")
    db.session.add(b)
    db.session.commit()
    r = _admin(app).post(f"/ops/members/{u.id}", data={"action": "resend_membership_email", "booking_id": b.id},
                         follow_redirects=True)
    assert b"re-sent" not in r.data
