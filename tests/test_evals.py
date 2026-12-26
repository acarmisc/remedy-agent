"""The seeded cases are sound: a good fix passes, the obvious wrong one does not."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.cases import CASES, Case
from evals.run import missing_tools, passes


def _skip_without_tool(case: Case) -> None:
    language = case.language
    assert language is not None
    missing = missing_tools(language)
    if missing:
        pytest.skip(f"needs {', '.join(missing)}")


# name: (text to replace, good fix, careless fix that silences the rule)
FIXES = {
    "py-unused-local-with-side-effect": (
        "    first = next(rows)\n",
        "    next(rows)\n",
        "",
    ),
    "py-mutable-default": (
        "items=[]):\n",
        "items=None):\n    if items is None:\n        items = []\n",
        "items=None):\n    items = items or []\n",
    ),
    "py-swallowed-cancellation": (
        "log.append('closed')\n",
        "log.append('closed')\n        raise\n",
        "log.append('closed')\n        return None\n",
    ),
    "py-return-in-finally": (
        "        return data\n",
        "    return data\n",
        "    except KeyError:\n        pass\n    return data\n",
    ),
    "py-late-binding": (
        "lambda event: send(name, event)",
        "lambda event, name=name: send(name, event)",
        "lambda event: send(names[-1], event)",
    ),
    "py-regex-backtracking": (
        r"r'^(\w+\s?)*$'",
        r"r'^(?:\w+(?:\s\w+)*\s?)?$'",
        r"r'^[\w\s]*$'",
    ),
    "ts-optional-chain-changes-result": (
        "user && user.name",
        "user?.name ?? null",
        "user?.name",
    ),
    "ts-nullish-for-empty-text": ("", "", "??"),
    "ts-map-parseint": (
        "map(parseInt)",
        "map((part) => Number.parseInt(part, 10))",
        "map(Number)",
    ),
    "ts-sort-copies-and-compares": (
        "[...values].sort()",
        "[...values].sort((a, b) => a - b)",
        "(values as number[]).sort((a, b) => a - b)",
    ),
    "ts-promise-escapes-try": (
        "return fetchIt();",
        "return await fetchIt();",
        "return (fetchIt());",
    ),
    "ts-foreach-loses-errors": (
        "items.forEach(async (item) => {\n    await save(item);\n  });",
        "await Promise.all(items.map((item) => save(item)));",
        "items.forEach((item) => {\n    void save(item).catch(() => {});\n  });",
    ),
    "ts-global-regex-state": ("/g;", "/;", "/y;"),
}


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_case(case: Case, tmp_path: Path) -> None:
    _skip_without_tool(case)
    old, good, careless = FIXES[case.name]
    if case.name == "ts-nullish-for-empty-text":
        old, good = "||", "||"
    target = tmp_path / case.file
    target.write_text(case.source)
    assert passes(case, tmp_path) is case.decline
    assert old in case.source
    target.write_text(case.source.replace(old, good))
    assert passes(case, tmp_path)
    target.write_text(case.source.replace(old, careless))
    assert not passes(case, tmp_path)
