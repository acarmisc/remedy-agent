"""What every code host shares: the machine blocks that carry the agent's memory, and
the checks on a branch and on a commit before anything is pushed.

Markers in descriptions and in the status issue are only trusted when the author is our
identity.
"""

from __future__ import annotations

import html
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from remedy.core.models import Attempt, StopReason
from remedy.core.ports import Workspace
from remedy.vcs.errors import VcsError
from remedy.vcs.git import CommitPlan, GitWorkspace
from remedy.vcs.http import as_dict, as_list

log = logging.getLogger(__name__)

PR_BODY_LIMIT: Final = 65_536
STATUS_TITLE: Final = "Remedy status"
STATUS_BODY_LIMIT: Final = 60_000
_LATEST: Final = 100
MAX_HISTORY: Final = 1000
MAX_READ_BYTES: Final = 1024 * 1024
MAX_FINGERPRINTS: Final = 200
MAX_MARKER_CHARS: Final = 8192
_ID: Final = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_FINGERPRINT: Final = re.compile(r"[\w.:/@+=-]{1,128}")
SHA: Final = re.compile(r"[0-9a-f]{40}")
_BRANCH: Final = re.compile(r"[A-Za-z0-9._/-]{1,200}")
RUN_ID: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MARKER: Final = re.compile(r"<!-- remedy:v1 (\{[^\n]{2,8192}?\}) -->")
_STATUS_MARKER: Final = re.compile(r"<!-- remedy:status (\{[^\n]{2,70000}?\}) -->")
_MARKER_KEYS: Final = frozenset({"group", "run", "fingerprints"})
_TRUNCATED: Final = "\n\n[truncated to fit the description limit]"


@dataclass(frozen=True)
class Marker:
    group: str
    run: str
    fingerprints: tuple[str, ...]


def _html_safe(payload: str) -> str:
    """JSON that cannot close an HTML comment: ``>`` and ``<`` become escapes."""
    return (
        payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    )


def render_marker(*, group: str, run: str, fingerprints: Sequence[str]) -> str:
    if not _ID.fullmatch(group) or not _ID.fullmatch(run):
        raise VcsError("marker group and run must be short identifiers")
    if len(fingerprints) > MAX_FINGERPRINTS or any(
        not _FINGERPRINT.fullmatch(f) for f in fingerprints
    ):
        raise VcsError("marker fingerprints are out of range")
    payload = json.dumps(
        {"fingerprints": list(fingerprints), "group": group, "run": run},
        sort_keys=True,
        separators=(",", ":"),
    )
    marker = f"<!-- remedy:v1 {_html_safe(payload)} -->"
    if len(marker) > MAX_MARKER_CHARS:
        raise VcsError("marker is too large")
    return marker


def parse_marker(body: str) -> Marker | None:
    """The last well-formed marker in ``body``, or None. Garbage is never an error.

    The last one, because ours is appended after text that quotes untrusted content."""
    for match in reversed(list(_MARKER.finditer(body))):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        marker = _marker_from(data)
        if marker is not None:
            return marker
    return None


def _marker_from(data: object) -> Marker | None:
    if not isinstance(data, dict) or set(data) != _MARKER_KEYS:
        return None
    group, run, fingerprints = data["group"], data["run"], data["fingerprints"]
    if not isinstance(group, str) or not _ID.fullmatch(group):
        return None
    if not isinstance(run, str) or not _ID.fullmatch(run):
        return None
    if not isinstance(fingerprints, list) or len(fingerprints) > MAX_FINGERPRINTS:
        return None
    if not all(isinstance(f, str) and _FINGERPRINT.fullmatch(f) for f in fingerprints):
        return None
    return Marker(group, run, tuple(fingerprints))


def check_branch(branch: str, prefix: str) -> None:
    if not branch.startswith(prefix) or branch == prefix:
        raise VcsError("branch must start with the configured branch prefix")
    if not _BRANCH.fullmatch(branch):
        raise VcsError("branch name contains characters that are not allowed")
    if ".." in branch or "//" in branch or branch.endswith((".", "/", ".lock")):
        raise VcsError("branch name is not a valid git ref")
    if any(part.startswith(".") or not part for part in branch.split("/")):
        raise VcsError("branch name is not a valid git ref")


