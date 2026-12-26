"""The Rust mission and playbook keep Clippy sandboxed and select notes by wildcard."""

from __future__ import annotations

import json
import re
from pathlib import Path

import jsonschema
import pytest
import yaml

from remedy.config.loader import deep_merge, load_mission
from remedy.fixers.playbook import BUILT_IN, expert_notes
from remedy.fixers.prompt import MAX_PROMPT_CHARS
from remedy.verify.scanner import ScanRequest, build_properties

ROOT = Path(__file__).resolve().parents[2]
MISSION = ROOT / "examples" / "missions" / "rust-service.yaml"
DEFAULTS = ROOT / "examples" / "defaults.yaml"
SCHEMA = ROOT / "schemas" / "mission.schema.json"
PLAYBOOK = BUILT_IN / "rust.md"
SECTION = re.compile(r"^## (.*)$", re.M)


def test_rust_mission_keeps_clippy_in_the_report_stage() -> None:
    mission = load_mission(MISSION, defaults=DEFAULTS).mission
    assert mission.mode.value == "report"
    assert mission.select.rules.allow == ("rust:*",)
    assert mission.select.paths.allow == ("src/**",)
    assert mission.select.paths.deny == ()
    assert mission.fix.commands == ()
    assert mission.fix.llm is True
    assert mission.verify.setup == ("cargo fetch --locked",)
    assert mission.verify.build == ("cargo build --locked",)
    assert mission.verify.test == ("cargo test --locked",)
    assert mission.verify.reports == (
        "mkdir -p target && rm -f target/clippy.json && "
        "cargo clippy --locked --message-format=json -- --cap-lints warn "
        "> target/clippy.json",
    )
    assert mission.verify.scanner_properties == {
        "sonar.rust.clippyReport.reportPaths": "target/clippy.json"
    }
    for stage in (*mission.verify.setup, *mission.verify.build, *mission.verify.test):
        assert "clippy" not in stage


def test_rust_mission_validates_against_the_schema() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    defaults = yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))
    raw = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    merged = deep_merge(defaults, raw)
    jsonschema.validate(merged, schema, cls=jsonschema.Draft202012Validator)


def test_scanner_imports_the_report_path_and_never_runs_clippy(
    tmp_path: Path,
) -> None:
    mission = load_mission(MISSION, defaults=DEFAULTS).mission
    request = ScanRequest(
        project_key="tmp-remedy-x",
        base_dir=tmp_path,
        host_url="https://sonar.example.test",
        repo_properties={},
        mission_properties=mission.verify.scanner_properties,
    )
    props = build_properties(
        {},
        request,
        work_dir=tmp_path / "work",
        metadata_path=tmp_path / "metadata",
    )
    assert props["sonar.rust.clippyReport.reportPaths"] == "target/clippy.json"
    assert props["sonar.rust.clippy.enable"] == "false"
    assert props["sonar.rust.clippy.enabled"] == "false"


def test_rust_wildcard_selects_general_and_all_rule_notes() -> None:
    notes = expert_notes(["rust:*"])
    assert notes.count("# Language") == 1
    headings = SECTION.findall(notes)
    assert headings == SECTION.findall(PLAYBOOK.read_text(encoding="utf-8"))
    assert headings
    assert all("*" in heading.split() for heading in headings)
    assert len(PLAYBOOK.read_text(encoding="utf-8")) < MAX_PROMPT_CHARS


def test_exact_rust_key_still_gets_wildcard_notes() -> None:
    # External Clippy keys vary by instance, so wildcard sections apply to every one.
    notes = expert_notes(["rust:S2259"])
    assert notes.startswith("# Language")
    expected = SECTION.findall(PLAYBOOK.read_text(encoding="utf-8"))
    assert SECTION.findall(notes) == expected


@pytest.mark.parametrize(
    "topic",
    [
        "unwrap",
        "expect(",
        "let _ =",
        "map_err",
        "panic!",
        "borrow",
        "public",
        "unsafe",
        "#[allow",
        "#[expect",
        "tests",
    ],
)
def test_rust_notes_cover_the_pack_topics(topic: str) -> None:
    assert topic in PLAYBOOK.read_text(encoding="utf-8").lower()
