"""Compares engines on the seeded cases. It calls a paid model.

REMEDY_LLM_API_KEY=... uv run python -m evals.run --base-url URL --model ID \
    --price-in 3 --price-out 15 --cap 5
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final, Literal, cast

from evals.cases import CASES, FRONTEND_CASES, LANGUAGE_CASES, Case
from remedy.config.models import BudgetConfig, FixConfig, ModelConfig, Price
from remedy.core.models import Issue, IssueGroup, Severity, Usage
from remedy.core.ports import FixRequest, RemedyError
from remedy.fixers.llm import LlmFixer
from remedy.sandbox.local import LocalRunner

Engine = Literal["harness", "sdk"]
_TIMEOUT: Final = 20
TOOLS: Final[dict[str, tuple[str, ...]]] = {
    "python": (),
    "typescript": ("node",),
    "java": ("javac", "java"),
    "go": ("go",),
    "rust": ("rustc",),
}


def missing_tools(language: str) -> tuple[str, ...]:
    """Commands this language needs that are not installed on the host."""
    return tuple(tool for tool in TOOLS.get(language, ()) if shutil.which(tool) is None)


def attempt(case: Case, model: ModelConfig, budget: BudgetConfig) -> tuple[bool, Usage]:
    with tempfile.TemporaryDirectory() as folder:
        root, home = Path(folder, "tree"), Path(folder, "home")
        root.mkdir()
        target = root / case.file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(case.source)
        issue = Issue(
            key=case.name,
            rule=case.rule,
            severity=Severity.MEDIUM,
            message=case.message,
            path=case.file,
            line=case.line,
        )
        group = IssueGroup(id="0" * 12, issues=(issue,), fingerprints=(case.name,))
        fixer = LlmFixer(
            "eval",
            model,
            FixConfig(),
            budget,
            LocalRunner(root, home),
            {},
            lambda path: None if path == case.file else "out of scope",
            {"remedy.eval": case.name},
        )
        result = fixer.fix(_request(group, root))
        return passes(case, root), result.usage


def _request(group: IssueGroup, root: Path) -> FixRequest:
    tree = SimpleNamespace(root=root, files=lambda: [group.paths[0]])
    return FixRequest(
        group=group,
        rules=(),
        # The model fixer needs no more of the workspace than this.
        workspace=cast(Any, tree),
        attempt=1,
        feedback="",
        previous_diff="",
        model_id=None,
        max_tokens=100_000,
        deadline=time.monotonic() + 300,
        cancel=threading.Event(),
    )


def passes(case: Case, root: Path) -> bool:
    """The behaviour holds and the finding is gone, or was rightly left alone."""
    text = (root / case.file).read_text()
    unresolved = re.search(case.gone, text) is not None
    if unresolved and not (case.decline and text == case.source):
        return False
    language = case.language
    if language is None:
        raise ValueError("case has no language")
    if language == "python":
        module = Path(case.file).stem
        command = [
            sys.executable,
            "-B",
            "-c",
            f"import {module} as target\n{case.expect}",
        ]
        return _run(command, root)
    if language == "typescript":
        return _passes_typescript(case, root, text)
    if language == "java":
        return _passes_java(case, root)
    if language == "go":
        return _passes_go(case, root, text)
    if language == "rust":
        return _passes_rust(case, root)
    raise ValueError(f"unknown language: {language}")


def _run(command: list[str], root: Path, *, env: dict[str, str] | None = None) -> bool:
    try:
        done = subprocess.run(
            command, cwd=root, capture_output=True, timeout=_TIMEOUT, env=env
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return done.returncode == 0


def _passes_typescript(case: Case, root: Path, text: str) -> bool:
    if re.search(r"\bany\b|@ts-|as unknown as", text):
        return False
    check = root / "check.ts"
    check.write_text(
        "import assert from 'node:assert/strict';\n"
        f"import * as target from './{case.file}';\n{case.expect}\n"
    )
    (root / "package.json").write_text('{"type": "module"}')
    return _run(["node", "--no-warnings", str(check)], root)


def _passes_java(case: Case, root: Path) -> bool:
    (root / "Check.java").write_text(
        "import java.util.*;\n"
        "public class Check {\n"
        "  public static void main(String[] args) throws Exception {\n"
        f"{case.expect}\n"
        "  }\n"
        "}\n"
    )
    compile = ["javac", "-d", ".", case.file, "Check.java"]
    if not _run(compile, root):
        return False
    return _run(["java", "-ea", "-cp", ".", "Check"], root)


def _passes_go(case: Case, root: Path, text: str) -> bool:
    match = re.search(r"^\s*package\s+([A-Za-z_]\w*)", text, re.M)
    package = match.group(1) if match else "target"
    (root / "go.mod").write_text("module eval\n\ngo 1.22\n")
    (root / "target_test.go").write_text(
        f'package {package}\n\nimport "testing"\n\n'
        "func TestCheck(t *testing.T) {\n"
        f"{case.expect}\n"
        "}\n"
    )
    env = {
        **os.environ,
        "GOTOOLCHAIN": "local",
        "GOWORK": "off",
        "GOPROXY": "off",
        "GOFLAGS": "",
    }
    return _run(["go", "test", "-count=1", "."], root, env=env)


def _passes_rust(case: Case, root: Path) -> bool:
    (root / "check.rs").write_text(f"fn main() {{\n{case.expect}\n}}\n")
    lib = [
        "rustc",
        "--edition",
        "2021",
        "--crate-name",
        "target",
        "--crate-type",
        "lib",
        case.file,
        "-o",
        "libtarget.rlib",
    ]
    if not _run(lib, root):
        return False
    check = [
        "rustc",
        "--edition",
        "2021",
        "--extern",
        "target=libtarget.rlib",
        "check.rs",
        "-o",
        "check",
    ]
    if not _run(check, root):
        return False
    return _run([str(root / "check")], root)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--price-in", type=float, required=True, help="USD per 1M")
    parser.add_argument("--price-out", type=float, required=True, help="USD per 1M")
    parser.add_argument("--cap", type=float, default=5, help="stop at this many USD")
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    spent = 0.0
    engines: tuple[Engine, ...] = ("harness", "sdk")
    print("engine   case                             passed  tokens    USD")
    totals: dict[Engine, list[float]] = {engine: [0, 0, 0, 0.0] for engine in engines}
    for case in (*CASES, *FRONTEND_CASES, *LANGUAGE_CASES):
        missing = missing_tools(case.language or "")
        if missing:
            print(f"skipped  {case.name}: needs {', '.join(missing)}", flush=True)
            continue
        for _ in range(args.repeat):
            for engine in engines:
                if spent >= args.cap:
                    sys.exit(f"stopped at the {args.cap} USD cap")
                price = Price(input=args.price_in, output=args.price_out)
                model = ModelConfig(
                    base_url=args.base_url,
                    default=args.model,
                    engine=engine,
                    prices={args.model: price},
                )
                budget = BudgetConfig(usd_per_run=max(args.cap - spent, 0.01))
                ok, usage = attempt(case, model, budget)
                spent += usage.cost_usd
                row = totals[engine]
                row[0] += ok
                row[1] += 1
                row[2] += usage.total_tokens
                row[3] += usage.cost_usd
                print(
                    f"{engine:8} {case.name:32} {ok!s:6} {usage.total_tokens:7} "
                    f"{usage.cost_usd:7.4f}",
                    flush=True,
                )
    for engine, (passed, runs, tokens, cost) in totals.items():
        print(
            f"{engine}: {passed:.0f}/{runs:.0f} passed, "
            f"{tokens:.0f} tokens, {cost:.4f} USD"
        )


if __name__ == "__main__":
    try:
        main()
    except RemedyError as exc:
        sys.exit(f"error: {exc}")
