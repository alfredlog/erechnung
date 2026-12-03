"""FastAPI entry point: public tools, accounts, and the workspace of logged-in companies."""
from __future__ import annotations

import hmac
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api import admin, auth, billing, legal, public, pwa, seo, team, workspace
from app.api.deps import WEB_DIR, LoginRequired
from app.core.config import settings
from app.core.db import init_db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
app.include_router(public.router)
app.include_router(auth.router)
app.include_router(workspace.router)
app.include_router(legal.router)
app.include_router(billing.router)
app.include_router(team.router)
app.include_router(pwa.router)
app.include_router(seo.router)
app.include_router(admin.router)


@app.middleware("http")
async def head_as_get(request, call_next):
    """HEAD = GET without body. Search engines and link checkers use it (e.g. for sitemap.xml)."""
    if request.method != "HEAD":
        return await call_next(request)
    request.scope["method"] = "GET"
    response = await call_next(request)
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    return Response(status_code=response.status_code, headers=headers)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():  # browsers ask for it at the root
    return FileResponse(WEB_DIR / "static" / "favicon.ico", media_type="image/x-icon")


@app.exception_handler(LoginRequired)
def _login_required(request: Request, _exc: LoginRequired):
    return RedirectResponse(f"/anmelden?next={request.url.path}", 303)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


@app.get("/health")
def health(request: Request) -> dict:
    out = {"status": "ok", "kosit_configured": bool(settings.kosit_url), "llm_configured": settings.llm_enabled}
    token = request.headers.get("x-monitor-token", "")
    if settings.monitor_token and hmac.compare_digest(token, settings.monitor_token):
        out.update(_deep_health())  # details only for the monitoring script
    return out


def _deep_health() -> dict:
    import time
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, select

    from app.core.db import SessionLocal
    from app.core.tables import Job
    info: dict = {}
    try:
        with SessionLocal() as db:
            # jobs that should already have run (retries wait on purpose, so count from run_after)
            oldest = db.scalar(select(func.min(Job.run_after)).where(Job.status == "queued",
                                                                     Job.run_after <= datetime.now(UTC)))
            info["db"] = "ok"
            if oldest is not None:
                oldest = oldest if oldest.tzinfo else oldest.replace(tzinfo=UTC)
                info["oldest_pending_job_minutes"] = round((datetime.now(UTC) - oldest).total_seconds() / 60, 1)
            else:
                info["oldest_pending_job_minutes"] = 0
            info["failed_jobs_24h"] = db.scalar(select(func.count()).select_from(Job).where(
                Job.status == "failed", Job.created_at >= datetime.now(UTC) - timedelta(days=1))) or 0
    except Exception as exc:  # noqa: BLE001
        info["db"] = f"error: {type(exc).__name__}"
    beat = settings.data_dir / ".heartbeat-worker"
    try:
        info["worker_seconds_ago"] = int(time.time() - int(beat.read_text().strip()))
    except (OSError, ValueError):
        info["worker_seconds_ago"] = None
    return info
