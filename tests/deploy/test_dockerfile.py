"""Dockerfile: stages, identities, PATH, toolchains, guards (text checks only)."""

from __future__ import annotations

import re

from tests.deploy._files import DEPLOY, read_text

DOCKERFILE = DEPLOY / "Dockerfile"


def _text() -> str:
    return read_text(DOCKERFILE)


def _stage(name: str) -> str:
    match = re.search(
        rf"^FROM .* AS {name}\n(.*?)(?=^FROM |\Z)", _text(), re.MULTILINE | re.DOTALL
    )
    assert match, name
    return match.group(0)


def _stages() -> list[str]:
    return re.findall(r"^FROM .* AS (\w+)$", _text(), re.MULTILINE)


def test_stages_and_default_target() -> None:
    stages = _stages()
    assert {"base", "python", "rust", "agentcore", "scanner", "rusttoolchain"} <= set(
        stages
    )
    # Without --target Docker builds the last stage: the non-root python target.
    assert stages[-1] == "default", stages
    assert "FROM python AS default" in _text()


def test_only_agentcore_runs_as_root() -> None:
    text = _text()
    assert len(re.findall(r"^USER 0:0$", text, re.MULTILINE)) == 1
    assert "USER 0:0" in _stage("agentcore")
    for stage in ("rust", "python"):
        assert "USER 10001:10001" in _stage(stage), stage


def test_no_docker_healthcheck() -> None:
    assert re.findall(r"^HEALTHCHECK\s+(?!NONE)", _text(), re.MULTILINE) == []


def test_entrypoint_is_tini_then_remedy() -> None:
    assert 'ENTRYPOINT ["tini", "--", "remedy"]' in _text()


def test_agent_venv_is_not_on_path_and_remedy_is_linked() -> None:
    text = _text()
    path_lines = re.findall(r"PATH=([^\\\n]+)", text)
    assert path_lines and all(".venv" not in line for line in path_lines)
    assert "ln -s /app/.venv/bin/remedy /usr/local/bin/remedy" in text


def test_rust_has_no_cargo_home_and_keeps_cargo_bin_on_path() -> None:
    rust = _stage("rust")
    assert "CARGO_HOME=" not in _text()
    assert "RUSTUP_HOME=/opt/rustup" in rust
    assert "PATH=/opt/cargo/bin" in rust


def test_rust_toolchain_comes_from_the_official_image_not_a_download() -> None:
    text = _text()
    assert "FROM ${RUST_IMAGE} AS rusttoolchain" in text
    assert "rustup component add clippy rustfmt" in text
    assert "rustup-init" not in text


def test_scanner_is_generic_and_checked_for_java_and_native_code() -> None:
    scanner = _stage("scanner")
    assert "--platform=linux/amd64" in scanner
    assert "/opt/sonar-scanner/jre" in scanner
    assert "^.ELF" in scanner


def test_ruff_is_installed_outside_the_agent_venv_in_the_python_target_only() -> None:
    assert "uv tool install" in _stage("python")
    assert "ruff==${RUFF_VERSION}" in _stage("python")
    assert "uv tool install" not in _stage("rust")


def test_skills_ship_in_the_wheel_not_as_a_copied_directory() -> None:
    text = _text()
    assert "skills/" not in text
    assert "REMEDY_SKILLS_DIR" not in text


def test_private_state_directory_is_owned_and_closed() -> None:
    text = _text()
    assert "REMEDY_STATE_DIR=/var/lib/remedy" in text
    assert "chmod 0700 /var/lib/remedy" in text


def test_no_pipe_to_shell_and_no_unverified_download() -> None:
    text = _text()
    assert not re.search(r"\|\s*(ba)?sh\b", text)
    assert "curl" not in text
