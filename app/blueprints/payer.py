"""Pages for someone who pays for a member but has no account here.
All the rules live in services/payer.py."""
import logging

from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    make_response,
    render_template,
    request,
)

from ..extensions import db, limiter
from ..models import AttendeeProfile, PayerLink
from ..services import payer, stripe_service
from ..services.signed_links import read_token
from ..services.tax import fmt_cents

bp = Blueprint("payer", __name__)
log = logging.getLogger(__name__)


def _render(template: str, status: int = 200, **ctx):
    """Private pages: no ad or analytics tags (they'd be sent the link), no
    caching, and the address is never passed to other sites."""
    resp = make_response(render_template(template, no_tracking=True, fmt=fmt_cents, **ctx), status)
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


def _page(link: PayerLink, state: str, status: int = 200, **ctx):
    kid = db.session.get(AttendeeProfile, link.attendee_id)
    return _render("payer/page.html", status, link=link, kid=kid, state=state, **ctx)


@bp.get("/pay-for/<token>")
@limiter.limit("60/hour")
def page(token: str):
    link = payer.find(token) or abort(404)
    notice = None
    if link.agreed and not link.completed_at and not link.revoked_at and stripe_service.is_configured():
        # Back from Stripe, or reopened after closing the tab at that point.
        try:
            result = payer.finish(link, link.stripe_setup_intent_id)
        except payer.Busy:
            return _page(link, "busy")
        except Exception:  # noqa: BLE001
            db.session.rollback()
            log.exception("payer link %s: could not finish", link.id)
            if link.completed_at:  # only the tidying-up failed; it is retried
                return _page(link, "done", q=link.agreed)
            return _page(link, "busy", trouble=True)
        notice = {
            "stale": "Something about the membership changed, so nothing was started or charged. "
                     "Please check the details below and confirm again.",
            "declined": "That card was declined. The amount below is what's still unpaid. Please try another card.",
        }.get(result)
    if link.completed_at:
        return _page(link, "done", q=link.agreed)
    if not payer.is_open(link):
        return _page(link, "closed", 410)
    if not stripe_service.is_configured():
        return _page(link, "unavailable")
    try:
        q = payer.quote(link)
    except payer.PayerError as exc:
        return _page(link, "message", message=str(exc))
    return _page(
        link, "form", q=q, seen=payer.fingerprint(q), token=token, notice=notice,
        client_secret=payer.prepare_card(link),
        stripe_publishable_key=current_app.config["STRIPE_PUBLISHABLE_KEY"],
    )


@bp.post("/pay-for/<token>/agree")
@limiter.limit("30/hour")
def agree(token: str):
    link = payer.find(token) or abort(404)
    if not payer.is_open(link):
        return jsonify(ok=False), 410
    try:
        ok = payer.agree(link, request.form.get("seen", ""), request.remote_addr)
    except payer.PayerError:
        ok = False
    db.session.commit()
    return jsonify(ok=ok), 200 if ok else 409


@bp.route("/stop-paying/<token>", methods=["GET", "POST"])
@limiter.limit("30/hour")
def stop_paying(token: str):
    link_id = read_token(token, payer.SALT_STOP, max_age=payer.STOP_MAX_AGE)
    link = db.session.get(PayerLink, link_id) if link_id else None
    if link is None:
        abort(404)
    kid = db.session.get(AttendeeProfile, link.attendee_id)
    if request.method == "POST":
        try:
            ends = payer.stop(link)
            db.session.commit()
        except Exception:  # noqa: BLE001
            db.session.rollback()
            log.exception("payer stop failed (link=%s)", link_id)
            return _render("payer/stop.html", 502, link=link, kid=kid, state="failed")
        return _render("payer/stop.html", link=link, kid=kid, ends=ends,
                       state="stopped" if link.stopped_at else "none")
    return _render("payer/stop.html", link=link, kid=kid,
                   state="stopped" if link.stopped_at else "ask", ends=None)
