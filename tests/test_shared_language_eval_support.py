"""Language checks run real local tools and skip only the tool they need."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.cases import Case
from evals.run import missing_tools, passes


def _case(
    rule: str,
    source: str,
    expect: str,
    **changes: object,
) -> Case:
    return Case(
        name="synthetic",
        rule=rule,
        message="seeded finding",
        line=1,
        source=source,
        gone=r"NEVER_PRESENT",
        expect=expect,
        **changes,  # type: ignore[arg-type]
    )


def _skip_without(language: str) -> None:
    missing = missing_tools(language)
    if missing:
        pytest.skip(f"needs {', '.join(missing)}")


def test_case_file_is_explicitly_language_aware() -> None:
    assert _case("python:S1", "x = 1\n", "").file == "target.py"
    assert _case("typescript:S1", "export {};\n", "").file == "target.ts"
    assert _case("javascript:S1", "export {};\n", "").file == "target.ts"
    assert _case("java:S1", "class Target {}\n", "").file == "Target.java"
    assert _case("go:S1", "package target\n", "").file == "target.go"
    assert _case("rust:S1", "pub fn f() {}\n", "").file == "target.rs"
    assert _case("java:S1", "class Target {}\n", "", filename="Main.java").file == (
        "Main.java"
    )
    assert _case("java:S1", "x = 1\n", "", language="python").file == "target.py"
    with pytest.raises(ValueError):
        _case("kotlin:S1", "fun f() {}\n", "")


def test_python_cases_need_no_node(tmp_path: Path) -> None:
    assert missing_tools("python") == ()
    case = _case(
        "python:S1",
        "def value():\n    return 1\n",
        "assert target.value() == 1",
    )
    (tmp_path / case.file).write_text(case.source)
    assert passes(case, tmp_path)


def test_java_check_passes_for_a_good_fix_and_fails_otherwise(tmp_path: Path) -> None:
    _skip_without("java")
    good = (
        "public class Target {\n"
        "  public static int inc(int x) {\n    return x + 1;\n  }\n}\n"
    )
    bad = (
        "public class Target {\n"
        "  public static int inc(int x) {\n    return x;\n  }\n}\n"
    )
    expect = 'if (Target.inc(1) != 2) throw new AssertionError("bad");'
    case = _case("java:S1", good, expect)
    target = tmp_path / case.file
    target.write_text(good)
    assert passes(case, tmp_path)
    target.write_text(bad)
    assert not passes(case, tmp_path)


def test_go_check_passes_for_a_good_fix_and_fails_otherwise(tmp_path: Path) -> None:
    _skip_without("go")
    good = "package calc\n\nfunc Inc(x int) int {\n\treturn x + 1\n}\n"
    bad = "package calc\n\nfunc Inc(x int) int {\n\treturn x\n}\n"
    expect = 'if Inc(1) != 2 {\n\t\tt.Fatal("bad")\n\t}'
    case = _case("go:S1", good, expect)
    target = tmp_path / case.file
    target.write_text(good)
    assert passes(case, tmp_path)
    target.write_text(bad)
    assert not passes(case, tmp_path)


def test_rust_check_passes_for_a_good_fix_and_fails_otherwise(tmp_path: Path) -> None:
    _skip_without("rust")
    good = "pub fn inc(x: i32) -> i32 {\n    x + 1\n}\n"
    bad = "pub fn inc(x: i32) -> i32 {\n    x\n}\n"
    expect = "assert_eq!(target::inc(1), 2);"
    case = _case("rust:S1", good, expect)
    target = tmp_path / case.file
    target.write_text(good)
    assert passes(case, tmp_path)
    target.write_text(bad)
    assert not passes(case, tmp_path)
