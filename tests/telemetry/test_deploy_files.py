"""Dashboard and alert expressions may only use series the code can produce."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from remedy.telemetry.vocab import METRICS, prometheus_name

ROOT = Path(__file__).resolve().parents[2] / "deploy" / "observability"
HISTOGRAM_SUFFIXES = ("_bucket", "_sum", "_count")
NAME_RE = re.compile(r"\bremedy_[A-Za-z0-9_]+")
LABEL_IN_SELECTOR = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=~|!~|!=|=)\s*\"")
BY_CLAUSE = re.compile(r"\b(?:by|without)\s*\(([^)]*)\)")


def _expected_series() -> set[str]:
    names: set[str] = set()
    for spec in METRICS:
        base = prometheus_name(spec)
        names.add(base)
        if spec.kind == "histogram":
            names.update(base + s for s in HISTOGRAM_SUFFIXES)
    return names


def _allowed_labels() -> set[str]:
    labels = {"mission", "le", "job", "instance"}
    for spec in METRICS:
        labels.update(spec.labels)
    return labels


def _dashboard_exprs() -> list[str]:
    data = json.loads(
        (ROOT / "grafana" / "remedy-dashboard.json").read_text(encoding="utf-8")
    )
    exprs: list[str] = []
    for panel in data["panels"]:
        for target in panel["targets"]:
            exprs.append(target["expr"])
    return exprs


def _alert_exprs() -> list[str]:
    data = yaml.safe_load(
        (ROOT / "prometheus" / "alerts.yaml").read_text(encoding="utf-8")
    )
    return [rule["expr"] for group in data["groups"] for rule in group["rules"]]


def test_dashboard_and_alert_metric_names_exist() -> None:
    expected = _expected_series()
    exprs = _dashboard_exprs() + _alert_exprs()
    used = {name for expr in exprs for name in NAME_RE.findall(expr)}
    assert used, "no remedy metrics found in dashboard or alerts"
    unknown = sorted(used - expected)
    assert not unknown, f"expressions use series the code does not produce: {unknown}"


def test_every_metric_is_used_somewhere() -> None:
    used = {
        name
        for expr in _dashboard_exprs() + _alert_exprs()
        for name in NAME_RE.findall(expr)
    }
    missing = sorted(
        prometheus_name(spec)
        for spec in METRICS
        if not any(u.startswith(prometheus_name(spec)) for u in used)
    )
    assert not missing, f"metrics with no panel or alert: {missing}"


def test_label_names_are_known() -> None:
    allowed = _allowed_labels()
    exprs = _dashboard_exprs() + _alert_exprs()
    used: set[str] = set()
    for expr in exprs:
        used.update(LABEL_IN_SELECTOR.findall(expr))
        for group in BY_CLAUSE.findall(expr):
            used.update(label.strip() for label in group.split(",") if label.strip())
    assert used <= allowed, f"unknown labels: {sorted(used - allowed)}"


def test_dashboard_has_mission_variable() -> None:
    data = json.loads(
        (ROOT / "grafana" / "remedy-dashboard.json").read_text(encoding="utf-8")
    )
    names = [v["name"] for v in data["templating"]["list"]]
    assert "mission" in names


def test_collector_pipelines_are_consistent() -> None:
    config = yaml.safe_load((ROOT / "otel-collector.yaml").read_text(encoding="utf-8"))
    pipelines = config["service"]["pipelines"]
    defined = {
        "receivers": set(config["receivers"]),
        "processors": set(config["processors"]),
        "exporters": set(config["exporters"]),
    }
    for name, pipeline in pipelines.items():
        for kind, items in (
            ("receivers", pipeline["receivers"]),
            ("processors", pipeline["processors"]),
            ("exporters", pipeline["exporters"]),
        ):
            assert set(items) <= defined[kind], f"{name} uses undefined {kind}"
    assert "deltatocumulative" in pipelines["metrics"]["processors"]
    assert "deltatocumulative" not in pipelines["traces"]["processors"]
    assert pipelines["traces"]["processors"][0] == "memory_limiter"
    assert pipelines["metrics"]["processors"][0] == "memory_limiter"


def test_prometheus_scrapes_collector_port() -> None:
    config = yaml.safe_load((ROOT / "otel-collector.yaml").read_text(encoding="utf-8"))
    port = config["exporters"]["prometheus"]["endpoint"].rsplit(":", 1)[1]
    scrape = yaml.safe_load(
        (ROOT / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
    )
    targets = scrape["scrape_configs"][0]["static_configs"][0]["targets"]
    assert any(t.endswith(f":{port}") for t in targets)
