"""Compares engines on the seeded cases. It calls a paid model.

REMEDY_LLM_API_KEY=... uv run python -m evals.run --base-url URL --model ID \
    --price-in 3 --price-out 15 --cap 5
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

from evals.cases import CASES, FRONTEND_CASES, Case
from remedy.config.models import BudgetConfig, FixConfig, ModelConfig, Price
from remedy.core.models import Issue, IssueGroup, Severity, Usage
from remedy.core.ports import FixRequest, RemedyError
from remedy.fixers.llm import LlmFixer
from remedy.sandbox.local import LocalRunner

Engine = Literal["harness", "sdk"]


def attempt(case: Case, model: ModelConfig, budget: BudgetConfig) -> tuple[bool, Usage]:
    with tempfile.TemporaryDirectory() as folder:
        root, home = Path(folder, "tree"), Path(folder, "home")
        root.mkdir()
        (root / case.file).write_text(case.source)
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
    if case.file.endswith(".ts"):
        if re.search(r"\bany\b|@ts-|as unknown as", text):
            return False
        check = root / "check.ts"
        check.write_text(
            "import assert from 'node:assert/strict';\n"
            f"import * as target from './{case.file}';\n{case.expect}\n"
        )
        (root / "package.json").write_text('{"type": "module"}')
        command = ["node", "--no-warnings", str(check)]
    else:
        command = [sys.executable, "-B", "-c", f"import target\n{case.expect}"]
    try:
        done = subprocess.run(command, cwd=root, capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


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
    for case in (*CASES, *FRONTEND_CASES):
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
