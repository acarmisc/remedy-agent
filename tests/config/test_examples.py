from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import yaml

from remedy.config.loader import (
    apply_overrides,
    deep_merge,
    explain,
    load_mission,
    load_missions,
)

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"
MISSIONS = EXAMPLES / "missions"
DEFAULTS = EXAMPLES / "defaults.yaml"
SCHEMA = ROOT / "schemas" / "mission.schema.json"


def test_all_examples_load_through_the_loader() -> None:
    names = load_missions(MISSIONS)
    assert set(names) == {
        "python-service",
        "web-app",
        "java-service",
        "go-service",
        "rust-service",
    }
    for path in names.values():
        loaded = load_mission(path, defaults=DEFAULTS)
        assert loaded.mission.mode.value == "report"


def test_examples_validate_against_json_schema() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    defaults = yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))
    for path in load_missions(MISSIONS).values():
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        merged = deep_merge(defaults, raw)
        jsonschema.validate(merged, schema, cls=jsonschema.Draft202012Validator)


def test_python_example_maps_sonar_rules_to_ruff() -> None:
    loaded = load_mission(MISSIONS / "python-service.yaml", defaults=DEFAULTS)
    by_rule = {c.rules[0]: c.command for c in loaded.mission.fix.commands}
    assert "F401" in by_rule["python:S1128"]
    assert "F841" in by_rule["python:S1481"]
    assert "--unsafe-fixes" in by_rule["python:S1481"]
    assert "--unsafe-fixes" not in by_rule["python:S1128"]
    assert all("--isolated" in command for command in by_rule.values())
    assert all("{paths}" in command for command in by_rule.values())


def test_web_example_never_uses_the_repository_biome_settings() -> None:
    loaded = load_mission(MISSIONS / "web-app.yaml", defaults=DEFAULTS)
    commands = [c.command for c in loaded.mission.fix.commands]
    assert commands
    assert all("--config-path=/opt/remedy/biome" in c for c in commands)
    assert any("tsc --noEmit" in c for c in loaded.mission.verify.build)


def test_examples_explain_without_errors() -> None:
    for path in load_missions(MISSIONS).values():
        rows = explain(load_mission(path, defaults=DEFAULTS))
        assert rows == sorted(rows, key=lambda row: row[0])


def test_repo_can_only_narrow_the_python_example() -> None:
    base = load_mission(MISSIONS / "python-service.yaml", defaults=DEFAULTS)
    narrowed = apply_overrides(
        base, b"enabled: true\nmax_issues_per_run: 3\ndeny_paths: ['scripts/**']\n"
    )
    assert narrowed.mission.select.max_issues_per_run == 3
    assert set(base.mission.select.paths.deny) <= set(
        narrowed.mission.select.paths.deny
    )
    assert "scripts/**" in narrowed.mission.select.paths.deny
    assert narrowed.mission.fix.commands == base.mission.fix.commands
