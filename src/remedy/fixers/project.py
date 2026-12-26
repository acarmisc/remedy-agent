"""What the project runs on: the versions that decide which fix is possible.

Everything here is repository content, so the caller wraps it as untrusted.
"""

from __future__ import annotations

import json
import re
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath
from typing import Any, Final

from remedy.fixers._fs import FsError, Root

MAX_FACTS: Final = 4_000
_FACT_CHARS: Final = 1_500
_TSCONFIG_CHARS: Final = 1_500
_SCAN_CHARS: Final = 100_000
_MAX_ANCESTORS: Final = 40

_PYTHON_SUFFIXES: Final = {".py", ".pyi"}
_JS_SUFFIXES: Final = {
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".vue",
    ".svelte",
    ".astro",
}

Reader = Callable[[str], str]

_SECRET_WORDS: Final = ("password", "secret", "token", "credential", "key")
_URL_CREDENTIALS: Final = re.compile(r"://[^/\s@]+@")
_GRADLE_SETTING: Final = re.compile(
    r"\b(sourceCompatibility|targetCompatibility|languageVersion|jvmToolchain|"
    r"JavaLanguageVersion|jvmTarget|javaVersion|toolchain)\b"
)
_GRADLE_DEPENDENCY: Final = re.compile(
    r"^(implementation|api|compileOnly|compileOnlyApi|runtimeOnly|"
    r"testImplementation|testCompileOnly|testRuntimeOnly|annotationProcessor|"
    r"kapt|ksp|classpath)\b"
)


def _contains_secret(text: str) -> bool:
    lower = text.lower()
    return any(word in lower for word in _SECRET_WORDS) or bool(
        _URL_CREDENTIALS.search(text)
    )


def project_facts(root: Root, path: str) -> str:
    """Facts from the manifests nearest to `path`. Unreadable files are left out: they
    only cost precision."""
    facts = []
    for name, read, capped in _readers(path):
        found = _nearest(root, path, name)
        if found is None:
            continue
        where, text = found
        try:
            rendered = _cargo(text, root, where) if name == "Cargo.toml" else read(text)
        except (ValueError, TypeError, AttributeError, ET.ParseError):
            continue
        if rendered:
            if capped:
                rendered = rendered[:_FACT_CHARS]
            facts.append(f"{where}:\n{rendered}")
    return "\n\n".join(facts)[:MAX_FACTS]


def _readers(path: str) -> tuple[tuple[str, Reader, bool], ...]:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in _PYTHON_SUFFIXES:
        return (
            ("pyproject.toml", _pyproject, False),
            (".python-version", str.strip, False),
        )
    if suffix in _JS_SUFFIXES:
        return (
            ("package.json", _package, False),
            ("tsconfig.json", lambda text: text[:_TSCONFIG_CHARS], False),
            (".nvmrc", str.strip, False),
        )
    if suffix == ".java":
        return (
            ("pom.xml", _pom, True),
            ("build.gradle", _gradle, True),
            ("build.gradle.kts", _gradle, True),
            ("gradle.properties", _gradle_properties, True),
        )
    if suffix == ".go":
        return (("go.mod", _go_mod, True), ("go.work", _go_work, True))
    if suffix == ".rs":
        return (
            ("Cargo.toml", _cargo, True),
            ("rust-toolchain.toml", _rust_toolchain, True),
            ("rust-toolchain", _rust_toolchain_plain, True),
        )
    return ()


def _nearest(root: Root, path: str, name: str) -> tuple[str, str] | None:
    for parent in PurePosixPath(path).parents:
        candidate = str(parent / name)
        try:
            return candidate, root.read_text(candidate).text
        except FsError:
            continue
    return None


def _facts(payload: Mapping[str, Any]) -> str:
    if not payload:
        raise ValueError("no relevant facts")
    return json.dumps(payload, default=str)


def _pyproject(text: str) -> str:
    data: dict[str, Any] = tomllib.loads(text[:_SCAN_CHARS])
    project = data.get("project", {})
    poetry = data.get("tool", {}).get("poetry", {}).get("dependencies", {})
    facts = {
        "requires-python": project.get("requires-python") or poetry.get("python"),
        "dependencies": project.get("dependencies") or poetry,
    }
    return json.dumps(facts, default=str)


