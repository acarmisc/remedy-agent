"""GitHub workflow rules: pinned actions, least privilege, no script injection."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from tests.deploy._files import ROOT, WORKFLOWS, load_yaml, read_text

WORKFLOW_FILES = sorted(WORKFLOWS.glob("*.yml"))
USES = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(/[A-Za-z0-9_./-]+)?@([0-9a-f]{40})$"
)
PIPELINE_PATTERN = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _doc(path: Path) -> dict[Any, Any]:
    doc: dict[Any, Any] = load_yaml(path)
    return doc


def _jobs(path: Path) -> dict[str, dict[str, Any]]:
    jobs: dict[str, dict[str, Any]] = _doc(path)["jobs"]
    return jobs


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = job.get("steps", [])
    return steps


def _triggers(path: Path) -> Any:
    doc = _doc(path)
    # PyYAML reads the bare key `on` as the boolean True.
    return doc.get(True, doc.get("on", {}))


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda p: p.name)
def test_every_uses_is_pinned_to_a_full_sha(path: Path) -> None:
    for job in _jobs(path).values():
        for step in _steps(job):
            uses = step.get("uses")
            if uses is not None:
                assert USES.fullmatch(uses), (
                    f"{path.name}: {uses} is not pinned to a SHA"
                )


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda p: p.name)
def test_workflow_and_jobs_declare_permissions(path: Path) -> None:
    if set(_triggers(path)) == {"workflow_call"}:
        # A called workflow that asks for more than its caller has does not start.
        assert "permissions" not in read_text(path).replace("`permissions`", "")
        return
    assert "permissions" in _doc(path), f"{path.name} has no top-level permissions"
    for name, job in _jobs(path).items():
        assert "permissions" in job, f"{path.name}:{name} has no job-level permissions"


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda p: p.name)
def test_run_blocks_do_not_interpolate_expressions(path: Path) -> None:
    # An expression inside a shell script is an injection vector. Use env: instead.
    for job in _jobs(path).values():
        for step in _steps(job):
            run = step.get("run")
            if run is not None:
                assert "${{" not in run, f"{path.name}: expression inside a run block"


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda p: p.name)
def test_no_pull_request_target_trigger(path: Path) -> None:
    assert "pull_request_target" not in _triggers(path), path.name


@pytest.mark.parametrize("name", ["mirror-ecr.yml", "evals.yml"])
def test_mirror_and_evals_are_manual_only(name: str) -> None:
    assert set(_triggers(WORKFLOWS / name)) == {"workflow_dispatch"}


def test_release_gate_runs_before_images_and_publish() -> None:
    jobs = _jobs(WORKFLOWS / "release.yml")
    assert "verify" in jobs["images"]["needs"]
    assert set(jobs["release"]["needs"]) >= {"verify", "images", "chart"}


def test_both_architectures_are_built_natively() -> None:
    build = _jobs(WORKFLOWS / "image.yml")["build"]["strategy"]["matrix"]
    assert build["target"] == ["runtime", "agentcore"]
    assert build["arch"] == ["amd64", "arm64"]
    assert {i["arch"]: i["runner"] for i in build["include"]} == {
        "amd64": "ubuntu-24.04",
        "arm64": "ubuntu-24.04-arm",
    }
    assert "qemu" not in read_text(WORKFLOWS / "image.yml")


def test_image_smoke_builds_java_go_and_rust_without_credentials() -> None:
    text = read_text(WORKFLOWS / "image.yml")
    for tool in (
        "javac -d",
        "go -C /tmp/go-project build",
        "rustc /tmp/rust/main.rs",
        "cargo clippy",
        "env -i PATH=",
        "JAVA_HOME=",
        "RUSTUP_HOME=",
        "RUSTUP_TOOLCHAIN=",
        "GOTOOLCHAIN=",
        "rust-toolchain.toml",
        "--tmpfs /tmp:rw,exec",
    ):
        assert tool in text, tool


def test_ci_builds_images_but_cannot_publish_them() -> None:
    job = _jobs(WORKFLOWS / "ci.yml")["image"]
    assert job["permissions"] == {"contents": "read"}
    assert "tags" not in job["with"]
    assert _jobs(WORKFLOWS / "release.yml")["images"]["with"]["tags"]


def test_mirror_uses_oidc_and_no_stored_keys() -> None:
    text = read_text(WORKFLOWS / "mirror-ecr.yml")
    assert "id-token: write" in text
    assert "secrets.AWS" not in text


def test_mirror_keeps_tokens_out_of_argv() -> None:
    text = read_text(WORKFLOWS / "mirror-ecr.yml")
    assert "curl -fsSL --config -" in text and "-H " not in text
    assert '--web-identity-token "file://$token_file"' in text


def test_evals_runs_only_in_the_gated_environment() -> None:
    assert _jobs(WORKFLOWS / "evals.yml")["evals"]["environment"] == "evals"


@pytest.mark.parametrize(
    "recipe",
    ["check:", "lint:", "typecheck:", "test ", "helm-lint:", "image "],
)
def test_justfile_has_the_gate_recipes(recipe: str) -> None:
    text = read_text(ROOT / "justfile")
    assert re.search(rf"^{re.escape(recipe)}", text, re.MULTILINE), recipe
