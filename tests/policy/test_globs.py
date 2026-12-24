from __future__ import annotations

import pytest

from remedy.verify.globs import matches, matches_any


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("a/b/c.py", "**/*.py", True),
        ("c.py", "**/*.py", True),
        ("a/c.pyx", "**/*.py", False),
        ("a/tests/x", "**/tests/**", True),
        ("tests", "**/tests/**", True),
        ("a/mytests/x", "**/tests/**", False),
        ("a", "a/**", True),
        ("a/x/y", "a/**", True),
        ("b/x", "a/**", False),
        (".env", "**/.env*", True),
        ("x/.env.local", "**/.env*", True),
        ("a/b", "a/**/b", True),
        ("a/x/y/b", "a/**/b", True),
        ("a/x/y/c", "a/**/b", False),
        ("Dockerfile.prod", "**/Dockerfile*", True),
        ("a//b", "a/b", True),
        ("./a/b", "a/b", True),
        ("ab", "a?", True),
        ("a/b", "a*", False),
        ("A/B", "a/b", False),
        ("/a/b", "a/b", True),
        ("a/b/c", "a/[bc]/c", True),
        ("a/d/c", "a/[!bc]/c", True),
    ],
)
def test_matches(path: str, pattern: str, expected: bool) -> None:
    assert matches(path, pattern) is expected


def test_double_star_segments_do_not_explode() -> None:
    deep = "/".join(["x"] * 60) + "/y"
    assert matches(deep, "**/**/**/**/y")
    assert not matches(deep, "**/**/**/**/z")


def test_matches_any() -> None:
    assert matches_any("a/lock.json", ["*.toml", "**/*.json"])
    assert not matches_any("a/lock.json", ["*.toml"])
