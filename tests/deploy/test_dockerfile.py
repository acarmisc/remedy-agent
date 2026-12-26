"""Dockerfile: stages, identities, PATH, toolchains, guards (text checks only)."""

from __future__ import annotations

import re

from tests.deploy._files import DEPLOY, ROOT, load_yaml, read_text

DOCKERFILE = DEPLOY / "Dockerfile"


def _text() -> str:
    return read_text(DOCKERFILE)


def _stage(name: str) -> str:
    match = re.search(
        rf"^FROM [^\n]* AS {name}\n(.*?)(?=^FROM |\Z)",
        _text(),
        re.MULTILINE | re.DOTALL,
    )
    assert match, name
    return match.group(0)


def _stages() -> list[str]:
    return re.findall(r"^FROM .* AS ([\w-]+)$", _text(), re.MULTILINE)


def test_stages_and_default_target() -> None:
    stages = _stages()
    assert {"base", "runtime", "agentcore", "scanner", "node"} <= set(stages)
    # Without --target Docker builds the last stage: the non-root runtime.
    assert stages[-1] == "default", stages
    assert "FROM runtime AS default" in _text()


def test_only_agentcore_runs_as_root() -> None:
    text = _text()
    assert len(re.findall(r"^USER 0:0$", text, re.MULTILINE)) == 1
    assert "USER 0:0" in _stage("agentcore")
    assert "USER 10001:10001" in _stage("runtime")


def test_no_docker_healthcheck() -> None:
    assert re.findall(r"^HEALTHCHECK\s+(?!NONE)", _text(), re.MULTILINE) == []


def test_entrypoint_is_tini_then_remedy() -> None:
    assert 'ENTRYPOINT ["tini", "--", "remedy"]' in _text()


def test_agent_venv_is_not_on_path_and_remedy_is_linked() -> None:
    text = _text()
    path_lines = re.findall(r"PATH=([^\\\n]+)", text)
    assert path_lines and all(".venv" not in line for line in path_lines)
    assert "ln -s /app/.venv/bin/remedy /usr/local/bin/remedy" in text


def test_scanner_is_generic_and_checked_for_java_and_native_code() -> None:
    scanner = _stage("scanner")
    # No command may run in the amd64-only stage, or arm64 builds need emulation.
    assert "RUN" not in _stage("scanner-files")
    assert "/opt/sonar-scanner/jre" in scanner
    assert "^.ELF" in scanner


def test_runtime_has_all_toolchains_and_every_pin_is_in_scope() -> None:
    runtime = _stage("runtime")
    for tool in (
        "/uv",
        "bin/node",
        "ruff==${RUFF_VERSION}",
        "biome@${BIOME_VERSION}",
        "COPY --from=jdk /opt/java/openjdk /opt/java/openjdk",
        "COPY --from=go /usr/local/go /usr/local/go",
        "COPY --from=rust /usr/local/rustup /usr/local/rustup",
        "COPY --from=rust /usr/local/cargo/bin /opt/rust/bin",
    ):
        assert tool in runtime, tool
    # A global ARG is empty inside a stage that does not declare it again.
    for pin in set(re.findall(r"\$\{([A-Z]+_VERSION)\}", runtime)):
        assert f"ARG {pin}\n" in runtime, pin
    assert "deploy/biome.json /opt/remedy/biome/biome.json" in runtime


def test_rust_binaries_are_separate_from_node_in_shared_local_bin() -> None:
    runtime = _stage("runtime")
    assert "COPY --from=rust /usr/local/cargo/bin /opt/rust/bin" in runtime
    assert "COPY --from=rust /usr/local/cargo/bin /usr/local/bin" not in runtime
    assert "COPY --from=node /usr/local/bin/node /usr/local/bin/node" in runtime
    path = re.search(r"PATH=([^\\\n]+)", _text())
    assert path and "/opt/rust/bin" in path.group(1)
    assert "/usr/local/bin" in path.group(1)


def test_rust_stage_installs_clippy() -> None:
    assert "rustup component add clippy" in _stage("rust")


def test_runtime_pins_rust_and_go_toolchains_against_repository_files() -> None:
    runtime = _stage("runtime")
    versions = read_text(DEPLOY / "versions.env")
    rust = re.search(r"^RUST_IMAGE=rust:(\d+\.\d+\.\d+)-", versions, re.M)
    assert rust
    assert f"RUSTUP_TOOLCHAIN={rust.group(1)}" in runtime
    assert "GOTOOLCHAIN=local" in runtime


def test_runtime_toolchain_environment_is_explicit() -> None:
    text = _text()
    assert "JAVA_HOME=/opt/java/openjdk" in text
    assert "RUSTUP_HOME=/usr/local/rustup" in text
    path = re.search(r"PATH=([^\\\n]+)", text)
    assert path and all(
        part in path.group(1)
        for part in ("/opt/java/openjdk/bin", "/usr/local/go/bin", "/usr/local/bin")
    )
    # Cargo must use the sandbox HOME, not a shared global cache.
    assert re.search(r"CARGO_HOME\s*=", text) is None


def test_private_state_directory_is_owned_and_closed() -> None:
    text = _text()
    assert "REMEDY_STATE_DIR=/var/lib/remedy" in text
    assert "chmod 0700 /var/lib/remedy" in text


def test_no_pipe_to_shell_and_no_unverified_download() -> None:
    text = _text()
    assert not re.search(r"\|\s*(ba)?sh\b", text)
    assert "curl" not in text


def test_every_copied_file_reaches_the_build_context() -> None:
    """The last matching line of .dockerignore wins, as in Docker."""
    rules = [
        line
        for line in read_text(ROOT / ".dockerignore").splitlines()
        if line and not line.startswith("#")
    ]
    copies = re.findall(r"^COPY (?!--from)(.+)$", _text(), re.M)
    sources = [w for c in copies for w in c.split()[:-1] if not w.startswith("--")]
    assert "deploy/agentcore/entry.sh" in sources
    for source in sources:
        assert (ROOT / source).exists(), source
        ignored = False
        for rule in rules:
            pattern = rule.removeprefix("!")
            if source == pattern or source.startswith(pattern + "/"):
                ignored = not rule.startswith("!")
        assert not ignored, source


def test_scan_exceptions_are_narrow_and_expire() -> None:
    entries = load_yaml(ROOT / "deploy/trivyignore.yaml")["vulnerabilities"]
    for entry in entries:
        assert entry["statement"] and entry["expired_at"], entry["id"]
        assert all(p.endswith("/package.json") for p in entry["paths"]), entry["id"]
