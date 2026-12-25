"""The model gets the notes for exactly its rules, and facts about the project."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from remedy.core.ports import RemedyError
from remedy.fixers._fs import Root
from remedy.fixers.playbook import BUILT_IN, check_dirs, expert_notes
from remedy.fixers.project import project_facts
from remedy.fixers.prompt import MAX_PROMPT_CHARS
from tests.fixers.helpers import write_tree

SECTION = re.compile(r"^## (.*)$", re.M)


def test_only_the_sections_of_the_group_are_included() -> None:
    notes = expert_notes(["typescript:S6582", "javascript:S6606"])
    assert notes.count("# Language") == 1
    assert SECTION.findall(notes) == ["S6582", "S6606"]


def test_an_unknown_rule_still_gets_the_language_notes() -> None:
    notes = expert_notes(["python:S999999"])
    assert notes.startswith("# Language")
    assert SECTION.findall(notes) == []
    assert expert_notes(["java:S1481"]) == ""


@pytest.mark.parametrize("language", ["python", "javascript"])
def test_every_section_is_well_formed_and_every_rule_has_one_home(
    language: str,
) -> None:
    text = (BUILT_IN / f"{language}.md").read_text()
    keys = [key for heading in SECTION.findall(text) for key in heading.split()]
    assert all(re.fullmatch(r"S\d+", key) for key in keys)
    assert len(keys) == len(set(keys))
    assert len(text) < MAX_PROMPT_CHARS


def test_the_rules_of_the_first_target_have_notes() -> None:
    script = (
        "S3735 S7764 S4325 S6759 S6551 S7781 S7744 S6594 S3776 S6478 S6582 S6819 "
        "S7735 S4624 S3358 S2004 S6772 S7776 S1135"
    )
    for language, keys in (("typescript", script), ("python", "S3776 S3358 S6903")):
        for key in keys.split():
            assert SECTION.search(expert_notes([f"{language}:{key}"])), key


def test_a_mission_can_add_its_own_notes(tmp_path: Path) -> None:
    (tmp_path / "python.md").write_text("## S1481\nHouse style.\n\n## S1\nNo.\n")
    check_dirs([str(tmp_path)])
    notes = expert_notes(["python:S1481"], [str(tmp_path)])
    assert notes.endswith("## S1481\nHouse style.")
    with pytest.raises(RemedyError):
        check_dirs([str(tmp_path / "absent")])


def test_facts_come_from_the_nearest_manifest(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": b'{"engines": {"node": ">=14"}}',
            "web/package.json": b'{"type": "module", "scripts": {"x": "secret"}}',
            "web/tsconfig.json": b'{ // comment\n "compilerOptions": {"strict": true}}',
            "pyproject.toml": b'[project]\nrequires-python = ">=3.9"\n',
        },
    )
    facts = project_facts(Root(tmp_path), "web/src/a.tsx")
    assert '"type": "module"' in facts
    assert '"strict": true' in facts
    assert "secret" not in facts and ">=14" not in facts
    assert ">=3.9" in project_facts(Root(tmp_path), "app/main.py")


def test_broken_or_absent_manifests_are_left_out(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": b"[1", "pyproject.toml": b"project = 3"})
    assert project_facts(Root(tmp_path), "a.js") == ""
    assert project_facts(Root(tmp_path), "a.py") == ""
