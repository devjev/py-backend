"""Liveness + readiness HTTP probes.

Role
----
The two endpoints orchestrators (Kubernetes, ECS, Cloud Run, …) hit to
decide whether a container should keep getting traffic.

* ``/healthz`` — process is alive. No I/O, can't fail unless the process
  is broken at a level the orchestrator should already have caught.
* ``/readyz``  — process can serve real traffic. Runs ``SELECT 1`` to
  prove the DB is reachable; returns 503 if not.

Decisions / tradeoffs
---------------------
* Split liveness from readiness. With one endpoint, a transient DB blip
  causes the orchestrator to *restart* the container instead of just
  draining it — usually the wrong move. Two endpoints let the
  orchestrator make the right call.
* No auth on either. Health endpoints must be cheap and accessible to
  the orchestrator's probe (which doesn't carry tokens).
* The readiness check is a single ``SELECT 1``. Don't add domain checks
  here — readiness is "can I serve at all," not "is every feature
  working." Feature-level health belongs in a separate diagnostics
  endpoint if you need it.

When modifying
--------------
* If you add an external dependency (Redis, a job queue, an S3-like
  bucket) that the app *requires* to serve any request, add a probe to
  ``/readyz``. If it's only required for some endpoints, don't.
* Keep these endpoints fast (single-digit ms). Slow readiness probes
  cause orchestrators to flap.
"""

from __future__ import annotations

from fastapi import APIRouter, Response, status
from sqlalchemy import text

from app.deps import SessionDep
from app.logging import get_logger

router = APIRouter()
_log = get_logger("app.health")


@router.get("/healthz", operation_id="healthz")
async def healthz() -> dict[str, str]:
    """Liveness. Always returns 200; the orchestrator restarts the container
    if even this fails."""
    return {"status": "ok"}


@router.get("/readyz", operation_id="readyz")
async def readyz(session: SessionDep, response: Response) -> dict[str, str]:
    """Readiness. 200 if the DB answers, 503 otherwise.

    Logs the underlying exception on failure so on-call has something to
    look at. The 503 path is intentionally quiet on the wire — the
    orchestrator only needs the status code.
    """
    try:
        await session.execute(text("SELECT 1"))
    except Exception:
        _log.exception("readiness probe failed")
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unavailable"}
    return {"status": "ok"}
