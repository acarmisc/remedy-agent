"""OpenTelemetry setup for the agent: plain OTLP/HTTP, configured by OTEL_* variables.

Traces and metrics are sent only when an endpoint variable is set. With no endpoint
the SDK still runs, so spans and metrics are created and then dropped.

Groups: ``span("group", group_id=...)`` starts a new root trace, so each issue group
is one Langfuse trace. It carries a span link to the ``run`` span, which is the
only parent-child edge that crosses traces. Every other span name nests normally.

If a real SDK TracerProvider or MeterProvider is already installed (ADOT on AgentCore),
it is reused and no second exporter is added. Our content policy and attribute
processor is still placed in front of its processors, because otherwise ADOT would
export content.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, cast

from opentelemetry import baggage, metrics, trace
from opentelemetry import context as context_api
from opentelemetry.context import Context
from opentelemetry.metrics import Counter, Histogram, Meter
from opentelemetry.sdk.metrics import Counter as SdkCounter
from opentelemetry.sdk.metrics import Histogram as SdkHistogram
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    MetricExporter,
    MetricReader,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import Link, Status, StatusCode

from remedy.core.models import Usage
from remedy.telemetry.scrub import GROUP_BAGGAGE, PolicyProcessor
from remedy.telemetry.vocab import (
    ISSUE_OUTCOMES,
    METRICS,
    MISSION_LABEL,
    OTHER,
    PR_STATES,
    STAGES,
    STOP_REASONS,
    BoundedLabel,
    MetricSpec,
    RunStatus,
    closed,
)

SERVICE_NAME = "remedy-agent"
FLUSH_BUDGET_SECONDS = 10.0
EXPORT_INTERVAL_MS = 60_000
METRIC_METER = "remedy"

_log = logging.getLogger(__name__)


class Gauge(Protocol):
    """The SDK gauge; the API does not export its class publicly."""

    def set(
        self, amount: float, attributes: Mapping[str, str] | None = None
    ) -> None: ...


@dataclass(frozen=True)
class _Instruments:
    issues: Counter
    prs_opened: Counter
    prs: Gauge
    tokens: Counter
    cost: Counter
    verification: Histogram
    stops: Counter
    runs: Counter
    run_duration: Histogram
    last_success: Gauge

    @staticmethod
    def create(meter: Meter) -> _Instruments:
        by_name = {spec.name: _create(meter, spec) for spec in METRICS}
        return _Instruments(
            issues=cast(Counter, by_name["remedy.issues"]),
            prs_opened=cast(Counter, by_name["remedy.prs.opened"]),
            prs=cast(Gauge, by_name["remedy.prs"]),
            tokens=cast(Counter, by_name["remedy.llm.tokens"]),
            cost=cast(Counter, by_name["remedy.llm.cost"]),
            verification=cast(Histogram, by_name["remedy.verification.duration"]),
            stops=cast(Counter, by_name["remedy.stops"]),
            runs=cast(Counter, by_name["remedy.runs"]),
            run_duration=cast(Histogram, by_name["remedy.run.duration"]),
            last_success=cast(Gauge, by_name["remedy.last_success"]),
        )


def _create(meter: Meter, spec: MetricSpec) -> Counter | Histogram | Gauge:
    if spec.kind == "counter":
        return meter.create_counter(
            spec.name, unit=spec.unit, description=spec.description
        )
    if spec.kind == "histogram":
        return meter.create_histogram(
            spec.name, unit=spec.unit, description=spec.description
        )
    return meter.create_gauge(spec.name, unit=spec.unit, description=spec.description)


def _span_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Caller keys without a dot get the remedy. prefix."""
    return {(k if "." in k else f"remedy.{k}"): v for k, v in attributes.items()}


