"""OpenTelemetry tracing: optional, off by default, a no-op when the library is not installed.

``setup_tracing`` is called once by the API. ``span`` wraps a unit of work (a run, a control);
without the ``otel`` dependency group or with ``observability.otel_enabled: false`` it does nothing.
Incoming W3C ``traceparent`` headers are honoured by the FastAPI instrumentation, so a request
can be followed from the caller through the API into the run.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from vendorguard.config_models.core import ObservabilitySettings

log = logging.getLogger(__name__)
TRACER_NAME = "vendorguard"


def setup_tracing(settings: ObservabilitySettings, version: str) -> Any | None:
    """Install the global tracer provider; return it, or ``None`` when tracing stays off."""
    if not settings.otel_enabled:
        return None
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
    except ImportError:
        log.warning("otel_enabled is on but the `otel` dependency group is not installed")
        return None
    resource = Resource.create(
        {"service.name": settings.otel_service_name, "service.version": version}
    )
    provider = TracerProvider(
        resource=resource, sampler=ParentBased(TraceIdRatioBased(settings.otel_sample_ratio))
    )
    if settings.otel_endpoint:
        exporter = OTLPSpanExporter(endpoint=settings.otel_endpoint)
        provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider


def instrument_app(app: Any) -> None:
    """Trace every HTTP request (and propagate the incoming trace context). No-op if missing."""
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    except ImportError:
        return
    FastAPIInstrumentor.instrument_app(app, excluded_urls="health,ready,metrics")


@contextmanager
def span(name: str, **attributes: str | int | float) -> Iterator[None]:
    """A span named ``name`` with plain attributes (never document text, quotes or keys)."""
    try:
        from opentelemetry import trace
    except ImportError:
        yield
        return
    with trace.get_tracer(TRACER_NAME).start_as_current_span(name, attributes=attributes):
        yield


__all__ = ["instrument_app", "setup_tracing", "span"]
