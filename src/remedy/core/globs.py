"""Path globs with `**` for Python 3.12, where PurePosixPath.full_match does not exist.

`*`, `?` and `[...]` match inside one path segment. `**` as a whole segment matches
zero or more segments. Matching is case-sensitive; callers that need case-insensitive
rules lower-case both sides.
"""

from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatchcase
from functools import lru_cache


def _segments(pattern: str) -> tuple[str, ...]:
    parts: list[str] = []
    for part in pattern.split("/"):
        if part in ("", "."):
            continue
        if part == "**" and parts and parts[-1] == "**":
            continue
        parts.append(part)
    return tuple(parts)


@lru_cache(maxsize=4096)
def _match(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        if not rest:
            return True
        return any(_match(rest, path[i:]) for i in range(len(path) + 1))
    if not path:
        return False
    return fnmatchcase(path[0], head) and _match(rest, path[1:])


def matches(path: str, pattern: str) -> bool:
    """True when the whole path matches the pattern. Leading slashes are ignored."""
    return _match(_segments(pattern), _segments(path))


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(matches(path, pattern) for pattern in patterns)
