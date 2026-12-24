"""What the project runs on: the versions that decide which fix is possible.

Everything here is repository content, so the caller wraps it as untrusted.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any, Final

from remedy.fixers._fs import FsError, Root

MAX_FACTS: Final = 4_000
_TSCONFIG_CHARS: Final = 1_500


def project_facts(root: Root, path: str) -> str:
    """Facts from the manifests nearest to `path`. Unreadable files are left out: they
    only cost precision."""
    readers: tuple[tuple[str, Callable[[str], str]], ...]
    if path.endswith((".py", ".pyi")):
        readers = (("pyproject.toml", _pyproject), (".python-version", str.strip))
    else:
        readers = (
            ("package.json", _package),
            ("tsconfig.json", lambda text: text[:_TSCONFIG_CHARS]),
            (".nvmrc", str.strip),
        )
    facts = []
    for name, read in readers:
        found = _nearest(root, path, name)
        if found is None:
            continue
        where, text = found
        try:
            facts.append(f"{where}:\n{read(text)}")
        except (ValueError, TypeError, AttributeError):
            continue
    return "\n\n".join(facts)[:MAX_FACTS]


def _nearest(root: Root, path: str, name: str) -> tuple[str, str] | None:
    for parent in PurePosixPath(path).parents:
        candidate = str(parent / name)
        try:
            return candidate, root.read_text(candidate).text
        except FsError:
            continue
    return None


def _pyproject(text: str) -> str:
    data: dict[str, Any] = tomllib.loads(text)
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
