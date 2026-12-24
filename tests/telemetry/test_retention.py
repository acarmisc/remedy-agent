from __future__ import annotations

from pathlib import Path

import yaml

DEPLOY = Path(__file__).parents[2] / "deploy" / "observability"


def test_collector_keeps_series_between_nightly_runs() -> None:
    config = yaml.safe_load((DEPLOY / "otel-collector.yaml").read_text())
    stale = config["processors"]["deltatocumulative"]["max_stale"]
    assert stale == config["exporters"]["prometheus"]["metric_expiration"]
    assert int(stale.removesuffix("h")) >= 7 * 24


def test_compose_mounts_what_the_commands_read() -> None:
    compose = yaml.safe_load((DEPLOY / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        mounted = {v.split(":")[1] for v in service.get("volumes", [])}
        sources = [v.split(":")[0] for v in service.get("volumes", [])]
        assert all((DEPLOY / s).exists() for s in sources), name
        for argument in service.get("command", []):
            if "config" in argument and "=/" in argument:
                assert argument.split("=", 1)[1] in mounted, argument
