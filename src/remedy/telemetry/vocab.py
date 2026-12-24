"""Metric catalogue, closed label vocabularies and the Prometheus names they yield.

The dashboard and the alert rules are tested against ``prometheus_name``, so a rename
here fails the build instead of silently emptying a panel.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from remedy.core.models import StopReason

OTHER = "other"


class IssueOutcome(StrEnum):
    SELECTED = "selected"
    SKIPPED = "skipped"
    FIXED = "fixed"
    FAILED = "failed"
    DEFERRED = "deferred"


class PullRequestState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


class VerificationStage(StrEnum):
    SETUP = "setup"
    BUILD = "build"
    TEST = "test"
    REPORTS = "reports"
    SONAR = "sonar"


class TokenKind(StrEnum):
    INPUT = "input"
    OUTPUT = "output"
    CACHE_READ = "cache_read"
    CACHE_WRITE = "cache_write"


class RunStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"


STOP_REASONS: frozenset[str] = frozenset(r.value for r in StopReason)
ISSUE_OUTCOMES: frozenset[str] = frozenset(o.value for o in IssueOutcome)
PR_STATES: frozenset[str] = frozenset(s.value for s in PullRequestState)
STAGES: frozenset[str] = frozenset(s.value for s in VerificationStage)
TOKEN_KINDS: frozenset[str] = frozenset(k.value for k in TokenKind)

MAX_MODEL_LABELS = 16

VERIFICATION_BUCKETS_S: tuple[float, ...] = (
    1,
    5,
    10,
    30,
    60,
    120,
    300,
    600,
    900,
    1800,
    3600,
)
RUN_BUCKETS_S: tuple[float, ...] = (60, 300, 600, 900, 1800, 3600, 5400, 7200)


@dataclass(frozen=True)
class MetricSpec:
    """One instrument. ``kind`` is counter, histogram or gauge (OTel terms)."""

    name: str
    kind: str
    unit: str
    labels: tuple[str, ...]
    description: str
    buckets: tuple[float, ...] = ()


METRICS: tuple[MetricSpec, ...] = (
    MetricSpec(
        "remedy.issues",
        "counter",
        "{issue}",
        ("outcome",),
        "Issues by outcome in this run",
    ),
    MetricSpec(
        "remedy.prs.opened",
        "counter",
        "{pull_request}",
        (),
        "Pull requests opened by the agent",
    ),
    MetricSpec(
        "remedy.prs",
        "gauge",
        "{pull_request}",
        ("state",),
        "Pull requests opened by the agent, by current state",
    ),
    MetricSpec(
        "remedy.llm.tokens",
        "counter",
        "{token}",
        ("model", "kind"),
        "Model tokens by kind",
    ),
    MetricSpec("remedy.llm.cost", "counter", "USD", ("model",), "Model cost in USD"),
    MetricSpec(
        "remedy.verification.duration",
        "histogram",
        "s",
        ("stage",),
        "Verification stage duration",
        VERIFICATION_BUCKETS_S,
    ),
    MetricSpec(
        "remedy.stops",
        "counter",
        "{stop}",
        ("reason",),
        "Groups or runs that stopped early, by reason",
    ),
    MetricSpec(
        "remedy.runs", "counter", "{run}", ("status",), "Finished runs by status"
    ),
    MetricSpec(
        "remedy.run.duration", "histogram", "s", (), "Run duration", RUN_BUCKETS_S
    ),
    MetricSpec(
        "remedy.last_success", "gauge", "s", (), "Unix time of the last successful run"
    ),
)

# Every metric also carries the mission label; it is set by the telemetry object.
MISSION_LABEL = "mission"

_UNIT_NAMES = {"s": "seconds"}


def _tokens(text: str) -> list[str]:
    tokens: list[str] = []
    current = ""
    for ch in text:
        if ch.isalnum():
            current += ch
        elif current:
            tokens.append(current)
            current = ""
    if current:
        tokens.append(current)
    return tokens


def _unit_token(unit: str) -> str:
    """Mirror of the Collector's unit handling: annotations in braces add nothing,
    the main unit is mapped or kept as given."""
    main = unit.split("/", 1)[0].strip()
    if not main or "{" in main or "}" in main or main == "1":
        return ""
    return _UNIT_NAMES.get(main, main)


def prometheus_name(spec: MetricSpec) -> str:
    """Name the Collector's prometheus exporter gives this instrument (with suffixes).

    Follows pkg/translator/prometheus/normalize_name.go: dots become underscores, the
    unit token is appended, counters get ``_total``. Histograms additionally expose
    ``_bucket``, ``_sum`` and ``_count``, which are not part of this name.
    """
    tokens = _tokens(spec.name)
    unit = _unit_token(spec.unit)
    if unit and unit not in tokens:
        tokens.append(unit)
    if spec.kind == "counter":
        tokens = [t for t in tokens if t != "total"] + ["total"]
    return "_".join(tokens)


def closed(value: str, allowed: frozenset[str]) -> str:
    return value if value in allowed else OTHER


class BoundedLabel:
    """First distinct values of a free-form label are kept; the rest become other."""

    def __init__(self, limit: int = MAX_MODEL_LABELS) -> None:
        self._limit = limit
        self._seen: set[str] = set()

    def __call__(self, value: str) -> str:
        if value in self._seen:
            return value
        if len(self._seen) < self._limit:
            self._seen.add(value)
            return value
        return OTHER


def spec_by_name(name: str) -> MetricSpec:
    for spec in METRICS:
        if spec.name == name:
            return spec
    raise KeyError(name)
