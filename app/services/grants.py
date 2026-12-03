"""Free access without Stripe: plans given by the operator, one-time vouchers, blocked accounts.

- AccessGrant: "this company gets plan X until date Y". Used by the admin page and by vouchers.
- PromoCode: a voucher (e.g. PILOT-7KQ2). One use per voucher, one voucher per company,
  optionally only for one e-mail address.
- AccountBlock: the operator blocks a company (abuse, unpaid, ...).
"""
from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.tables import AccessGrant, AccountBlock, AuditLog, Organization, PromoCode, PromoRedemption, SessionToken, User
from app.services import audit

GRANT_PLANS = ("start", "business", "pro")
RANK = {"free": 0, "start": 1, "business": 2, "pro": 3, "unlimited": 9}
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I: easy to type


class GrantError(ValueError):
    """Shown to the user as is (German)."""


def _aware(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


# ------------------------------------------------------------------ free access
def active_grant(db: Session, org_id: int, now: datetime | None = None) -> AccessGrant | None:
    """The best grant that is running right now (highest plan, then latest end)."""
    now = now or datetime.now(UTC)
    rows = db.scalars(select(AccessGrant).where(AccessGrant.organization_id == org_id,
                                                AccessGrant.revoked_at.is_(None)))
    running = [g for g in rows if _aware(g.ends_at) > now]
    if not running:
        return None
    return max(running, key=lambda g: (RANK.get(g.plan, 0), _aware(g.ends_at)))


def grant(db: Session, org: Organization, plan: str, *, days: int | None = None, until: datetime | None = None,
          note: str = "", source: str = "admin", promo_code_id: int | None = None,
          by: str | None = None) -> AccessGrant:
    """Give a plan for free. With days, it continues after a running grant of the same plan."""
    if plan not in GRANT_PLANS:
        raise GrantError("Unbekannter Tarif.")
    now = datetime.now(UTC)
    if until is None:
        if not days or days < 1 or days > 3660:
            raise GrantError("Bitte eine Dauer zwischen 1 Tag und 10 Jahren angeben.")
        current = active_grant(db, org.id)
        start = _aware(current.ends_at) if current and current.plan == plan else now
        until = start + timedelta(days=days)
    until = _aware(until)
    if until <= now:
        raise GrantError("Das Enddatum muss in der Zukunft liegen.")
    g = AccessGrant(organization_id=org.id, plan=plan, ends_at=until, note=note.strip()[:200], source=source,
                    promo_code_id=promo_code_id)
    db.add(g)
    audit.log(db, org.id, "access_granted", plan=plan, until=until.date().isoformat(), source=source,
              note=g.note or None, by=by)
    db.commit()
    return g


def revoke(db: Session, grant_id: int, by: str | None = None) -> AccessGrant | None:
    g = db.get(AccessGrant, grant_id)
    if g is None or g.revoked_at is not None:
        return g
    g.revoked_at = datetime.now(UTC)
    audit.log(db, g.organization_id, "access_revoked", plan=g.plan, by=by)
    db.commit()
    return g


# ------------------------------------------------------------------ vouchers
def normalize(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum() or ch == "-").strip("-")


def new_code(prefix: str = "PILOT") -> str:
    prefix = normalize(prefix)[:12] or "CODE"
    return f"{prefix}-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))


def create_code(db: Session, plan: str, days: int, *, code: str = "", prefix: str = "PILOT", email: str = "",
                valid_days: int | None = 60, note: str = "") -> PromoCode:
    if plan not in GRANT_PLANS:
        raise GrantError("Unbekannter Tarif.")
    if days < 1 or days > 730:
        raise GrantError("Bitte eine Dauer zwischen 1 und 730 Tagen angeben.")
    if code.strip():  # chosen by hand
        code = normalize(code)
        if len(code) < 4:
            raise GrantError("Der Code ist zu kurz (mindestens 4 Zeichen).")
        if find_code(db, code):
            raise GrantError("Diesen Code gibt es schon.")
    else:  # generated: try again in the rare case it already exists
        code = new_code(prefix)
        while find_code(db, code):
            code = new_code(prefix)
    valid_until = datetime.now(UTC) + timedelta(days=valid_days) if valid_days else None
    pc = PromoCode(code=code, plan=plan, days=days, email=email.strip().lower(), note=note.strip()[:200],
                   valid_until=valid_until)
    db.add(pc)
    db.commit()
    return pc


def find_code(db: Session, code: str) -> PromoCode | None:
    code = normalize(code)
    return db.scalar(select(PromoCode).where(PromoCode.code == code)) if code else None


def redemption(db: Session, pc: PromoCode) -> PromoRedemption | None:
    return db.scalar(select(PromoRedemption).where(PromoRedemption.promo_code_id == pc.id))


def check_code(db: Session, code: str, email: str = "", org_id: int | None = None) -> PromoCode:
    """The voucher if it can be used, else GrantError with a German message. Does not use it."""
    pc = find_code(db, code)
    if pc is None or pc.disabled:
        raise GrantError("Dieser Gutschein ist ungültig.")
    if redemption(db, pc):
        raise GrantError("Dieser Gutschein wurde bereits eingelöst.")
    if pc.valid_until and _aware(pc.valid_until) < datetime.now(UTC):
        raise GrantError("Dieser Gutschein ist abgelaufen.")
    if pc.email and email and pc.email != email.strip().lower():
        raise GrantError("Dieser Gutschein ist für eine andere E-Mail-Adresse reserviert.")
    if org_id is not None and db.scalar(select(PromoRedemption).where(PromoRedemption.organization_id == org_id)):
        raise GrantError("Für deine Firma wurde schon ein Gutschein eingelöst.")
    return pc


def redeem(db: Session, code: str, org: Organization, email: str) -> AccessGrant:
    """Use a voucher for a company. email = the address of the person redeeming it."""
    pc = check_code(db, code, email=email, org_id=org.id)
    if pc.email and pc.email != email.strip().lower():
        raise GrantError("Dieser Gutschein ist für eine andere E-Mail-Adresse reserviert.")
    db.add(PromoRedemption(promo_code_id=pc.id, organization_id=org.id))
    db.flush()
    audit.log(db, org.id, "voucher_redeemed", code=pc.code)
    return grant(db, org, pc.plan, days=pc.days, note=f"Gutschein {pc.code}", source="code", promo_code_id=pc.id)


def label(pc: PromoCode) -> str:
    months = pc.days // 30 if pc.days % 30 == 0 else None
    span = f"{months} {'Monat' if months == 1 else 'Monate'}" if months else f"{pc.days} Tage"
    from app.services.billing import PLANS
    return f"{span} {PLANS[pc.plan].name} gratis"


# ------------------------------------------------------------------ blocked accounts
def is_blocked(db: Session, org_id: int) -> bool:
    return db.get(AccountBlock, org_id) is not None


def block(db: Session, org: Organization, reason: str = "", by: str | None = None) -> None:
    if db.get(AccountBlock, org.id) is None:
        db.add(AccountBlock(organization_id=org.id, reason=reason.strip()[:200]))
        user_ids = select(User.id).where(User.organization_id == org.id)
        db.execute(delete(SessionToken).where(SessionToken.user_id.in_(user_ids)))  # logs everyone out
        audit.log(db, org.id, "account_blocked", reason=reason.strip() or None, by=by)
        db.commit()


def unblock(db: Session, org: Organization, by: str | None = None) -> None:
    row = db.get(AccountBlock, org.id)
    if row is not None:
        db.delete(row)
        audit.log(db, org.id, "account_unblocked", by=by)
        db.commit()


# ------------------------------------------------------------------ overview for the admin page
def overview(db: Session) -> list[dict]:
    """One row per company, newest first."""
    from sqlalchemy import func

    from app.core.tables import Subscription
    from app.services import billing
    rows = []
    for org in db.scalars(select(Organization).order_by(Organization.created_at.desc())):
        users = list(db.scalars(select(User).where(User.organization_id == org.id, User.role != "removed")))
        owner = next((u for u in users if u.role == "owner"), users[0] if users else None)
        last = db.scalar(select(func.max(AuditLog.created_at)).where(AuditLog.organization_id == org.id,
                                                                     AuditLog.action.in_(("login",
                                                                                          "account_created"))))
        sub = db.scalar(select(Subscription).where(Subscription.organization_id == org.id))
        g = active_grant(db, org.id)
        plan = billing.effective_plan(db, org)
        if sub is not None and billing.has_paid_plan(sub) and plan.key == sub.plan:
            source, until = "Stripe", _aware(sub.current_period_end)
        elif g is not None and plan.key == g.plan:
            source, until = ("Gutschein" if g.source == "code" else "Freigeschaltet"), _aware(g.ends_at)
        elif sub is not None and billing.in_trial(sub):
            source, until = "Test", _aware(sub.trial_ends_at)
        else:
            source, until = "", None
        rows.append({"org": org, "owner": owner, "users": len(users), "plan": plan, "source": source,
                     "until": until, "created": _aware(org.created_at),
                     "last_login": _aware(last),
                     "invoices": billing.inbound_used(db, org.id), "blocked": is_blocked(db, org.id),
                     "stripe_status": sub.status if sub else ""})
    return rows