def approved_plan(workspace: Workspace, approved_diff: str) -> CommitPlan:
    """What to commit. The plan holds the bytes that will be uploaded, so nothing can
    change between this comparison and the upload."""
    if not isinstance(workspace, GitWorkspace):
        raise VcsError("propose needs a workspace created by this host")
    plan = workspace.plan()
    if not plan.changes:
        raise VcsError("no changes to propose")
    if plan.diff != approved_diff:
        raise VcsError("the workspace changed after it was verified")
    for change in plan.changes:
        if change.status == "symlink":
            raise VcsError(f"refusing a link or submodule change at {change.path}")
    return plan


def status_body(attempts: Sequence[Attempt]) -> str:
    # The most failed ones stay: they are never tried again only while they are here.
    # The latest ones too, or they could never reach that count.
    kept = sorted(attempts, key=lambda a: a.last_at, reverse=True)
    old = sorted(kept[_LATEST:], key=lambda a: (a.count, a.last_at), reverse=True)
    kept = kept[:_LATEST] + old
    while True:
        body = _render_status(kept)
        if len(body) <= STATUS_BODY_LIMIT or not kept:
            if len(kept) < len(attempts):
                log.warning("the status issue is full: old failures are forgotten")
            return body
        kept = kept[:-1]


def _render_status(attempts: Sequence[Attempt]) -> str:
    rows = [
        "| Fingerprint | Reason | Count | Last attempt |",
        "|---|---|---|---|",
    ]
    records = []
    for a in attempts:
        rows.append(
            f"| {_cell(a.fingerprint)} | {_cell(a.reason.value)} | {a.count} "
            f"| {_cell(a.last_at.isoformat())} |"
        )
        records.append(
            {
                "fingerprint": a.fingerprint,
                "reason": a.reason.value,
                "count": a.count,
                "last_at": a.last_at.isoformat(),
            }
        )
    payload = _html_safe(
        json.dumps({"attempts": records}, sort_keys=True, separators=(",", ":"))
    )
    return (
        "Remedy status. This issue is managed by the agent; edits are overwritten.\n\n"
        + "\n".join(rows)
        + f"\n\n<!-- remedy:status {payload} -->\n"
    )


def _cell(text: str) -> str:
    return html.escape(text, quote=True).replace("|", "\\|").replace("@", "&#64;")


def parse_status(body: str, *, closed: bool = False) -> tuple[Attempt, ...]:
    match = _STATUS_MARKER.search(body)
    if match is None and closed:
        return ()
    if match is None:
        raise VcsError(
            f"the issue {STATUS_TITLE!r} lost its record: restore its description or "
            "close it"
        )
    try:
        data = as_dict(json.loads(match.group(1)))
        records = as_list(data["attempts"])
        return tuple(_attempt(as_dict(r)) for r in records)
    except (ValueError, KeyError, TypeError):
        raise VcsError("the status issue is malformed") from None


def _attempt(record: dict[str, Any]) -> Attempt:
    fingerprint = record["fingerprint"]
    count = record["count"]
    if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
        raise VcsError("the status issue is malformed")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise VcsError("the status issue is malformed")
    return Attempt(
        fingerprint=fingerprint,
        reason=StopReason(str(record["reason"])),
        count=count,
        last_at=datetime.fromisoformat(str(record["last_at"])),
    )


def fit_body(body: str, marker: str) -> str:
    """The text, shortened if needed so that text plus marker fits the limit.
    The marker itself is never shortened."""
    separator = "\n\n"
    allowed = PR_BODY_LIMIT - len(separator) - len(marker)
    text = body
    if len(text) > allowed:
        text = text[: allowed - len(_TRUNCATED)] + _TRUNCATED
    return f"{text}{separator}{marker}" if text else marker
