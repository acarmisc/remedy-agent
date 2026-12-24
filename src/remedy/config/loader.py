"""Loads mission files and applies repository overrides. Fails closed.

Layers, lowest first: built-in model defaults, an optional defaults file, the mission
file. A repository's `.remedy.yaml` is applied after that and can only narrow.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from remedy.config.models import Mission, RepoOverrides
from remedy.core.ports import RemedyError

MAX_BYTES = 256 * 1024
OVERRIDE_FILE = ".remedy.yaml"
MISSION_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_MAX_REPORTED_ERRORS = 10
_SECRET_KEY = re.compile(
    r"token|secret|passw|credential|api_?key|private_?key", re.IGNORECASE
)
_URL_USERINFO = re.compile(r"(?<=://)[^/@\s]+@")
_MERGE_TAG = "tag:yaml.org,2002:merge"


class ConfigError(RemedyError):
    """A configuration file is invalid. Messages name the file and key, never values."""


class MissionDisabledError(ConfigError):
    """The repository's override turned the mission off."""


@dataclass(frozen=True)
class LoadedMission:
    mission: Mission
    origins: dict[str, str]


class _Rejected(Exception):
    def __init__(self, reason: str, mark: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.mark: Any = mark


class _StrictLoader(yaml.SafeLoader):
    """Safe loader that refuses what a mission has no use for: anchors, aliases,
    explicit tags, merge keys and duplicate keys. Anchors and aliases are how a small
    file expands into a large one, so they are refused even when they are harmless."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        # PyYAML's event API is untyped; Any keeps the checks below readable.
        event: Any = self.peek_event()  # type: ignore[no-untyped-call]
        if isinstance(event, yaml.AliasEvent):
            raise _Rejected("aliases are not allowed", event.start_mark)
        if isinstance(event, yaml.NodeEvent) and (
            event.anchor is not None or getattr(event, "tag", None) is not None
        ):
            raise _Rejected(
                "anchors and explicit YAML tags are not allowed", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> Any:
        if isinstance(node, yaml.MappingNode):
            seen: set[str] = set()
            for key_node, _ in node.value:
                if not isinstance(key_node, yaml.ScalarNode):
                    raise _Rejected(
                        "only scalar mapping keys are allowed", key_node.start_mark
                    )
                if key_node.tag == _MERGE_TAG:
                    raise _Rejected("merge keys are not allowed", key_node.start_mark)
                if key_node.value in seen:
                    raise _Rejected(
                        f"duplicate key {key_node.value!r}", key_node.start_mark
                    )
                seen.add(key_node.value)
        return super().construct_mapping(node, deep=deep)


def _at(mark: Any) -> str:
    return "" if mark is None else f" (line {mark.line + 1})"


def _read(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(MAX_BYTES + 1)
    except OSError:
        raise ConfigError(f"{path.name}: cannot read file") from None


def _parse(raw: bytes, label: str) -> dict[str, Any]:
    if len(raw) > MAX_BYTES:
        raise ConfigError(f"{label}: larger than {MAX_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{label}: not valid UTF-8") from None
    try:
        data = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - strict subclass
    except _Rejected as exc:
        raise ConfigError(f"{label}: {exc.reason}{_at(exc.mark)}") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise ConfigError(f"{label}: invalid YAML{_at(mark)}") from None
    except RecursionError:
        raise ConfigError(f"{label}: nesting is too deep") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{label}: the document root must be a mapping")
    return data


def deep_merge(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
    """Mappings merge key by key; every other value, lists included, is replaced."""
    out = copy.deepcopy(base)
    for key, value in top.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _flat(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Dotted leaf keys. Lists and empty mappings are leaves."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            out.update(_flat(value, f"{path}."))
        else:
            out[path] = value
    return out


def _describe(label: str, exc: ValidationError, *, hint: str = "") -> str:
    lines: list[str] = []
    for err in exc.errors(include_url=False)[:_MAX_REPORTED_ERRORS]:
        dotted = ".".join(str(part) for part in err["loc"]) or "(root)"
        message = str(err["msg"]).removeprefix("Value error, ")
        if err["type"] == "extra_forbidden":
            message = "unknown key" + (f"; {hint}" if hint else "")
        lines.append(f"{label}: {dotted}: {message}")
    return "\n".join(lines)


def _validate_mission(data: dict[str, Any], label: str) -> Mission:
    try:
        return Mission.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_describe(label, exc)) from None


def load_mission(path: Path, *, defaults: Path | None = None) -> LoadedMission:
    mission_raw = _parse(_read(path), path.name)
    defaults_raw = (
        _parse(_read(defaults), defaults.name) if defaults is not None else {}
    )
    merged = deep_merge(defaults_raw, mission_raw)
    mission = _validate_mission(merged, path.name)

    dumped = _flat(mission.model_dump(mode="json"))
    mission_leaves = set(_flat(mission_raw))
    defaults_leaves = set(_flat(defaults_raw))
    origins: dict[str, str] = {}
    for key in dumped:
        if key in mission_leaves:
            origins[key] = "mission"
        elif key in defaults_leaves:
            origins[key] = "defaults-file"
        else:
            origins[key] = "default"
    return LoadedMission(mission=mission, origins=origins)


def _validate_overrides(data: dict[str, Any]) -> RepoOverrides:
    allowed = ", ".join(sorted(RepoOverrides.model_fields))
    hint = f"repository overrides may only narrow; allowed keys: {allowed}"
    try:
        return RepoOverrides.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_describe(OVERRIDE_FILE, exc, hint=hint)) from None


def _tightest(current: int, proposed: int | None) -> int:
    return current if proposed is None else min(current, proposed)


def _union(current: tuple[str, ...], added: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys([*current, *added]))


def apply_overrides(loaded: LoadedMission, raw: bytes | None) -> LoadedMission:
    """Narrow a loaded mission with the repository's `.remedy.yaml`.

    The file is untrusted. Deny lists are unioned, limits take the minimum, and
    `enabled: false` raises. Anything unparsable or oversized raises ConfigError."""
    if raw is None:
        return loaded
    overrides = _validate_overrides(_parse(raw, OVERRIDE_FILE))
    name = loaded.mission.mission
    if not overrides.enabled:
        raise MissionDisabledError(f"mission {name!r} is disabled by {OVERRIDE_FILE}")

    data = loaded.mission.model_dump(mode="python")
    data["select"]["rules"]["deny"] = _union(
        data["select"]["rules"]["deny"], overrides.deny_rules
    )
    data["select"]["paths"]["deny"] = _union(
        data["select"]["paths"]["deny"], overrides.deny_paths
    )
    data["select"]["max_issues_per_run"] = _tightest(
        data["select"]["max_issues_per_run"], overrides.max_issues_per_run
    )
    data["group"]["max_issues_per_pr"] = _tightest(
        data["group"]["max_issues_per_pr"], overrides.max_issues_per_pr
    )
    data["delivery"]["max_open_prs"] = _tightest(
        data["delivery"]["max_open_prs"], overrides.max_open_prs
    )
    data["fix"]["max_changed_files"] = _tightest(
        data["fix"]["max_changed_files"], overrides.max_changed_files
    )
    data["fix"]["max_changed_lines"] = _tightest(
        data["fix"]["max_changed_lines"], overrides.max_changed_lines
    )
    narrowed = _validate_mission(data, OVERRIDE_FILE)

    before = _flat(loaded.mission.model_dump(mode="json"))
    after = _flat(narrowed.model_dump(mode="json"))
    origins = dict(loaded.origins)
    for key, value in after.items():
        if before.get(key) != value:
            origins[key] = "repo"
    return LoadedMission(mission=narrowed, origins=origins)


def _mask(key: str, value: Any) -> Any:
    if _SECRET_KEY.search(key):
        return "***"
    if isinstance(value, str):
        return _URL_USERINFO.sub("***@", value)
    return value


def explain(loaded: LoadedMission) -> list[tuple[str, Any, str]]:
    """Every effective leaf value with the layer that set it, sorted by key.
    Values that look like credentials are masked."""
    flat = _flat(loaded.mission.model_dump(mode="json"))
    return [
        (key, _mask(key, flat[key]), loaded.origins.get(key, "default"))
        for key in sorted(flat)
    ]


def load_missions(directory: Path) -> dict[str, Path]:
    """Map each mission name to its file. A file's stem must equal its `mission:`.

    Symlinks that resolve outside the directory are refused, and the returned paths
    are resolved, so later lookups cannot be redirected."""
    root = directory.resolve()
    if not root.is_dir():
        raise ConfigError(f"{directory.name}: not a directory")
    found: dict[str, Path] = {}
    for entry in sorted(root.glob("*.yaml")):
        target = entry.resolve()
        if not target.is_relative_to(root):
            raise ConfigError(f"{entry.name}: link leaves the missions directory")
        if not target.is_file():
            raise ConfigError(f"{entry.name}: not a regular file")
        stem = entry.stem
        if not MISSION_NAME.match(stem):
            raise ConfigError(f"{entry.name}: file name is not a valid mission name")
        data = _parse(_read(target), entry.name)
        if data.get("mission") != stem:
            raise ConfigError(f"{entry.name}: 'mission' must equal the file name")
        found[stem] = target
    return found


def find_mission(directory: Path, name: str) -> Path:
    """Resolve a mission name given by a caller. The name is checked before any path
    is built, so it cannot point outside the directory."""
    if not MISSION_NAME.fullmatch(name):
        raise ConfigError("invalid mission name")
    missions = load_missions(directory)
    if name not in missions:
        raise ConfigError(f"no mission named {name!r} in {directory.name}")
    return missions[name]