def _package(text: str) -> str:
    data: dict[str, Any] = json.loads(text)
    keys = ("type", "engines", "browserslist", "dependencies", "devDependencies")
    return json.dumps({key: data[key] for key in keys if key in data})


def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _children(node: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in node if _local(child.tag) == name]


def _child(node: ET.Element, name: str) -> ET.Element | None:
    matches = _children(node, name)
    return matches[0] if matches else None


def _text(node: ET.Element, name: str) -> str | None:
    child = _child(node, name)
    if child is None or child.text is None:
        return None
    value = child.text.strip()
    return value or None


def _relevant_property(name: str) -> bool:
    lower = name.lower()
    return not _contains_secret(name) and any(
        word in lower
        for word in ("java", "jdk", "compiler", "release", "kotlin", "jvm")
    )


def _pom(text: str) -> str:
    scanned = text[:_SCAN_CHARS]
    # Entities and DTDs are refused; ElementTree does not resolve external ones.
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", scanned):
        raise ValueError("DTD is not supported")
    root = ET.fromstring(scanned)  # noqa: S314
    facts: dict[str, Any] = {}
    properties = _child(root, "properties")
    if properties is not None:
        selected = {
            _local(prop.tag): prop.text.strip()
            for prop in properties
            if prop.text and prop.text.strip() and _relevant_property(_local(prop.tag))
        }
        if selected:
            facts["properties"] = selected
    compiler: dict[str, str] = {}
    for plugin in root.iter():
        if _local(plugin.tag) != "plugin":
            continue
        if _text(plugin, "artifactId") != "maven-compiler-plugin":
            continue
        config = _child(plugin, "configuration")
        if config is None:
            continue
        for key in ("release", "source", "target"):
            value = _text(config, key)
            if value:
                compiler[key] = value
    if compiler:
        facts["compiler"] = compiler
    dependencies: list[dict[str, str]] = []
    containers = list(_children(root, "dependencies"))
    for management in _children(root, "dependencyManagement"):
        containers += _children(management, "dependencies")
    for container in containers:
        for dependency in _children(container, "dependency"):
            coordinate: dict[str, str] = {}
            for key in ("groupId", "artifactId", "version", "scope"):
                value = _text(dependency, key)
                if value:
                    coordinate[key] = value
            if coordinate:
                dependencies.append(coordinate)
    if dependencies:
        facts["dependencies"] = dependencies[:20]
    return _facts(facts)


def _gradle(text: str) -> str:
    settings: list[str] = []
    dependencies: list[str] = []
    for raw in text[:_SCAN_CHARS].splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line or _contains_secret(line):
            continue
        if _GRADLE_DEPENDENCY.match(line):
            if len(dependencies) < 20:
                dependencies.append(line[:200])
        elif _GRADLE_SETTING.search(line) and len(settings) < 15:
            settings.append(line[:200])
        if len(settings) >= 15 and len(dependencies) >= 20:
            break
    facts: dict[str, Any] = {}
    if settings:
        facts["settings"] = settings
    if dependencies:
        facts["dependencies"] = dependencies
    return _facts(facts)


def _gradle_properties(text: str) -> str:
    facts: dict[str, Any] = {}
    for raw in text[:_SCAN_CHARS].splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "!")):
            continue
        match = re.match(r"([^=:\s]+)\s*[=:]\s*(.*)", line)
        if match is None:
            continue
        key, value = match.group(1), match.group(2).strip()
        lower = key.lower()
        if not value or _contains_secret(key) or _URL_CREDENTIALS.search(value):
            continue
        if any(
            word in lower
            for word in ("java", "jdk", "jvm", "toolchain", "kotlin", "gradle")
        ):
            facts[key] = value[:200]
        if len(facts) >= 20:
            break
    return _facts(facts)


def _go_manifest(text: str, scalars: set[str], blocks: set[str]) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    entries: dict[str, list[str]] = {name: [] for name in blocks}
    section: str | None = None
    for raw in text[:_SCAN_CHARS].splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if section is not None:
            if line == ")":
                section = None
            elif len(entries[section]) < 40:
                entries[section].append(line[:200])
            continue
        parts = line.split(None, 1)
        keyword = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        if keyword in blocks and rest == "(":
            section = keyword
        elif keyword in blocks and rest:
            if len(entries[keyword]) < 40:
                entries[keyword].append(rest[:200])
        elif keyword in scalars and rest:
            facts[keyword] = rest
    for name, values in entries.items():
        if values:
            facts[name] = values
    return facts


