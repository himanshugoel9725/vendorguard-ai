"""System routes: liveness, version and Prometheus metrics."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from vendorguard import __version__
from vendorguard.api.deps import get_memory, get_metrics, get_settings
from vendorguard.config import Settings
from vendorguard.interfaces.memory import MemoryStore
from vendorguard.observability.metrics import CONTENT_TYPE, Metrics
from vendorguard.utils.timeutil import monotonic_s

public_router = APIRouter(tags=["system"])  # no key: probes must work
protected_router = APIRouter(tags=["system"])  # behind ``require_access``


class Health(BaseModel):
    """Liveness answer."""

    status: str


class Version(BaseModel):
    """What is running."""

    name: str
    version: str


@public_router.get("/health", summary="Liveness check")
def health() -> Health:
    """Returns ``ok`` while the process serves requests (no dependencies are probed)."""
    return Health(status="ok")


@public_router.get("/ready", summary="Readiness check", response_model=Health)
def ready(
    request: Request,
    memory: Annotated[MemoryStore, Depends(get_memory)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """``ok`` when the memory store answers, else 503 so an orchestrator stops sending traffic.

    The route needs no API key (probes cannot send one), so the store is queried at most once per
    ``api.ready_cache_s`` seconds and the answer is reused: a flood of requests costs no database
    work and cannot compete with assessments for the SQLite lock.
    """
    now = monotonic_s()
    cached = getattr(request.app.state, "ready_cache", None)
    if cached is None or now - cached[0] >= settings.api.ready_cache_s:
        try:
            memory.list_vendors()
            ok = True
        except Exception:  # any failure means "not ready"; the reason is not exposed
            ok = False
        cached = (now, ok)
        request.app.state.ready_cache = cached
    if not cached[1]:
        return JSONResponse(status_code=503, content={"status": "not ready"})
    return JSONResponse(content={"status": "ok"})


@protected_router.get("/version", summary="Application name and version")
def version(settings: Annotated[Settings, Depends(get_settings)]) -> Version:
    """The application name (from the settings) and the package version."""
    return Version(name=settings.app.name, version=__version__)


@protected_router.get("/metrics", summary="Prometheus metrics", response_class=Response)
def metrics(metrics: Annotated[Metrics, Depends(get_metrics)]) -> Response:
    """The metrics in the Prometheus text format."""
    return Response(content=metrics.render(), media_type=CONTENT_TYPE)


__all__ = ["protected_router", "public_router"]
