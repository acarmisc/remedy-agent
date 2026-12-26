"""The new language cases reject the obvious behaviour-breaking fix."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from evals import run as eval_run
from evals.cases import LANGUAGE_CASES, Case
from evals.run import missing_tools, passes

FIXES = {
    "java-unused-local-keeps-call": (
        "int ignored = record();",
        "record();",
        "",
    ),
    "java-emptiness-keeps-polarity": (
        "items.size() > 0",
        "!items.isEmpty()",
        "items.isEmpty()",
    ),
    "go-bool-comparison-keeps-input": (
        "return flag == true",
        "return flag",
        "return true",
    ),
    "go-self-comparison-detects-nan": (
        "package target\n\nfunc IsNumber(x float64) bool {\n\treturn x == x\n}\n",
        'package target\n\nimport "math"\n\nfunc IsNumber(x float64) bool {\n'
        "\treturn !math.IsNaN(x)\n}\n",
        'package target\n\nimport "math"\n\nfunc IsNumber(x float64) bool {\n'
        "\treturn true\n}\n",
    ),
    "rust-unwrap-becomes-none": (
        "Some(*values.first().unwrap())",
        "values.first().copied()",
        "Some(values.first().copied().unwrap_or_default())",
    ),
    "rust-length-zero-keeps-meaning": (
        "values.len() == 0",
        "values.is_empty()",
        "values.len() != 0",
    ),
}


@pytest.mark.parametrize("case", LANGUAGE_CASES, ids=lambda c: c.name)
def test_language_case(case: Case, tmp_path: Path) -> None:
    assert case.language is not None
    missing = missing_tools(case.language)
    if missing:
        pytest.skip(f"needs {', '.join(missing)}")
    old, good, careless = FIXES[case.name]
    target = tmp_path / case.file
    target.write_text(case.source)
    assert not passes(case, tmp_path)
    assert old in case.source
    target.write_text(case.source.replace(old, good))
    assert passes(case, tmp_path)
    target.write_text(case.source.replace(old, careless))
    assert not passes(case, tmp_path)


def test_paid_eval_skips_a_missing_toolchain_before_calling_the_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    case = LANGUAGE_CASES[-1]
    monkeypatch.setattr(eval_run, "CASES", ())
    monkeypatch.setattr(eval_run, "FRONTEND_CASES", ())
    monkeypatch.setattr(eval_run, "LANGUAGE_CASES", (case,))
    monkeypatch.setattr(eval_run, "missing_tools", lambda _language: ("rustc",))

    def unexpected_attempt(*args: object) -> None:
        raise AssertionError("a missing toolchain must not spend model tokens")

    monkeypatch.setattr(eval_run, "attempt", unexpected_attempt)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "evals",
            "--base-url",
            "http://unused",
            "--model",
            "unused",
            "--price-in",
            "1",
            "--price-out",
            "1",
        ],
    )
    eval_run.main()
    assert "skipped" in capsys.readouterr().out
