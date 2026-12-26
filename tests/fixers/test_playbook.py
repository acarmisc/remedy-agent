"""The model gets the notes for exactly its rules, and facts about the project."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from remedy.core.ports import RemedyError
from remedy.fixers._fs import Root
from remedy.fixers.playbook import BUILT_IN, LANGUAGES, check_dirs, expert_notes
from remedy.fixers.project import MAX_FACTS, project_facts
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
    assert expert_notes(["kotlin:S1481"]) == ""


def test_java_go_and_rust_map_to_their_own_playbooks(tmp_path: Path) -> None:
    assert LANGUAGES["typescript"] == "javascript"
    for language in ("java", "go", "rust"):
        assert LANGUAGES[language] == language
        (tmp_path / f"{language}.md").write_text(
            f"# Language\n{language} notes.\n\n## S1\nRule note.\n"
        )
    check_dirs([str(tmp_path)])
    for language in ("java", "go", "rust"):
        notes = expert_notes([f"{language}:S1"], [str(tmp_path)])
        assert f"{language} notes." in notes
        assert "## S1" in notes


def test_a_star_section_matches_an_exact_rust_rule(tmp_path: Path) -> None:
    (tmp_path / "rust.md").write_text("## * custom-rust\nWildcard note.\n")
    (tmp_path / "go.md").write_text(
        "# Language\nGo notes.\n\n## * wildcard\nGo wildcard note.\n"
    )
    notes = expert_notes(["rust:S2259"], [str(tmp_path)])
    assert notes.count("# Language") == 1
    assert notes.count("## * custom-rust") == 1
    assert "Wildcard note." in notes
    assert "Go wildcard note." not in notes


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


@pytest.mark.parametrize("suffix", [".vue", ".svelte", ".astro"])
def test_js_framework_files_get_js_project_facts(tmp_path: Path, suffix: str) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": b'{"type": "module"}',
            "tsconfig.json": b'{ "compilerOptions": { "strict": true } }',
            ".nvmrc": b"20\n",
        },
    )
    facts = project_facts(Root(tmp_path), f"src/Component{suffix}")
    assert '"type": "module"' in facts
    assert '"strict": true' in facts
    assert "20" in facts


def test_large_package_json_is_not_cut_early(tmp_path: Path) -> None:
    dependencies = {f"pkg{n:03}": "1.0.0" for n in range(100)}
    payload = json.dumps({"type": "module", "dependencies": dependencies}).encode()
    write_tree(tmp_path, {"package.json": payload})
    facts = project_facts(Root(tmp_path), "src/a.ts")
    assert 1500 < len(facts) <= MAX_FACTS
    assert '"pkg099": "1.0.0"' in facts


def test_broken_or_absent_manifests_are_left_out(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": b"[1", "pyproject.toml": b"project = 3"})
    assert project_facts(Root(tmp_path), "a.js") == ""
    assert project_facts(Root(tmp_path), "a.py") == ""


def test_java_manifests_are_parsed_without_secrets(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "pom.xml": (
                b'<project xmlns="http://maven.apache.org/POM/4.0.0"><properties>'
                b"<java.version>17</java.version>"
                b"<db.password>hunter2</db.password></properties><build><plugins>"
                b"<plugin><artifactId>maven-compiler-plugin</artifactId>"
                b"<configuration><release>17</release></configuration></plugin>"
                b"</plugins></build><dependencies><dependency>"
                b"<groupId>org.example</groupId><artifactId>lib</artifactId>"
                b"<version>2.3</version></dependency></dependencies></project>"
            ),
            "build.gradle": (
                b"plugins { id 'java' }\n"
                b"sourceCompatibility = '17'\n"
                b"implementation 'org.example:lib:2.3'\n"
            ),
            "gradle.properties": (b"org.gradle.java.home=/jdk17\nsecret.password=x\n"),
        },
    )
    facts = project_facts(Root(tmp_path), "src/main/java/a/Target.java")
    assert '"java.version": "17"' in facts
    assert '"release": "17"' in facts
    assert '"artifactId": "lib"' in facts and '"version": "2.3"' in facts
    assert "sourceCompatibility" in facts
    assert "org.example:lib:2.3" in facts
    assert "org.gradle.java.home" in facts
    assert "hunter2" not in facts and "secret.password" not in facts


def test_gradle_filters_keys_and_url_credentials(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "build.gradle": (
                b"sourceCompatibility = '17'\n"
                b"implementation 'org.example:lib:2.3'\n"
                b"implementation 'com.example:apiKey:1.0'\n"
                b'javaVersion = providers.gradleProperty("signingKey")\n'
                b"implementation 'https://deploy:pw@repo.example/lib.jar'\n"
            ),
            "gradle.properties": (
                b"org.gradle.java.home=/jdk17\n"
                b"gradle.proxy=https://deploy:pw@repo.example\n"
            ),
        },
    )
    facts = project_facts(Root(tmp_path), "Target.java")
    assert "sourceCompatibility" in facts
    assert "org.example:lib:2.3" in facts
    assert "org.gradle.java.home" in facts
    assert "apiKey" not in facts
    assert "signingKey" not in facts
    assert "repo.example" not in facts
    assert "gradle.proxy" not in facts


def test_go_manifests_are_parsed(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "go.mod": (
                b"module example.com/app\n\ngo 1.22\n\ntoolchain go1.22.1\n\n"
                b"require (\n  github.com/x/y v1.2.3 // indirect\n)\n"
            ),
            "go.work": b"go 1.22\nuse (\n ./app\n)\n",
        },
    )
    facts = project_facts(Root(tmp_path), "app/main.go")
    assert '"module": "example.com/app"' in facts
    assert '"go": "1.22"' in facts
    assert '"toolchain": "go1.22.1"' in facts
    assert "github.com/x/y v1.2.3" in facts
    assert "./app" in facts


def test_rust_manifests_are_parsed(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "Cargo.toml": (
                b'[package]\nname = "x"\nedition = "2021"\n'
                b'rust-version = "1.75"\n\n[dependencies]\n'
                b'serde = { version = "1.0", features = ["derive"] }\n'
            ),
            "rust-toolchain.toml": (
                b'[toolchain]\nchannel = "1.76.0"\ncomponents = ["rustfmt"]\n'
            ),
        },
    )
    facts = project_facts(Root(tmp_path), "src/main.rs")
    assert '"edition": "2021"' in facts
    assert '"rust-version": "1.75"' in facts
    assert '"version": "1.0"' in facts and '"derive"' in facts
    assert '"channel": "1.76.0"' in facts


def test_legacy_plain_rust_toolchain_is_read(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "Cargo.toml": b'[package]\nedition = "2021"\n',
            "rust-toolchain": b"  1.76.0 \n",
        },
    )
    facts = project_facts(Root(tmp_path), "src/main.rs")
    assert '"channel": "1.76.0"' in facts


def test_cargo_workspace_package_inheritance(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "Cargo.toml": (
                b'[workspace]\nmembers = ["crates/app"]\n\n'
                b'[workspace.package]\nedition = "2021"\n'
                b'rust-version = "1.75"\n\n'
                b'[dependencies]\nserde = "1"\n'
            ),
            "crates/app/Cargo.toml": (
                b'[package]\nname = "app"\nedition.workspace = true\n'
                b"rust-version.workspace = true\n\n"
                b'[dependencies]\nanyhow = "1"\n'
            ),
        },
    )
    facts = project_facts(Root(tmp_path), "crates/app/src/main.rs")
    assert '"edition": "2021"' in facts
    assert '"rust-version": "1.75"' in facts
    assert "anyhow" in facts
    assert "serde" not in facts


@pytest.mark.parametrize("ancestor", [None, b"[workspace.package\n"])
def test_cargo_workspace_inheritance_needs_a_valid_ancestor(
    tmp_path: Path, ancestor: bytes | None
) -> None:
    tree = {
        "crates/app/Cargo.toml": (
            b'[package]\nname = "app"\nedition.workspace = true\n'
            b"rust-version.workspace = true\n"
        )
    }
    if ancestor is not None:
        tree["Cargo.toml"] = ancestor
    write_tree(tmp_path, tree)
    facts = project_facts(Root(tmp_path), "crates/app/src/main.rs")
    assert '"edition"' not in facts
    assert '"rust-version"' not in facts
    assert '"workspace": true' not in facts


def test_malformed_new_manifests_are_left_out(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "pom.xml": b"<!DOCTYPE x [<!ENTITY a 'b'>]><project/>",
            "Cargo.toml": b"[package\n",
            "rust-toolchain.toml": b"toolchain = 3\n",
            "go.mod": b"// nothing\n",
        },
    )
    assert project_facts(Root(tmp_path), "A.java") == ""
    assert project_facts(Root(tmp_path), "main.go") == ""
    assert project_facts(Root(tmp_path), "main.rs") == ""


def test_unknown_extensions_get_no_project_facts(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": b'{"type": "module"}'})
    assert project_facts(Root(tmp_path), "notes.txt") == ""


def test_manifest_facts_are_capped(tmp_path: Path) -> None:
    lines = "\n".join(f"implementation 'g{i}:a:v{i}'" for i in range(500))
    write_tree(tmp_path, {"build.gradle": lines.encode()})
    facts = project_facts(Root(tmp_path), "Target.java")
    assert 0 < len(facts) <= MAX_FACTS


def test_xml_and_toml_manifests_are_scanned_up_to_the_cap(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "Cargo.toml": b"#" * 100_001 + b'\n[package]\nedition = "2021"\n',
            "pom.xml": (
                b"<!--"
                + b"x" * 100_000
                + b"--><project><properties><java.version>17</java.version>"
                b"</properties></project>"
            ),
        },
    )
    assert project_facts(Root(tmp_path), "src/main.rs") == ""
    assert project_facts(Root(tmp_path), "Target.java") == ""
