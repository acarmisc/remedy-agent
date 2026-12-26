"""The Go mission and its playbook notes stay aligned and safe."""

from __future__ import annotations

import re
from pathlib import Path

import jsonschema
import yaml

from remedy.config.loader import deep_merge, explain, load_mission
from remedy.core.globs import matches_any
from remedy.fixers.playbook import BUILT_IN
from remedy.fixers.prompt import MAX_PROMPT_CHARS

ROOT = Path(__file__).resolve().parents[2]
MISSION = ROOT / "examples" / "missions" / "go-service.yaml"
DEFAULTS = ROOT / "examples" / "defaults.yaml"
SCHEMA = ROOT / "schemas" / "mission.schema.json"
SECTION = re.compile(r"^## (.*)$", re.M)


def _notes() -> str:
    return (BUILT_IN / "go.md").read_text(encoding="utf-8")


def _allowlist() -> list[str]:
    loaded = load_mission(MISSION, defaults=DEFAULTS)
    return list(loaded.mission.select.rules.allow)


def test_go_notes_are_well_formed_and_start_with_language_guidance() -> None:
    text = _notes()
    assert text.startswith("# Language")
    keys = [key for heading in SECTION.findall(text) for key in heading.split()]
    assert keys
    assert all(re.fullmatch(r"S\d+", key) for key in keys)
    assert len(keys) == len(set(keys))
    assert len(text) < MAX_PROMPT_CHARS
    for fact in ("go.mod", "public", "error", "nil", "goroutine", "cancel", "defer"):
        assert fact in text


def test_go_mission_allowlist_matches_the_playbook_sections() -> None:
    allowed = _allowlist()
    assert len(allowed) == len(set(allowed))
    keys = [key for heading in SECTION.findall(_notes()) for key in heading.split()]
    assert {rule.partition(":")[2] for rule in allowed} == set(keys)
    assert all(rule.startswith("go:S") for rule in allowed)


def test_go_mission_is_report_only_with_no_command_fixers() -> None:
    loaded = load_mission(MISSION, defaults=DEFAULTS)
    mission = loaded.mission
    assert mission.mode.value == "report"
    assert mission.fix.commands == ()
    assert mission.fix.llm is True
    assert mission.verify.setup == ("go mod download",)
    assert mission.verify.test == ("go test ./...",)
    assert mission.verify.build == ("go vet ./...",)


def test_go_mission_safe_paths() -> None:
    loaded = load_mission(MISSION, defaults=DEFAULTS)
    paths = loaded.mission.select.paths
    for allowed in ("cmd/api/main.go", "internal/store/store.go", "pkg/client.go"):
        assert matches_any(allowed, paths.allow)
        assert not matches_any(allowed, paths.deny)
    for denied in (
        "vendor/example.com/lib/x.go",
        "internal/generated/types.go",
        "internal/store/store.gen.go",
        "pkg/testdata/input.go",
        "deploy/main.go",
    ):
        assert not matches_any(denied, paths.allow) or matches_any(denied, paths.deny)


def test_go_mission_validates_against_schema_and_explains() -> None:
    schema = yaml.safe_load(SCHEMA.read_text(encoding="utf-8"))
    defaults = yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))
    raw = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    # The shared examples test owns the full schema check; this catches local drift.
    jsonschema.validate(
        deep_merge(defaults, raw), schema, cls=jsonschema.Draft202012Validator
    )
    loaded = load_mission(MISSION, defaults=DEFAULTS)
    rows = explain(loaded)
    assert rows == sorted(rows, key=lambda row: row[0])
