"""Operator page: all companies, free access, vouchers, blocking.

Only for the e-mail addresses in ADMIN_EMAILS. Everyone else gets 404, as if the page did not exist.
"""
from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import page, require_user
from app.core.config import settings
from app.core.db import get_db
from app.core.tables import AccessGrant, AuditLog, Organization, PromoCode, PromoRedemption, User
from app.services import billing, grants

router = APIRouter(prefix="/admin")

DURATIONS = [(14, "14 Tage"), (30, "1 Monat"), (90, "3 Monate"), (180, "6 Monate"), (365, "1 Jahr")]
ACTIONS = {"account_created": "Konto angelegt", "login": "Anmeldung", "access_granted": "Freigeschaltet",
           "access_revoked": "Freischaltung entzogen", "voucher_redeemed": "Gutschein eingelöst",
           "account_blocked": "Gesperrt", "account_unblocked": "Entsperrt", "terms_accepted": "AGB akzeptiert"}


def require_admin(user: User = Depends(require_user)) -> User:
    if user.email.lower() not in settings.admin_emails:
        raise HTTPException(404)
    return user


def _back(url: str, error: str = "", msg: str = "") -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if error:
        return RedirectResponse(f"{url}{sep}error={quote(error)}", 303)
    return RedirectResponse(f"{url}{sep}ok={quote(msg)}" if msg else url, 303)


def _org(db: Session, org_id: int) -> Organization:
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404)
    return org


@router.get("", response_class=HTMLResponse)
def accounts(request: Request, q: str = "", admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    rows = grants.overview(db)
    total = len(rows)
    paying = sum(1 for r in rows if r["source"] == "Stripe")
    q = q.strip().lower()
    if q:
        rows = [r for r in rows if q in r["org"].name.lower() or (r["owner"] and q in r["owner"].email.lower())]
    return page(request, "admin.html", admin, rows=rows, q=q, total=total, paying=paying,
                billing_enabled=settings.billing_enabled, nav="admin", tab="accounts")


@router.get("/firma/{org_id}", response_class=HTMLResponse)
def company(request: Request, org_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    org = _org(db, org_id)
    row = next(r for r in grants.overview(db) if r["org"].id == org.id)
    users = db.scalars(select(User).where(User.organization_id == org.id).order_by(User.id))
    history = db.scalars(select(AccessGrant).where(AccessGrant.organization_id == org.id)
                         .order_by(AccessGrant.created_at.desc()))
    events = db.scalars(select(AuditLog).where(AuditLog.organization_id == org.id,
                                               AuditLog.action.in_(list(ACTIONS)))
                        .order_by(AuditLog.created_at.desc()).limit(30))
    now = datetime.now(UTC)
    history = [{"g": g, "running": g.revoked_at is None and grants._aware(g.ends_at) > now} for g in history]
    return page(request, "admin_firma.html", admin, r=row, org=org, users=list(users), history=history,
                events=list(events), ACTIONS=ACTIONS, DURATIONS=DURATIONS, PLANS=billing.PLANS,
                GRANT_PLANS=grants.GRANT_PLANS, nav="admin", tab="accounts",
                error=request.query_params.get("error", ""), ok=request.query_params.get("ok", ""))


@router.post("/firma/{org_id}/freischalten")
def give(org_id: int, plan: str = Form(...), days: str = Form(""), until: str = Form(""), note: str = Form(""),
         admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    org = _org(db, org_id)
    url = f"/admin/firma/{org.id}"
    try:
        end = None
        if until.strip():  # a fixed date wins over the duration; the access ends at the end of that day
            end = datetime.fromisoformat(until.strip()).replace(hour=23, minute=59, tzinfo=UTC)
        g = grants.grant(db, org, plan, days=int(days) if days.strip() and end is None else None, until=end,
                         note=note, by=admin.email)
    except (grants.GrantError, ValueError) as exc:
        return _back(url, error=str(exc) if isinstance(exc, grants.GrantError) else "Ungültiges Datum.")
    billing.release_held(db, org)  # invoices held over the limit are processed now
    return _back(url, msg=f"{billing.PLANS[g.plan].name} freigeschaltet bis {g.ends_at:%d.%m.%Y}.")


@router.post("/freischaltung/{grant_id}/entziehen")
def take_back(grant_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    g = grants.revoke(db, grant_id, by=admin.email)
    if g is None:
        raise HTTPException(404)
    return _back(f"/admin/firma/{g.organization_id}", msg="Freischaltung entzogen.")


@router.post("/firma/{org_id}/sperren")
def lock(org_id: int, reason: str = Form(""), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    org = _org(db, org_id)
    if org.id == admin.organization_id:
        return _back(f"/admin/firma/{org.id}", error="Die eigene Firma kann nicht gesperrt werden.")
    grants.block(db, org, reason, by=admin.email)
    return _back(f"/admin/firma/{org.id}", msg="Konto gesperrt. Alle Nutzer wurden abgemeldet.")


@router.post("/firma/{org_id}/entsperren")
def unlock(org_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    org = _org(db, org_id)
    grants.unblock(db, org, by=admin.email)
    return _back(f"/admin/firma/{org.id}", msg="Konto entsperrt.")


# ------------------------------------------------------------------ vouchers
@router.get("/gutscheine", response_class=HTMLResponse)
def codes(request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    now = datetime.now(UTC)
    items = []
    for pc in db.scalars(select(PromoCode).order_by(PromoCode.created_at.desc())):
        red = grants.redemption(db, pc)
        org = db.get(Organization, red.organization_id) if red else None
        if pc.disabled:
            state = "Deaktiviert"
        elif red:
            state = "Eingelöst"
        elif pc.valid_until and grants._aware(pc.valid_until) < now:
            state = "Abgelaufen"
        else:
            state = "Offen"
        items.append({"pc": pc, "state": state, "org": org, "redeemed": red.created_at if red else None,
                      "label": grants.label(pc)})
    new = db.get(PromoCode, int(request.query_params["neu"])) if request.query_params.get("neu", "").isdigit() else None
    return page(request, "admin_gutscheine.html", admin, items=items, new=new, DURATIONS=DURATIONS,
                new_label=grants.label(new) if new else "",
                PLANS=billing.PLANS, GRANT_PLANS=grants.GRANT_PLANS, base=settings.base_url.rstrip("/"),
                nav="admin", tab="codes", error=request.query_params.get("error", ""))


@router.post("/gutscheine")
def create(plan: str = Form(...), days: int = Form(...), code: str = Form(""), prefix: str = Form("PILOT"),
           email: str = Form(""), valid_days: str = Form("60"), note: str = Form(""),
           admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    try:
        pc = grants.create_code(db, plan, days, code=code, prefix=prefix, email=email, note=note,
                                valid_days=int(valid_days) if valid_days.strip() else None)
    except (grants.GrantError, ValueError) as exc:
        return _back("/admin/gutscheine", error=str(exc) if isinstance(exc, grants.GrantError) else "Ungültige Angabe.")
    return _back(f"/admin/gutscheine?neu={pc.id}")


@router.post("/gutscheine/{code_id}/deaktivieren")
def disable(code_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    pc = db.get(PromoCode, code_id)
    if pc is None:
        raise HTTPException(404)
    if db.scalar(select(PromoRedemption).where(PromoRedemption.promo_code_id == pc.id)) is None:
        pc.disabled = True
        db.commit()
    return _back("/admin/gutscheine")