def _go_mod(text: str) -> str:
    return _facts(
        _go_manifest(
            text,
            scalars={"module", "go", "toolchain"},
            blocks={"require", "replace", "exclude"},
        )
    )


def _go_work(text: str) -> str:
    return _facts(_go_manifest(text, scalars={"go", "toolchain"}, blocks={"use"}))


def _pick(data: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: data[key] for key in keys if key in data}


def _cargo_deps(section: Any) -> dict[str, Any]:
    if not isinstance(section, dict):
        return {}
    deps: dict[str, Any] = {}
    for name, spec in section.items():
        if isinstance(spec, str):
            deps[str(name)] = spec[:200]
        elif isinstance(spec, dict):
            entry: dict[str, Any] = {}
            for key in (
                "version",
                "features",
                "optional",
                "default-features",
                "workspace",
                "package",
            ):
                if key not in spec:
                    continue
                value = spec[key]
                if key == "features" and isinstance(value, list):
                    value = [str(item)[:100] for item in value[:20]]
                elif isinstance(value, str):
                    value = value[:200]
                entry[key] = value
            if entry:
                deps[str(name)] = entry
        if len(deps) >= 30:
            break
    return deps


def _workspace_package(root: Root, manifest: str) -> dict[str, Any]:
    start = str(PurePosixPath(manifest).parent)
    for _ in range(_MAX_ANCESTORS):
        found = _nearest(root, start, "Cargo.toml")
        if found is None:
            break
        where, text = found
        start = str(PurePosixPath(where).parent)
        try:
            data: dict[str, Any] = tomllib.loads(text[:_SCAN_CHARS])
        except (ValueError, TypeError):
            continue
        workspace = data.get("workspace")
        if not isinstance(workspace, dict):
            continue
        package = workspace.get("package")
        if isinstance(package, dict):
            return _pick(package, ("edition", "rust-version"))
    return {}


def _cargo(text: str, root: Root | None = None, where: str = "") -> str:
    data: dict[str, Any] = tomllib.loads(text[:_SCAN_CHARS])
    facts: dict[str, Any] = {}
    package = data.get("package")
    if isinstance(package, dict):
        selected: dict[str, Any] = {}
        workspaces: dict[str, Any] | None = None
        for key in ("edition", "rust-version"):
            if key not in package:
                continue
            value = package[key]
            if isinstance(value, dict) and value.get("workspace") is True:
                if root is not None and where:
                    if workspaces is None:
                        workspaces = _workspace_package(root, where)
                    inherited = workspaces.get(key)
                    if isinstance(inherited, str) and inherited:
                        selected[key] = inherited[:200]
            else:
                selected[key] = value
        if selected:
            facts["package"] = selected
    workspace = data.get("workspace")
    if isinstance(workspace, dict):
        ws: dict[str, Any] = {}
        wsp = workspace.get("package")
        if isinstance(wsp, dict):
            selected = _pick(wsp, ("edition", "rust-version"))
            if selected:
                ws["package"] = selected
        if "resolver" in workspace:
            ws["resolver"] = workspace["resolver"]
        deps = _cargo_deps(workspace.get("dependencies"))
        if deps:
            ws["dependencies"] = deps
        if ws:
            facts["workspace"] = ws
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        deps = _cargo_deps(data.get(section))
        if deps:
            facts[section] = deps
    return _facts(facts)


def _rust_toolchain(text: str) -> str:
    data: dict[str, Any] = tomllib.loads(text[:_SCAN_CHARS])
    toolchain = data.get("toolchain", data)
    if not isinstance(toolchain, dict):
        raise ValueError("no toolchain table")
    return _facts(_pick(toolchain, ("channel", "components", "targets", "profile")))


def _rust_toolchain_plain(text: str) -> str:
    channel = next(
        (line.strip() for line in text[:_SCAN_CHARS].splitlines() if line.strip()),
        "",
    )
    if not channel:
        raise ValueError("empty toolchain")
    return _facts({"channel": channel[:200]})
