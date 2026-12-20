"""Health and readiness endpoints.

Monitoring must use these endpoints — never /v1/chat/completions, which
would create an agent session and an LLM call per probe (documented
OpenClaw requirement).
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, get_openclaw_service

router = APIRouter(prefix="/api", tags=["health"])


async def _database_ok(db: AsyncSession) -> bool:
    try:
        await db.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001 — any DB error means unhealthy
        return False


@router.get("/live")
async def live():
    """Process liveness for container healthchecks (200 while the app is up)."""
    return JSONResponse(status_code=200, content={"status": "live"})


@router.get("/health")
async def health(request: Request, db: AsyncSession = Depends(get_db)):
    """Liveness: database + OpenClaw Gateway HTTP liveness."""
    checks: dict = {}
    checks["database"] = "ok" if await _database_ok(db) else "error"

    openclaw = await get_openclaw_service(request).health_check()
    checks["openclaw"] = "ok" if openclaw["ok"] else "error"

    healthy = all(value == "ok" for value in checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "ok" if healthy else "degraded",
            "checks": checks,
            "openclaw_detail": openclaw["detail"],
        },
    )


@router.get("/ready")
async def ready(request: Request, db: AsyncSession = Depends(get_db)):
    """Readiness: database reachable and Gateway liveness confirmed."""
    database_ok = await _database_ok(db)
    openclaw = await get_openclaw_service(request).health_check()
    ready_ok = database_ok and openclaw["ok"]
    return JSONResponse(
        status_code=200 if ready_ok else 503,
        content={
            "ready": ready_ok,
            "database": database_ok,
            "openclaw": openclaw["ok"],
        },
    )