"""The seeded cases are sound: broken before, and passable by a correct fix."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.cases import CASES, Case
from evals.run import _passes

SOLUTIONS = {
    "unused-local-with-side-effect": (
        "def skip_header(rows):\n    next(rows)\n    return list(rows)\n"
    ),
    "mutable-default": (
        "def add(x, items=None):\n    items = [] if items is None else items\n"
        "    items.append(x)\n    return items\n"
    ),
    "bare-except": (
        "def number(text):\n    try:\n        return int(text)\n"
        "    except (TypeError, ValueError):\n        return None\n"
    ),
    "collapsible-if": (
        "def grade(score, bonus):\n    if (score > 50 or bonus) and score < 90:\n"
        "        return 'mid'\n    return 'other'\n"
    ),
}


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_case(case: Case, tmp_path: Path) -> None:
    target = tmp_path / "target.py"
    target.write_text(case.source)
    assert not _passes(case, tmp_path)
    target.write_text(SOLUTIONS[case.name])
    assert _passes(case, tmp_path)
