"""Compares engines on the seeded cases. It calls a paid model.

REMEDY_LLM_API_KEY=... uv run python -m evals.run --base-url URL --model ID \
    --price-in 3 --price-out 15 --cap 5
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast

from evals.cases import CASES, Case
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
        (root / "target.py").write_text(case.source)
        issue = Issue(
            key=case.name,
            rule=case.sonar_rule,
            severity=Severity.MEDIUM,
            message=case.message,
            path="target.py",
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
            lambda path: None if path == "target.py" else "out of scope",
            {"remedy.eval": case.name},
        )
        result = fixer.fix(_request(group, root))
        return _passes(case, root), result.usage


def _request(group: IssueGroup, root: Path) -> FixRequest:
    request = SimpleNamespace(
        group=group,
        rules=(),
        # The model fixer only needs the root of the workspace.
        workspace=SimpleNamespace(root=root),
        attempt=1,
        feedback="",
        previous_diff="",
        max_tokens=100_000,
        deadline=time.monotonic() + 300,
        cancel=threading.Event(),
    )
    return cast(FixRequest, request)


def _passes(case: Case, root: Path) -> bool:
    ruff = [sys.executable, "-m", "ruff", "check", "--isolated", "--no-cache"]
    lint = subprocess.run([*ruff, "--select", case.ruff_rule, "target.py"], cwd=root)
    behaviour = subprocess.run(
        [sys.executable, "-B", "-c", f"import target\n{case.expect}"], cwd=root
    )
    return lint.returncode == 0 and behaviour.returncode == 0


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
    for case in CASES:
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