class OtelTelemetry:
    """Implements core.ports.Telemetry."""

    def __init__(
        self,
        *,
        tracer_provider: TracerProvider,
        meter_provider: MeterProvider,
        mission: str,
        run_id: str,
        capture_content: bool,
    ) -> None:
        self._tracer = tracer_provider.get_tracer(METRIC_METER)
        self._meter_provider = meter_provider
        self._tracer_provider = tracer_provider
        self._mission = mission
        self._run_id = run_id
        self._capture_content = capture_content
        self._run_link: trace.SpanContext | None = None
        self._models = BoundedLabel()
        self._i = _Instruments.create(meter_provider.get_meter(METRIC_METER))

    # --- spans -------------------------------------------------------------

    def span(
        self, name: str, **attributes: str | int | float | bool
    ) -> AbstractContextManager[None]:
        return self._span(name, attributes)

    @contextmanager
    def _span(self, name: str, attributes: Mapping[str, Any]) -> Iterator[None]:
        attrs = _span_attributes(attributes)
        links: list[Link] = []
        token = None
        start: Context | None = None
        if name == "group":
            group_id = str(attrs.get("remedy.group_id", ""))
            # Attach the baggage first: starting a span only activates the span, so
            # baggage passed as the start context would be lost for child spans.
            group_context = baggage.set_baggage(GROUP_BAGGAGE, group_id, Context())
            token = context_api.attach(group_context)
            start = group_context
            if self._run_link is not None:
                links.append(Link(self._run_link))
        try:
            with self._tracer.start_as_current_span(
                name,
                context=start,
                links=links,
                attributes=attrs,
                record_exception=False,
                set_status_on_exception=False,
            ) as current:
                if name == "run":
                    self._run_link = current.get_span_context()
                try:
                    yield None
                except BaseException as exc:
                    current.set_attribute("error.type", type(exc).__qualname__)
                    current.set_status(Status(StatusCode.ERROR, type(exc).__qualname__))
                    raise
        finally:
            if token is not None:
                context_api.detach(token)

    # --- metrics -----------------------------------------------------------

    def _labels(self, **labels: str) -> dict[str, str]:
        return {MISSION_LABEL: self._mission, **labels}

    def issues(self, outcome: str, count: int = 1) -> None:
        self._i.issues.add(count, self._labels(outcome=closed(outcome, ISSUE_OUTCOMES)))

    def pull_request_opened(self) -> None:
        self._i.prs_opened.add(1, self._labels())

    def pull_request_totals(self, totals: Mapping[str, int]) -> None:
        by_state = dict.fromkeys(sorted(PR_STATES), 0)
        for state, value in totals.items():
            key = closed(state, PR_STATES)
            if key == OTHER:
                _log.warning("unknown pull request state counted as other")
            by_state[key] = by_state.get(key, 0) + int(value)
        gauge = self._i.prs
        for state, value in by_state.items():
            if state == OTHER and value == 0:
                continue
            gauge.set(value, self._labels(state=state))

    def stopped(self, reason: str) -> None:
        self._i.stops.add(1, self._labels(reason=closed(reason, STOP_REASONS)))

    def usage(self, model: str, usage: Usage) -> None:
        label = self._models(model)
        tokens = self._i.tokens
        for kind, value in (
            ("input", usage.input_tokens),
            ("output", usage.output_tokens),
            ("cache_read", usage.cache_read_tokens),
            ("cache_write", usage.cache_write_tokens),
        ):
            tokens.add(value, self._labels(model=label, kind=kind))
        self._i.cost.add(usage.cost_usd, self._labels(model=label))

    def verification(self, stage: str, seconds: float) -> None:
        self._i.verification.record(seconds, self._labels(stage=closed(stage, STAGES)))

    def run_finished(self, ok: bool, seconds: float) -> None:
        status = RunStatus.OK if ok else RunStatus.FAILED
        self._i.runs.add(1, self._labels(status=status))
        self._i.run_duration.record(seconds, self._labels())
        if ok:
            self._i.last_success.set(time.time(), self._labels())

    def flush(self) -> None:
        """Bounded to FLUSH_BUDGET_SECONDS in total. Never raises, so it can run from a
        signal handler; calling it twice is harmless."""
        deadline = time.monotonic() + FLUSH_BUDGET_SECONDS
        for provider in (self._meter_provider, self._tracer_provider):
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            try:
                provider.force_flush(timeout_millis=remaining_ms)
            except Exception:  # telemetry must not break the run
                _log.warning("telemetry flush failed", exc_info=False)


# --- setup ------------------------------------------------------------------


