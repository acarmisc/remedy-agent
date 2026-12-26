"""The Java playbook and mission stay narrow, well-formed and verifiable."""

from __future__ import annotations

import json
import re
from pathlib import Path

import jsonschema
import yaml

from remedy.config.loader import deep_merge, load_mission
from remedy.fixers.playbook import BUILT_IN, expert_notes
from remedy.fixers.prompt import MAX_PROMPT_CHARS

ROOT = Path(__file__).resolve().parents[2]
MISSION = ROOT / "examples" / "missions" / "java-service.yaml"
DEFAULTS = ROOT / "examples" / "defaults.yaml"
SCHEMA = ROOT / "schemas" / "mission.schema.json"

HEADING = re.compile(r"^## (.*)$", re.M)
SECTION = re.compile(r"^## (S\d+)\n(.*?)(?=^## |\Z)", re.M | re.S)
EXPECTED_RULES = {
    "java:S1481",
    "java:S1118",
    "java:S1155",
    "java:S1066",
    "java:S1128",
    "java:S1854",
    "java:S1172",
    "java:S1192",
}


def test_java_playbook_is_well_formed_and_each_rule_has_three_parts() -> None:
    text = (BUILT_IN / "java.md").read_text(encoding="utf-8")
    assert text.startswith("# Language")
    general, *sections = re.split(r"^## ", text, flags=re.M)
    assert len(text) < MAX_PROMPT_CHARS
    keys = [key for heading in HEADING.findall(text) for key in heading.split()]
    assert all(re.fullmatch(r"S\d+", key) for key in keys)
    assert len(keys) == len(set(keys))

    lowered = general.lower()
    for term in (
        "java",
        "public",
        "exception",
        "override",
        "reflection",
        "suppresswarnings",
        "nosonar",
    ):
        assert term in lowered, term

    assert len(sections) == len(keys)
    for match in SECTION.finditer(text):
        body = match.group(2)
        assert "Fix:" in body, match.group(1)
        assert "Wrong:" in body, match.group(1)
        assert "Decline:" in body, match.group(1)


def test_java_mission_selects_only_the_rules_in_the_playbook() -> None:
    mission = load_mission(MISSION, defaults=DEFAULTS).mission
    assert mission.mode.value == "report"
    assert mission.fix.commands == ()
    assert mission.fix.llm is True

    allow = set(mission.select.rules.allow)
    assert allow == EXPECTED_RULES
    assert all(rule.startswith("java:") for rule in allow)
    text = (BUILT_IN / "java.md").read_text(encoding="utf-8")
    headings = {key for heading in HEADING.findall(text) for key in heading.split()}
    assert {rule.partition(":")[2] for rule in allow} == headings

    assert mission.select.paths.allow == ("src/main/java/**",)
    assert {"**/target/**", "**/build/**", "**/generated/**"} <= set(
        mission.select.paths.deny
    )


def test_java_mission_verifies_with_maven_wrapper_and_java_scanner_paths() -> None:
    mission = load_mission(MISSION, defaults=DEFAULTS).mission
    verify = mission.verify
    assert not verify.setup
    assert verify.build and verify.test
    for command in (*verify.build, *verify.test):
        assert command.startswith("./mvnw "), command
    assert any("compile" in command or "package" in command for command in verify.build)
    assert any("test" in command for command in verify.test)

    props = verify.scanner_properties
    assert props == {
        "sonar.sources": "src/main/java",
        "sonar.tests": "src/test/java",
        "sonar.java.binaries": "target/classes",
        "sonar.java.test.binaries": "target/test-classes",
    }
    assert all(
        not value.startswith("/") and ".." not in value for value in props.values()
    )
    assert "sonar.java.source" not in props


def test_java_rules_get_only_their_own_prompt_notes() -> None:
    notes = expert_notes(["java:S1481"])
    assert notes.startswith("# Language")
    assert "## S1481" in notes
    assert "## S1118" not in notes

    mission = load_mission(MISSION, defaults=DEFAULTS).mission
    all_notes = expert_notes(mission.select.rules.allow)
    for rule in mission.select.rules.allow:
        assert f"## {rule.partition(':')[2]}" in all_notes, rule


def test_java_mission_validates_against_the_json_schema() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    defaults = yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))
    raw = yaml.safe_load(MISSION.read_text(encoding="utf-8"))
    jsonschema.validate(
        deep_merge(defaults, raw), schema, cls=jsonschema.Draft202012Validator
    )
