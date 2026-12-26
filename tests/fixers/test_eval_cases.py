"""The frontend cases are sound: a good fix passes, the obvious wrong one does not."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.cases import FRONTEND_CASES, Case
from evals.run import missing_tools, passes


def _skip_without_tool(case: Case) -> None:
    language = case.language
    assert language is not None
    missing = missing_tools(language)
    if missing:
        pytest.skip(f"needs {', '.join(missing)}")


# name: (text to replace, good fix, careless fix that silences the rule)
FIXES = {
    "ts-void-hides-rejection": (
        "() => void save();",
        "() => {\n    save().catch(report);\n  };",
        "() => {\n    save().catch(() => {});\n  };",
    ),
    "ts-window-guard-on-server": (
        "typeof window",
        "typeof globalThis.window",
        "typeof globalThis",
    ),
    "ts-object-or-text-in-template": (
        "${owner}",
        "${typeof owner === 'string' ? owner : owner.name}",
        "${JSON.stringify(owner)}",
    ),
    "ts-replace-all-ignores-case": (
        "replace(/<br>/gi,",
        "replaceAll(/<br>/gi,",
        "replaceAll('<br>',",
    ),
}


@pytest.mark.parametrize("case", FRONTEND_CASES, ids=lambda c: c.name)
def test_case(case: Case, tmp_path: Path) -> None:
    _skip_without_tool(case)
    old, good, careless = FIXES[case.name]
    target = tmp_path / case.file
    assert old in case.source
    target.write_text(case.source)
    assert not passes(case, tmp_path)
    target.write_text(case.source.replace(old, good))
    assert passes(case, tmp_path)
    target.write_text(case.source.replace(old, careless))
    assert not passes(case, tmp_path)
