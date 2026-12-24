from __future__ import annotations

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from remedy.core.models import StopReason, Usage
from remedy.telemetry.otel import OtelTelemetry
from remedy.telemetry.scrub import PolicyProcessor
from remedy.telemetry.vocab import METRICS, prometheus_name

_Parts = tuple[OtelTelemetry, InMemorySpanExporter, InMemoryMetricReader]


@pytest.fixture
def parts() -> _Parts:
    spans = InMemorySpanExporter()
    reader = InMemoryMetricReader()
    tp = TracerProvider()
    tp.add_span_processor(
        PolicyProcessor(mission="m1", run_id="r1", capture_content=False)
    )
    tp.add_span_processor(SimpleSpanProcessor(spans))
    mp = MeterProvider(metric_readers=[reader])
    telemetry = OtelTelemetry(
        tracer_provider=tp,
        meter_provider=mp,
        mission="m1",
        run_id="r1",
        capture_content=False,
    )
    return telemetry, spans, reader


def test_group_is_a_new_trace_linked_to_run(parts: _Parts) -> None:
    telemetry, spans, _ = parts
    with (
        telemetry.span("run"),
        telemetry.span("group", group_id="g1", rule="java:S1"),
        telemetry.span("fix", attempt=1),
    ):
        pass
    finished = {s.name: s for s in spans.get_finished_spans()}
    run, group, fix = finished["run"], finished["group"], finished["fix"]
    assert group.parent is None
    assert group.context.trace_id != run.context.trace_id
    assert run.context is not None
    assert [link.context.span_id for link in group.links if link.context] == [
        run.context.span_id
    ]
    assert fix.parent is not None and group.context is not None
    assert fix.parent.span_id == group.context.span_id
    assert fix.context.trace_id == group.context.trace_id
    assert group.attributes["remedy.group_id"] == "g1"
    assert fix.attributes["remedy.group_id"] == "g1"
    assert fix.attributes["remedy.attempt"] == 1
    assert group.attributes["langfuse.trace.name"] == "remedy-group"


def test_exception_records_type_only(parts: _Parts) -> None:
    telemetry, spans, _ = parts
    with pytest.raises(RuntimeError), telemetry.span("build"):
        raise RuntimeError("token ghp_" + "a" * 36)
    (span,) = spans.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "RuntimeError"
    assert span.attributes["error.type"] == "RuntimeError"
    assert not span.events


def test_metric_names_match_derivation(parts: _Parts) -> None:
    telemetry, _, reader = parts
    telemetry.issues("fixed", 2)
    telemetry.issues("weird-outcome")
    telemetry.pull_request_opened()
    telemetry.pull_request_totals({"open": 1, "merged": 3, "closed": 1})
    telemetry.stopped(StopReason.POLICY.value)
    telemetry.stopped("not-a-reason")
    telemetry.usage("model-a", Usage(input_tokens=10, output_tokens=4, cost_usd=0.5))
    telemetry.verification("build", 12.0)
    telemetry.run_finished(True, 30.0)
    data = reader.get_metrics_data()
    assert data is not None
    names = {
        m.name
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert names == {m.name for m in METRICS}
    values: dict[str, list[tuple[dict[str, str], float | None]]] = {}
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                for dp in m.data.data_points:
                    values.setdefault(m.name, []).append(
                        (
                            {str(k): str(v) for k, v in (dp.attributes or {}).items()},
                            getattr(dp, "value", None),
                        )
                    )
    outcomes = {a["outcome"] for a, _ in values["remedy.issues"]}
    assert outcomes == {"fixed", "other"}
    reasons = {a["reason"] for a, _ in values["remedy.stops"]}
    assert reasons == {"policy", "other"}
    assert all(a["mission"] == "m1" for name in values for a, _ in values[name])
    assert {prometheus_name(m) for m in METRICS} == {
        "remedy_issues_total",
        "remedy_prs_opened_total",
        "remedy_prs",
        "remedy_llm_tokens_total",
        "remedy_llm_cost_USD_total",
        "remedy_verification_duration_seconds",
        "remedy_stops_total",
        "remedy_runs_total",
        "remedy_run_duration_seconds",
        "remedy_last_success_seconds",
    }


def test_flush_twice_is_safe(parts: _Parts) -> None:
    telemetry, _, _ = parts
    telemetry.flush()
    telemetry.flush()
