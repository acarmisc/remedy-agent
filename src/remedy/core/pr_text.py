"""Pull request text. Everything from Sonar or the model is untrusted markdown."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import quote

from remedy.core.models import CheckStatus, IssueGroup, RuleInfo, Usage, Verification

_MARKDOWN = re.compile(r"([\\`*_{}\[\]()#+!|<>~$])")
_LINKABLE = re.compile(r"(?i)\b(https?|gh-|www)")
# GitLab links !1, %1, &1 and $1, and notifies what they point to.
_GITLAB_REF = re.compile(r"([!%&$])(?=\d)")
_TICKET = re.compile(r"\b([A-Z][A-Z0-9_]+)-(?=\d)")
_ICON = {
    CheckStatus.PASSED: "✅ passed",
    CheckStatus.FAILED: "❌ failed",
    CheckStatus.SKIPPED: "➖ not run",  # noqa: RUF001
}


def plain(text: str, limit: int = 300) -> str:
    """One line that renders literally: no markup, links, mentions or issue refs."""
    visible = "".join(
        c if unicodedata.category(c)[0] != "C" else " " for c in text[: limit * 4]
    )
    line = " ".join(visible.split())
    if len(line) > limit:
        line = line[: limit - 1] + "…"
    escaped = _MARKDOWN.sub(r"\\\1", line)
    # A zero-width joiner stops GitHub from linking @user, #1, GH-1 and bare URLs.
    escaped = escaped.replace("@", "@\u200d").replace("\\#", "\\#\u200d")
    escaped = _GITLAB_REF.sub("\\1\u200d", escaped)
    # A tracker connected to the host can comment on, or close, the ticket it finds.
    escaped = _TICKET.sub("\\1\u200d-", escaped)
    return _LINKABLE.sub(lambda m: m[0][0] + "\u200d" + m[0][1:], escaped)


def branch_name(prefix: str, group: IssueGroup) -> str:
    rule = re.sub(r"[^a-z0-9]+", "-", group.rules[0].lower()).strip("-")[:40]
    return f"{prefix}{rule or 'fix'}-{group.id}"


def title(group: IssueGroup, rules: dict[str, RuleInfo]) -> str:
    count = len(group.issues)
    noun = "issue" if count == 1 else "issues"
    if len(group.rules) > 1:
        return f"fix: resolve {count} Sonar {noun} in {len(group.paths)} file(s)"
    rule = group.rules[0]
    name = " ".join(rules[rule].name.split())[:80] if rule in rules else ""
    suffix = f": {name}" if name else ""
    return f"fix: resolve {count} Sonar {noun} ({rule}){suffix}".replace("@", "")


def cost(usage: Usage) -> str:
    if usage.total_tokens and not usage.cost_usd:
        return "cost unknown (no price configured)"
    return f"${usage.cost_usd:.2f}"


def commit_message(
    group: IssueGroup, rules: dict[str, RuleInfo], run_id: str, mission: str
) -> str:
    return (
        f"{title(group, rules)}\n\n"
        f"Remedy-Run: {run_id}\nRemedy-Group: {group.id}\nRemedy-Mission: {mission}\n"
    )


def body(
    group: IssueGroup,
    rules: dict[str, RuleInfo],
    verification: Verification,
    *,
    summary: str,
    usage: Usage,
    fixer: str,
    run_id: str,
    sonar_url: str,
    project: str,
) -> str:
    lines = []
    if not verification.sonar_verified:
        lines += ["> [!WARNING]", "> **Not verified by Sonar.**", ""]
    lines += ["## Issues", "", "| Rule | Where | Message |", "|---|---|---|"]
    for issue in group.issues:
        link = (
            f"{sonar_url.rstrip('/')}/project/issues"
            f"?id={quote(project, safe='')}&open={quote(issue.key, safe='')}"
        )
        where = plain(f"{issue.path}:{issue.line or 1}", 200)
        lines.append(
            f"| [{plain(issue.rule)}]({link}) | {where} | {plain(issue.message)} |"
        )
    lines += ["", "## What changed", ""]
    lines.append(plain(summary, 1500) or "No summary was provided.")
    lines += ["", "## Evidence", "", "| Check | Result |", "|---|---|"]
    lines += [f"| {plain(c.name)} | {_ICON[c.status]} |" for c in verification.checks]
    for key in group.rules:
        if key in rules and rules[key].name:
            lines += ["", f"**{plain(key)}**: {plain(rules[key].name)}"]
    lines += [
        "",
        f"<sub>Fixer {plain(fixer)} · {usage.total_tokens} tokens · "
        f"{cost(usage)} · run `{run_id}` · group `{group.id}`. "
        "A person must review and merge. Closing it without merging tells the agent "
        "not to propose the same fix again.</sub>",
    ]
    return "\n".join(lines) + "\n"
