from __future__ import annotations

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider

from remedy.telemetry import otel


def test_setup_without_endpoint_has_no_exporters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)
    seen: list[dict[str, object]] = []
    real_build = otel._build

    def record(**kwargs: object) -> otel.OtelTelemetry:
        seen.append(dict(kwargs))
        return real_build(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(otel, "_build", record)
    telemetry = otel.setup_telemetry("1.0", "m1", "r1", capture_content=False)
    assert len(seen) == 1
    assert seen[0]["span_exporter"] is None
    assert seen[0]["metric_exporter"] is None
    telemetry.issues("fixed")
    telemetry.flush()


def test_two_runs_of_a_mission_share_one_metric_series() -> None:
    # Prometheus' instance label comes from service.instance.id, random by default.
    first, second = (otel._resource("1.0", "m1") for _ in range(2))
    assert first == second
    assert first.attributes["service.instance.id"] == "m1"


def test_installed_sdk_providers_are_reused_without_a_second_exporter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_tp = TracerProvider()
    existing_mp = MeterProvider()
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: existing_tp)
    monkeypatch.setattr(metrics, "get_meter_provider", lambda: existing_mp)
    added: list[object] = []
    monkeypatch.setattr(existing_tp, "add_span_processor", lambda p: added.append(p))
    telemetry = otel._build(
        service_version="1",
        mission="m1",
        run_id="r1",
        capture_content=False,
        span_exporter=object(),  # type: ignore[arg-type]
        metric_exporter=object(),  # type: ignore[arg-type]
    )
    assert added == []
    assert telemetry._tracer_provider is existing_tp
    assert telemetry._meter_provider is existing_mp