def _resource(service_version: str) -> Resource:
    return Resource.create(
        {
            "service.name": os.environ.get("OTEL_SERVICE_NAME") or SERVICE_NAME,
            "service.version": service_version,
            "deployment.environment.name": os.environ.get(
                "REMEDY_ENVIRONMENT", "local"
            ),
        }
    )


def _prepend_span_processor(provider: TracerProvider, processor: SpanProcessor) -> None:
    """Put a processor before the ones already installed. Uses an SDK attribute of the
    synchronous multi-processor; the tests exercise this path."""
    multi = provider._active_span_processor
    multi._span_processors = (processor, *multi._span_processors)


def _temporality() -> dict[type, AggregationTemporality]:
    """Deltas for counters and histograms: the Collector's deltatocumulative processor
    keeps the running total, so a restarted job does not reset the series."""
    return {
        SdkCounter: AggregationTemporality.DELTA,
        SdkHistogram: AggregationTemporality.DELTA,
    }


def _views() -> list[View]:
    views: list[View] = []
    for spec in METRICS:
        if spec.buckets:
            views.append(
                View(
                    instrument_name=spec.name,
                    aggregation=ExplicitBucketHistogramAggregation(list(spec.buckets)),
                )
            )
    return views


def _build(
    *,
    service_version: str,
    mission: str,
    run_id: str,
    capture_content: bool,
    span_exporter: SpanExporter | None,
    metric_exporter: MetricExporter | None,
) -> OtelTelemetry:
    existing_traces = trace.get_tracer_provider()
    if isinstance(existing_traces, TracerProvider):
        tracer_provider = existing_traces
        reused = True
    else:
        tracer_provider = TracerProvider(resource=_resource(service_version))
        if span_exporter is not None:
            tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
        trace.set_tracer_provider(tracer_provider)
        reused = False
    _prepend_span_processor(
        tracer_provider,
        PolicyProcessor(
            mission=mission, run_id=run_id, capture_content=capture_content
        ),
    )
    existing_meters = metrics.get_meter_provider()
    if isinstance(existing_meters, MeterProvider):
        meter_provider = existing_meters
    else:
        readers: list[MetricReader] = []
        if metric_exporter is not None:
            readers.append(
                PeriodicExportingMetricReader(
                    metric_exporter, export_interval_millis=EXPORT_INTERVAL_MS
                )
            )
        meter_provider = MeterProvider(
            resource=_resource(service_version),
            metric_readers=readers,
            views=_views(),
        )
        metrics.set_meter_provider(meter_provider)
    if reused:
        _log.info("reusing an installed TracerProvider; no exporter added")
    return OtelTelemetry(
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        mission=mission,
        run_id=run_id,
        capture_content=capture_content,
    )


def setup_telemetry(
    service_version: str, mission: str, run_id: str, capture_content: bool
) -> OtelTelemetry:
    """Build telemetry from the standard OTEL_* environment.

    Span export needs OTEL_EXPORTER_OTLP_ENDPOINT or
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT; metric export needs
    OTEL_EXPORTER_OTLP_ENDPOINT or OTEL_EXPORTER_OTLP_METRICS_ENDPOINT.
    """
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    span_exporter: SpanExporter | None = None
    if _env_set("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        span_exporter = OTLPSpanExporter()
    metric_exporter: MetricExporter | None = None
    if _env_set("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"):
        metric_exporter = OTLPMetricExporter(preferred_temporality=_temporality())
    return _build(
        service_version=service_version,
        mission=mission,
        run_id=run_id,
        capture_content=capture_content,
        span_exporter=span_exporter,
        metric_exporter=metric_exporter,
    )


def _env_set(*names: str) -> bool:
    return any(os.environ.get(n, "").strip() for n in names)


def build_for_tests(
    *,
    span_exporter: SpanExporter | None,
    metric_exporter: MetricExporter | None,
    mission: str = "test",
    run_id: str = "run-test",
    capture_content: bool = False,
) -> OtelTelemetry:
    return _build(
        service_version="0.0.0-test",
        mission=mission,
        run_id=run_id,
        capture_content=capture_content,
        span_exporter=span_exporter,
        metric_exporter=metric_exporter,
    )
