"""Admin page: free access without Stripe, one-time vouchers, blocking accounts."""
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.main import app
from app.core.config import settings
from app.core.db import SessionLocal
from app.core.tables import AccessGrant, Organization, SentNotification, Subscription, User
from app.services import accounts, billing, grants, notify, outbox

PW = "geheim12345!"


@pytest.fixture
def billing_on(monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_123")


@pytest.fixture
def admin(monkeypatch):
    mail = f"chef-{uuid.uuid4().hex[:6]}@erechnungagent.de"
    with SessionLocal() as db:
        accounts.register(db, "Betreiber", mail, PW)
    monkeypatch.setattr(settings, "admin_emails", (mail,))
    c = TestClient(app)
    c.post("/anmelden", data={"email": mail, "password": PW})
    return c


def _company(name="Malerbetrieb Kraus"):
    mail = f"kraus-{uuid.uuid4().hex[:6]}@example.de"
    with SessionLocal() as db:
        user = accounts.register(db, name, mail, PW)
        return user.organization_id, mail


def _end_trial(org_id):
    with SessionLocal() as db:
        sub = db.scalar(select(Subscription).where(Subscription.organization_id == org_id))
        sub.trial_ends_at = datetime.now(UTC) - timedelta(days=1)
        db.commit()


def _plan(org_id):
    with SessionLocal() as db:
        return billing.effective_plan(db, db.get(Organization, org_id)).key


# ------------------------------------------------------------------ access
def test_admin_page_is_invisible_to_others(admin):
    _, mail = _company()
    other = TestClient(app)
    other.post("/anmelden", data={"email": mail, "password": PW})
    assert other.get("/admin").status_code == 404
    assert TestClient(app).get("/admin", follow_redirects=False).status_code in (303, 307, 401)
    assert "Admin" not in other.get("/eingang").text.split("<main")[0]
    r = admin.get("/admin")
    assert r.status_code == 200 and "Malerbetrieb Kraus" in r.text and 'noindex' in r.text


# ------------------------------------------------------------------ free access
def test_grant_gives_plan_and_extends(billing_on, admin):
    org_id, _ = _company()
    _end_trial(org_id)
    assert _plan(org_id) == "free"
    r = admin.post(f"/admin/firma/{org_id}/freischalten", data={"plan": "pro", "days": "30", "note": "Pilot"})
    assert r.status_code == 200 and "Pro freigeschaltet" in r.text
    assert _plan(org_id) == "pro"
    admin.post(f"/admin/firma/{org_id}/freischalten", data={"plan": "pro", "days": "30"})
    with SessionLocal() as db:
        g = grants.active_grant(db, org_id)
        assert (grants._aware(g.ends_at) - datetime.now(UTC)).days >= 59  # continues after the first month
    # taking it back
    admin.post(f"/admin/freischaltung/{g.id}/entziehen")
    with SessionLocal() as db:
        for row in db.scalars(select(AccessGrant).where(AccessGrant.organization_id == org_id)):
            grants.revoke(db, row.id)
    assert _plan(org_id) == "free"


def test_grant_until_date_and_errors(billing_on, admin):
    org_id, _ = _company()
    day = (datetime.now(UTC) + timedelta(days=10)).date().isoformat()
    admin.post(f"/admin/firma/{org_id}/freischalten", data={"plan": "start", "until": day})
    with SessionLocal() as db:
        assert grants._aware(grants.active_grant(db, org_id).ends_at).date().isoformat() == day
    past = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    r = admin.post(f"/admin/firma/{org_id}/freischalten", data={"plan": "start", "until": past})
    assert "Zukunft" in r.text


def test_trial_is_not_downgraded_by_smaller_grant(billing_on):
    org_id, _ = _company()
    with SessionLocal() as db:
        grants.grant(db, db.get(Organization, org_id), "start", days=30)
    assert _plan(org_id) == "business"  # the trial (Business) is better than Start


# ------------------------------------------------------------------ vouchers
def test_voucher_link_and_single_use(billing_on, admin):
    r = admin.post("/admin/gutscheine", data={"plan": "business", "days": "90", "prefix": "pilot"})
    assert "registrieren?code=PILOT-" in r.text
    with SessionLocal() as db:
        code = db.scalars(select(grants.PromoCode).order_by(grants.PromoCode.id.desc())).first().code
    # just opening the link uses nothing
    page = TestClient(app).get(f"/registrieren?code={code.lower()}")
    assert "3 Monate Business gratis" in page.text
    mail = f"neu-{uuid.uuid4().hex[:6]}@example.de"
    c = TestClient(app)
    c.post("/registrieren", data={"company": "Bäckerei Schön", "email": mail, "password": PW, "accept": "on",
                                  "code": code})
    with SessionLocal() as db:
        org_id = db.scalar(select(User).where(User.email == mail)).organization_id
        g = grants.active_grant(db, org_id)
        assert g.plan == "business" and g.source == "code"
    _end_trial(org_id)
    assert _plan(org_id) == "business"
    # second use: refused, but the person can still register
    again = TestClient(app).get(f"/registrieren?code={code}")
    assert "bereits eingelöst" in again.text
    mail2 = f"neu-{uuid.uuid4().hex[:6]}@example.de"
    r = TestClient(app).post("/registrieren", data={"company": "Zweite", "email": mail2, "password": PW,
                                                    "accept": "on", "code": code})
    assert "bereits eingelöst" in r.text
    with SessionLocal() as db:
        assert db.scalar(select(User).where(User.email == mail2)) is None  # nothing half-done


def test_voucher_reserved_for_email(billing_on):
    with SessionLocal() as db:
        pc = grants.create_code(db, "start", 30, email="info@kraus.de")
    r = TestClient(app).post("/registrieren", data={"company": "Kanzlei", "email": "steuer@kanzlei.de",
                                                    "password": PW, "accept": "on", "code": pc.code})
    assert "andere E-Mail-Adresse" in r.text
    r = TestClient(app).post("/registrieren", data={"company": "Kraus", "email": "info@kraus.de", "password": PW,
                                                    "accept": "on", "code": pc.code}, follow_redirects=False)
    assert r.status_code == 303


def test_redeem_on_plan_page_once_per_company(billing_on):
    org_id, mail = _company()
    with SessionLocal() as db:
        a = grants.create_code(db, "pro", 30).code
        b = grants.create_code(db, "pro", 30).code
    c = TestClient(app)
    c.post("/anmelden", data={"email": mail, "password": PW})
    assert "Gutschein eingelöst" in c.post("/tarif/gutschein", data={"code": a}).text
    assert "schon ein Gutschein" in c.post("/tarif/gutschein", data={"code": b}).text
    assert "ungültig" in c.post("/tarif/gutschein", data={"code": "GIBTS-NICHT"}).text
    assert _plan(org_id) == "pro"


def test_expired_and_disabled_vouchers(billing_on, admin):
    with SessionLocal() as db:
        old = grants.create_code(db, "start", 30)
        old.valid_until = datetime.now(UTC) - timedelta(days=1)
        db.commit()
        off = grants.create_code(db, "start", 30)
        old_code, off_id, off_code = old.code, off.id, off.code
    admin.post(f"/admin/gutscheine/{off_id}/deaktivieren")
    assert "abgelaufen" in TestClient(app).get(f"/registrieren?code={old_code}").text
    assert "ungültig" in TestClient(app).get(f"/registrieren?code={off_code}").text
    assert "Deaktiviert" in admin.get("/admin/gutscheine").text


# ------------------------------------------------------------------ blocking
def test_block_logs_out_and_refuses_login_and_mail(admin, monkeypatch):
    from app.services import inbound
    org_id, mail = _company("Gesperrt GmbH")
    user = TestClient(app)
    user.post("/anmelden", data={"email": mail, "password": PW})
    assert user.get("/eingang").status_code == 200
    monkeypatch.setattr(settings, "inbound_domain", "eingang.erechnungagent.de")
    with SessionLocal() as db:
        address = inbound.full_address(inbound.address_for(db, db.get(Organization, org_id)))
        assert inbound.lookup(db, address) == org_id
    admin.post(f"/admin/firma/{org_id}/sperren", data={"reason": "Test"})
    assert user.get("/eingang", follow_redirects=False).status_code in (303, 307, 401)
    r = TestClient(app).post("/anmelden", data={"email": mail, "password": PW})
    assert "gesperrt" in r.text
    with SessionLocal() as db:
        assert inbound.lookup(db, address) is None
    admin.post(f"/admin/firma/{org_id}/entsperren")
    r = TestClient(app).post("/anmelden", data={"email": mail, "password": PW}, follow_redirects=False)
    assert r.status_code == 303


def test_admin_cannot_block_own_company(admin):
    with SessionLocal() as db:
        own = db.scalar(select(User).where(User.email == settings.admin_emails[0])).organization_id
    assert "eigene Firma" in admin.post(f"/admin/firma/{own}/sperren").text


# ------------------------------------------------------------------ reminders
def test_reminder_7_days_before_end(billing_on, monkeypatch):
    sent = []
    monkeypatch.setattr(outbox, "send_system", lambda to, subject, body: sent.append((to, subject, body)))
    org_id, mail = _company()
    _end_trial(org_id)
    with SessionLocal() as db:
        grants.grant(db, db.get(Organization, org_id), "business", days=6)
        notify.grant_reminders(db, datetime.now(UTC))
        notify.grant_reminders(db, datetime.now(UTC))  # only once
        db.commit()
        mine = [s for s in sent if s[0] == mail]
        assert len(mine) == 1 and "endet am" in mine[0][1] and "/tarif" in mine[0][2]
        assert db.scalar(select(SentNotification).where(SentNotification.kind == "grant_ending"))
