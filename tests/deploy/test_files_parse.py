"""Structured deployment files parse; chart values validate against the schema."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests.deploy._files import CHART, DEPLOY, ROOT, WORKFLOWS, load_all, load_yaml

SCHEMA_PATH = CHART / "values.schema.json"


def _schema() -> dict[str, object]:
    loaded: dict[str, object] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return loaded


def _yaml_files() -> list[Path]:
    files = [*sorted(WORKFLOWS.glob("*.yml")), ROOT / ".github" / "dependabot.yml"]
    files += sorted((CHART / "values-examples").glob("*.yaml"))
    files += [CHART / "Chart.yaml", CHART / "values.yaml", ROOT / "catalog-info.yaml"]
    files += [DEPLOY / "agentcore" / "template.yaml"]
    return files


@pytest.mark.parametrize("path", _yaml_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_yaml_parses(path: Path) -> None:
    assert load_all(path), f"{path} has no document"


def test_schema_is_valid_json_schema() -> None:
    Draft202012Validator.check_schema(_schema())


def _merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Helm merges an overlay into the chart defaults key by key, maps only."""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def test_default_values_and_examples_validate() -> None:
    validator = Draft202012Validator(_schema())
    defaults: dict[str, Any] = load_yaml(CHART / "values.yaml")
    paths = [CHART / "values.yaml", *sorted((CHART / "values-examples").glob("*.yaml"))]
    for path in paths:
        values = _merge(defaults, load_yaml(path))
        errors = sorted(validator.iter_errors(values), key=str)
        assert not errors, f"{path.name}: {[e.message for e in errors]}"


def _base_values() -> dict[str, Any]:
    loaded: dict[str, Any] = load_yaml(CHART / "values.yaml")
    return loaded


Mutation = Callable[[dict[str, Any]], None]


@pytest.mark.parametrize(
    ("mutate", "why"),
    [
        (lambda v: v.update(unknownKey=True), "unknown top-level keys are errors"),
        (lambda v: v["image"].update(tag="latest"), "the latest tag is refused"),
        (
            lambda v: v["secrets"].update(keys=["SONAR_TOKEN_TYPO"]),
            "secret keys come from a fixed list",
        ),
        (
            lambda v: v["serve"].update(replicas=2),
            "serve has one replica: run state is per pod",
        ),
        (lambda v: v["networkPolicy"].update(enabled="yes"), "booleans are booleans"),
        (lambda v: v["podSecurity"].update(agentUid=0), "uid 0 is refused"),
        (
            lambda v: v.update(
                keyVault={
                    "enabled": True,
                    "vaultName": "kv-test",
                    "tenantId": "00000000-0000-0000-0000-000000000000",
                    "clientId": "00000000-0000-0000-0000-000000000000",
                    "objects": [{"alias": "SONAR_TOKEN", "objectName": "sonar_token"}],
                }
            ),
            "Key Vault object names cannot contain underscores",
        ),
    ],
)
def test_schema_rejects(mutate: Mutation, why: str) -> None:
    values = _base_values()
    mutate(values)
    errors = list(Draft202012Validator(_schema()).iter_errors(values))
    assert errors, why
