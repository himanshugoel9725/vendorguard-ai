"""OpenTelemetry tracing: off by default, spans for runs and controls when on."""

from collections.abc import Callable
from pathlib import Path

import pytest

from vendorguard.config import Settings
from vendorguard.observability.tracing import setup_tracing, span
from vendorguard.pipeline.orchestrator import run_assessment

SAMPLE = Path(__file__).resolve().parents[3] / "data" / "samples" / "quillfield.txt"
Make = Callable[..., Settings]


def test_tracing_is_off_by_default_and_span_is_a_no_op(settings_override: Make) -> None:
    s = settings_override()
    assert s.observability.otel_enabled is False
    assert setup_tracing(s.observability, "x") is None
    with span("anything", key="value"):
        pass


def test_enabled_without_endpoint_installs_a_provider_that_exports_nothing(
    settings_override: Make,
) -> None:
    pytest.importorskip("opentelemetry.sdk")
    s = settings_override(observability={"otel_enabled": True, "otel_endpoint": ""})
    provider = setup_tracing(s.observability, "1.0.0")
    assert provider is not None
    assert provider.resource.attributes["service.name"] == s.observability.otel_service_name


def test_a_run_produces_a_run_span_and_one_span_per_control(settings_override: Make) -> None:
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace._TRACER_PROVIDER = provider  # type: ignore[attr-defined]  # replace any earlier global
    result = run_assessment(settings_override(), "quillfield", [SAMPLE])
    spans = exporter.get_finished_spans()
    run = [x for x in spans if x.name == "assessment.run"]
    controls = [x for x in spans if x.name == "control.cascade"]
    assert len(run) == 1 and run[0].attributes["run_id"] == result.run_id
    assert len(controls) == 25
    assert all(x.attributes["run_id"] == result.run_id for x in controls)
    assert "quote" not in " ".join(str(x.attributes) for x in spans)


@pytest.mark.parametrize(
    "endpoint",
    [
        "",
        "https://collector.example.com/v1/traces",
        "http://127.0.0.1:4318/v1/traces",
        "http://localhost:4318/v1/traces",
        "http://otel-collector.vendorguard.svc.cluster.local:4318/v1/traces",
        "http://otel-collector.vendorguard.svc:4318/v1/traces",
    ],
)
def test_allowed_trace_endpoints(settings_override: Make, endpoint: str) -> None:
    settings_override(observability={"otel_endpoint": endpoint})


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://collector.example.com/v1/traces",
        "ftp://127.0.0.1/x",
        "file:///etc/passwd",
        "http://",
    ],
)
def test_traces_never_leave_over_plain_http_or_odd_schemes(
    settings_override: Make, endpoint: str
) -> None:
    from vendorguard.errors import ConfigError

    with pytest.raises(ConfigError):
        settings_override(observability={"otel_endpoint": endpoint})
