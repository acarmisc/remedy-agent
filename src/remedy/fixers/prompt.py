"""The system prompt and the per-group task message.

Everything that came from Sonar, the repository or a command is wrapped as untrusted.
Each section has its own cap, so the total stays under MAX_PROMPT_CHARS and every cut
is marked.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path
from typing import Final

from remedy.core.models import Issue, IssueGroup, RuleInfo
from remedy.fixers._fs import FsError, Root
from remedy.fixers.playbook import expert_notes
from remedy.fixers.project import project_facts
from remedy.fixers.untrusted import UNTRUSTED_RULE, wrap_untrusted

MAX_PROMPT_CHARS: Final = 60_000
MAX_ISSUES: Final = 25
MAX_ISSUE_TEXT: Final = 600
MAX_RULE_CHARS: Final = 4_000
SNIPPET_CONTEXT: Final = 20
SNIPPET_BUDGET: Final = 30_000
MAX_FEEDBACK_CHARS: Final = 6_000
MAX_DIFF_CHARS: Final = 8_000

_SYSTEM_RESOURCE: Final = "prompts/system.md"


def system_prompt() -> str:
    return f"{_system_text()}\n\n{UNTRUSTED_RULE}"


def _system_text() -> str:
    return (
        files(__package__ or "remedy.fixers")
        .joinpath(_SYSTEM_RESOURCE)
        .read_text(encoding="utf-8")
    )


PROMPT_VERSION: Final = hashlib.sha256(
    b"".join(
        file.read_bytes()
        for folder in ("prompts", "playbook", ".")
        for file in sorted((Path(__file__).parent / folder).glob("*.*"))
        if file.suffix == ".md" or file == Path(__file__)
    )
).hexdigest()[:12]


def cut(text: str, limit: int, label: str) -> str:
    """Keep the first `limit` characters and say how many were removed."""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n[... {omitted} characters truncated from {label} ...]"


def render_task(
    *,
    group: IssueGroup,
    rules: Sequence[RuleInfo],
    attempt: int,
    feedback: str,
    previous_diff: str,
    checks: Sequence[str],
    root: Root,
    playbooks: Sequence[str] = (),
) -> str:
    shown = group.issues[:MAX_ISSUES]
    snippets = _snippets(root, shown)
    parts: list[str] = [
        f"Fix group {group.id}, attempt {attempt}. "
        f"{len(group.issues)} issue(s) in {len(group.paths)} file(s).",
    ]
    names = ", ".join(sorted(checks)) or "none"
    parts.append(f"## Checks\nNames for run_check: {names}")
    # Before the long sections: the final cut removes the end, and the model can read
    # source again but not the verifier's reason.
    if previous_diff:
        diff = cut(previous_diff, MAX_DIFF_CHARS, "the previous diff")
        parts.append(
            "## Previous attempt diff\n" + wrap_untrusted(diff, "previous diff")
        )
    if feedback:
        text = cut(feedback, MAX_FEEDBACK_CHARS, "the verifier feedback")
        parts.append(
            "## Verifier feedback\n" + wrap_untrusted(text, "verifier feedback")
        )
    rule_blocks = [_rule_block(rule) for rule in rules]
    parts.append(
        "## Rules\n" + "\n\n".join(rule_blocks) if rule_blocks else "## Rules\n(none)"
    )
    notes = expert_notes(group.rules, playbooks)
    if notes:
        parts.append("<expert-notes>\n" + notes + "\n</expert-notes>")
    facts = project_facts(root, group.paths[0])
    if facts:
        parts.append("## Project\n" + wrap_untrusted(facts, "project manifests"))
    parts.append("## Issues")
    for index, issue in enumerate(shown, start=1):
        parts.append(f"{index}. " + _issue_block(issue) + "\n" + snippets[issue.key])
    if len(group.issues) > MAX_ISSUES:
        parts.append(
            f"[{len(group.issues) - MAX_ISSUES} further issues are not listed; "
            "fix the listed ones.]"
        )
    return cut("\n\n".join(parts), MAX_PROMPT_CHARS, "the task")


def _rule_block(rule: RuleInfo) -> str:
    text = f"{rule.key}: {rule.name}\n{rule.description}".strip()
    return wrap_untrusted(
        cut(text, MAX_RULE_CHARS, f"rule {rule.key}"), f"rule {rule.key}"
    )


def _issue_block(issue: Issue) -> str:
    where = f"{issue.path}:{issue.line}" if issue.line is not None else issue.path
    text = f"{issue.rule} [{issue.severity.value}] at {where}\n{issue.message}"
    return wrap_untrusted(cut(text, MAX_ISSUE_TEXT, "an issue"), f"issue {issue.key}")


def _snippets(root: Root, issues: Sequence[Issue]) -> dict[str, str]:
    """Snippets keyed by issue key. A file is read once, through the confined root."""
    budget = SNIPPET_BUDGET // max(len(issues), 1)
    cache: dict[str, list[str] | str] = {}
    out: dict[str, str] = {}
    for issue in issues:
        if issue.line is None:
            out[issue.key] = "(file-level issue: no line)"
            continue
        if issue.path not in cache:
            try:
                cache[issue.path] = root.read_text(issue.path).text.split("\n")
            except FsError as exc:
                cache[issue.path] = f"(source unavailable: {exc})"
        lines_or_reason = cache[issue.path]
        if isinstance(lines_or_reason, str):
            out[issue.key] = lines_or_reason
            continue
        out[issue.key] = _window(issue, lines_or_reason, budget)
    return out


def _window(issue: Issue, lines: list[str], budget: int) -> str:
    if issue.line is None:
        return "(file-level issue: no line)"
    last_line = issue.end_line if issue.end_line is not None else issue.line
    if issue.line > len(lines):
        return "(line is outside the file)"
    # Less context rather than a cut, which would take away the line of the issue.
    for context in (SNIPPET_CONTEXT, 10, 3, 0):
        start = max(1, issue.line - context)
        end = min(len(lines), max(last_line, issue.line) + context)
        rendered = "\n".join(f"{n:6d}| {lines[n - 1]}" for n in range(start, end + 1))
        if len(rendered) <= budget:
            break
    text = cut(rendered, budget, f"the snippet of {issue.path}")
    return wrap_untrusted(text, f"file {issue.path}:{start}-{end}")
