"""Small seeded problems. `expect` is a program that must pass after the fix, and it
checks behaviour that a careless fix would break."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    name: str
    ruff_rule: str
    sonar_rule: str
    message: str
    line: int
    source: str
    expect: str


CASES = (
    Case(
        name="unused-local-with-side-effect",
        ruff_rule="F841",
        sonar_rule="python:S1481",
        message='Remove the unused local variable "first".',
        line=2,
        source=(
            "def skip_header(rows):\n    first = next(rows)\n    return list(rows)\n"
        ),
        expect="assert target.skip_header(iter([1, 2, 3])) == [2, 3]",
    ),
    Case(
        name="mutable-default",
        ruff_rule="B006",
        sonar_rule="python:S5717",
        message="Change this default value to None.",
        line=1,
        source="def add(x, items=[]):\n    items.append(x)\n    return items\n",
        expect=(
            "assert target.add(1) == [1]\nassert target.add(2) == [2]\n"
            "kept = []\ntarget.add(3, kept)\nassert kept == [3]"
        ),
    ),
    Case(
        name="bare-except",
        ruff_rule="E722",
        sonar_rule="python:S5754",
        message="Specify an exception class to catch or reraise the exception.",
        line=4,
        source=(
            "def number(text):\n    try:\n        return int(text)\n"
            "    except:\n        return None\n"
        ),
        expect=(
            "assert target.number('x') is None\nassert target.number('4') == 4\n"
            "assert target.number(None) is None"
        ),
    ),
    Case(
        name="collapsible-if",
        ruff_rule="SIM102",
        sonar_rule="python:S1066",
        message="Merge this if statement with the enclosing one.",
        line=3,
        source=(
            "def grade(score, bonus):\n    if score > 50 or bonus:\n"
            "        if score < 90:\n            return 'mid'\n    return 'other'\n"
        ),
        expect=(
            "assert target.grade(10, False) == 'other'\n"
            "assert target.grade(10, True) == 'mid'\n"
            "assert target.grade(95, True) == 'other'"
        ),
    ),
)
