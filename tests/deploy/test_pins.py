"""Pinned versions: one file, every value set, no floating tags."""

from __future__ import annotations

import re

from tests.deploy._files import DEPLOY, ROOT, WORKFLOWS, read_text

VERSIONS = DEPLOY / "versions.env"
DOCKERFILE = DEPLOY / "Dockerfile"
IMAGE_KEYS = (
    "PYTHON_IMAGE",
    "UV_IMAGE",
    "JAVA_IMAGE",
    "JDK_IMAGE",
    "GO_IMAGE",
    "RUST_IMAGE",
    "SCANNER_IMAGE",
    "NODE_IMAGE",
)
TOOLS = ("RUFF_VERSION", "BIOME_VERSION", "NPM_VERSION", "PNPM_VERSION", "YARN_VERSION")
REQUIRED_KEYS = {*IMAGE_KEYS, *TOOLS}


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in read_text(VERSIONS).splitlines():
        if not line or line.startswith("#"):
            continue
        assert re.fullmatch(r"[A-Z0-9_]+=\S+", line), (
            f"bad line in versions.env: {line!r}"
        )
        key, _, value = line.partition("=")
        pins[key] = value
    return pins


def test_versions_file_has_every_key_the_build_needs() -> None:
    assert set(_pins()) >= REQUIRED_KEYS


def test_every_image_is_pinned_by_tag_and_not_latest() -> None:
    for key in IMAGE_KEYS:
        value = _pins()[key]
        assert ":" in value.rsplit("/", 1)[-1], f"{key} has no tag"
        assert not value.endswith(":latest"), key


def test_toolchain_images_are_pinned_to_exact_versions() -> None:
    pins = _pins()
    assert re.fullmatch(r"golang:\d+\.\d+\.\d+-bookworm", pins["GO_IMAGE"])
    assert re.fullmatch(r"rust:\d+\.\d+\.\d+-bookworm", pins["RUST_IMAGE"])
    assert re.fullmatch(r"eclipse-temurin:21-jdk-jammy", pins["JDK_IMAGE"])


def test_ruff_is_pinned_to_an_exact_version() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", _pins()["RUFF_VERSION"])


def test_no_checksum_placeholder_remains_anywhere() -> None:
    scanned = [VERSIONS, DOCKERFILE, ROOT / "justfile", *WORKFLOWS.glob("*.yml")]
    for path in scanned:
        assert "REQUIRED_BEFORE_RELEASE" not in read_text(path), path.name


def test_dockerfile_declares_every_pin_as_an_argument() -> None:
    declared = set(
        re.findall(r"^ARG ([A-Z0-9_]+)", read_text(DOCKERFILE), re.MULTILINE)
    )
    assert declared >= REQUIRED_KEYS


def test_no_latest_tag_anywhere_in_deploy_or_ci() -> None:
    scanned = [
        DOCKERFILE,
        ROOT / "justfile",
        ROOT / "catalog-info.yaml",
        *WORKFLOWS.glob("*.yml"),
    ]
    scanned += list((DEPLOY / "helm" / "remedy-agent").rglob("*.yaml"))
    scanned += list((DEPLOY / "helm" / "remedy-agent").rglob("*.tpl"))
    scanned += [DEPLOY / "agentcore" / "template.yaml"]
    offenders: list[str] = []
    for path in scanned:
        for match in re.finditer(r"[:@]latest\b", read_text(path)):
            offenders.append(f"{path.relative_to(ROOT)}: {match.group(0)}")
    assert not offenders, offenders
