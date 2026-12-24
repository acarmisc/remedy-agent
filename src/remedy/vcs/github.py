"""GitHub as a CodeHost: branches and pull requests through the REST API only.

Commits go through the Git Data API, so an App's commits are verified by GitHub. The
branch ref is the lock between runs. Markers in pull request bodies and in the status
issue are machine blocks: they are only trusted when the author is our identity.
"""

from __future__ import annotations

import base64
import html
import json
import logging
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, urlsplit

import httpx

from remedy.config.models import DeliveryConfig, RepoConfig
from remedy.core.models import (
    Attempt,
    IssueGroup,
    PullRequest,
    PullRequestState,
    StopReason,
)
from remedy.core.ports import BranchExistsError, Workspace
from remedy.vcs.auth import TokenProvider
from remedy.vcs.errors import NotFoundError, VcsError
from remedy.vcs.git import GitWorkspace, clone
from remedy.vcs.http import API_VERSION, Api, as_dict, as_list

log = logging.getLogger("remedy.vcs")

PR_BODY_LIMIT: Final = 65_536
STATUS_TITLE: Final = "Remedy status"
STATUS_BODY_LIMIT: Final = 60_000
MAX_HISTORY: Final = 1000
MAX_READ_BYTES: Final = 1024 * 1024
MAX_FINGERPRINTS: Final = 200
MAX_MARKER_CHARS: Final = 8192
_ID: Final = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_FINGERPRINT: Final = re.compile(r"[\w.:/@+=-]{1,128}")
_SHA: Final = re.compile(r"[0-9a-f]{40}")
_BRANCH: Final = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_RUN_ID: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MARKER: Final = re.compile(r"<!-- remedy:v1 (\{[^\n]{2,8192}?\}) -->")
_STATUS_MARKER: Final = re.compile(r"<!-- remedy:status (\{[^\n]{2,70000}?\}) -->")
_JSON: Final = "application/vnd.github+json"
_RAW: Final = "application/vnd.github.raw"
_MARKER_KEYS: Final = frozenset({"group", "run", "fingerprints"})
_TRUNCATED: Final = "\n\n[truncated to fit GitHub's pull request body limit]"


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


def _check_branch(branch: str, prefix: str) -> None:
    if not branch.startswith(prefix) or branch == prefix:
        raise VcsError("branch must start with the configured branch prefix")
    if not _BRANCH.fullmatch(branch):
        raise VcsError("branch name contains characters that are not allowed")
    if ".." in branch or "//" in branch or branch.endswith((".", "/", ".lock")):
        raise VcsError("branch name is not a valid git ref")
    if any(part.startswith(".") or not part for part in branch.split("/")):
        raise VcsError("branch name is not a valid git ref")


def _state(item: dict[str, Any]) -> PullRequestState:
    if item.get("merged_at"):
        return PullRequestState.MERGED
    if item.get("state") == "open":
        return PullRequestState.OPEN
    return PullRequestState.CLOSED


def _closed_at(item: dict[str, Any]) -> datetime | None:
    raw = item.get("closed_at")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _status_body(attempts: Sequence[Attempt]) -> str:
    kept = sorted(attempts, key=lambda a: a.last_at, reverse=True)
    while True:
        body = _render_status(kept)
        if len(body) <= STATUS_BODY_LIMIT or not kept:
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


def _parse_status(body: str) -> tuple[Attempt, ...]:
    match = _STATUS_MARKER.search(body)
    if match is None:
        return ()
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


class GitHubHost:
    def __init__(
        self,
        repo: RepoConfig,
        delivery: DeliveryConfig,
        token_provider: TokenProvider,
        workdir: Path,
        run_id: str,
        transport: httpx.BaseTransport | None = None,
        *,
        shared_dir: Path | None = None,
    ) -> None:
        """`workdir` is private. `shared_dir`, when given, holds only the work tree and
        is group-writable, for a sidecar that runs builds as another user."""
        if not _RUN_ID.fullmatch(run_id):
            raise VcsError("run id must be a short identifier")
        self._repo = repo
        self._delivery = delivery
        self._tokens = token_provider
        self._workdir = workdir
        self._shared_dir = shared_dir
        self._run_id = run_id
        self._api = Api(repo.api_url, transport=transport)
        self._identity: str | None = None
        self._identity_known = False

    # Repository and identity access

    def base_sha(self) -> str:
        base = quote(self._repo.base, safe="/")
        data = as_dict(self._get(f"/repos/{self._repo.slug}/git/ref/heads/{base}"))
        sha = str(as_dict(data["object"])["sha"])
        if not _SHA.fullmatch(sha):
            raise VcsError("the base branch did not resolve to a commit")
        return sha

    @contextmanager
    def checkout(self, sha: str) -> Iterator[Workspace]:
        if not _SHA.fullmatch(sha):
            raise VcsError("expected a full 40-character commit id")
        git_url = self._repo.git_url.rstrip("/")
        url = f"{git_url}/{self._repo.slug}.git"
        token = self._tokens.token_for(
            self._repo.slug, issues=self._delivery.status_issue
        )
        with clone(
            url=url,
            allowed_host=urlsplit(git_url).netloc,
            sha=sha,
            token=token,
            parent=self._workdir,
            shared=self._shared_dir,
        ) as workspace:
            yield workspace

    def read_file(self, path: str, ref: str) -> bytes | None:
        parts = path.split("/")
        if not path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
            raise VcsError("unsafe path")
        target = f"/repos/{self._repo.slug}/contents/{quote(path, safe='/')}"
        try:
            meta = self._api.request(
                "GET", target, headers=self._auth(), params={"ref": ref}
            )
        except NotFoundError:
            return None
        data = self._api.json_of(meta)
        if not isinstance(data, dict):
            return None  # a directory listing
        kind = data.get("type")
        if kind in ("symlink", "submodule"):
            raise VcsError("refusing to read a link or submodule through the API")
        if kind != "file":
            return None
        if int(data.get("size") or 0) > MAX_READ_BYTES:
            raise VcsError("file is too large to read through the API")
        raw = self._api.request(
            "GET", target, headers={**self._auth(), "Accept": _RAW}, params={"ref": ref}
        )
        return raw.content

    # Pull requests

    def pull_requests(self) -> Sequence[PullRequest]:
        identity = self._identity_login()
        prefix = self._delivery.branch_prefix
        slug = self._repo.slug.casefold()
        found: list[PullRequest] = []
        scanned = 0
        params = {
            "state": "all",
            "sort": "created",
            "direction": "desc",
            "per_page": 100,
        }
        for raw in self._api.pages(
            f"/repos/{self._repo.slug}/pulls", headers=self._auth(), params=params
        ):
            scanned += 1
            if scanned > MAX_HISTORY:
                log.warning("pull request history cut at %d entries", MAX_HISTORY)
                break
            item = as_dict(raw)
            head = as_dict(item.get("head") or {})
            head_repo = as_dict(head.get("repo") or {}).get("full_name")
            ref = str(head.get("ref") or "")
            if not isinstance(head_repo, str) or head_repo.casefold() != slug:
                continue
            if not ref.startswith(prefix):
                continue
            author = str(as_dict(item.get("user") or {}).get("login") or "")
            marker = None
            trusted = identity is None or (
                bool(identity) and author.casefold() == identity.casefold()
            )
            if trusted:
                marker = parse_marker(str(item.get("body") or ""))
            found.append(
                PullRequest(
                    number=int(item["number"]),
                    url=str(item.get("html_url") or ""),
                    branch=ref,
                    state=_state(item),
                    fingerprints=marker.fingerprints if marker else (),
                    group_id=marker.group if marker else "",
                    run_id=marker.run if marker else "",
                    closed_at=_closed_at(item),
                )
            )
        return tuple(found)

    def propose(
        self,
        workspace: Workspace,
        *,
        group: IssueGroup,
        branch: str,
        title: str,
        body: str,
        commit_message: str,
        approved_diff: str,
    ) -> PullRequest:
        if not isinstance(workspace, GitWorkspace):
            raise VcsError("propose needs a workspace created by this host")
        _check_branch(branch, self._delivery.branch_prefix)
        marker = render_marker(
            group=group.id, run=self._run_id, fingerprints=group.fingerprints
        )
        full_body = _fit_body(body, marker)
        plan = workspace.plan()
        if not plan.changes:
            raise VcsError("no changes to propose")
        # The plan holds the bytes that will be committed, so nothing can change
        # between this comparison and the upload.
        if plan.diff != approved_diff:
            raise VcsError("the workspace changed after it was verified")
        for change in plan.changes:
            if change.status == "symlink":
                raise VcsError(f"refusing a link or submodule change at {change.path}")
        slug = self._repo.slug
        base_sha = workspace.base_sha
        base_tree = str(
            as_dict(
                as_dict(self._get(f"/repos/{slug}/git/commits/{base_sha}"))["tree"]
            )["sha"]
        )
        entries: list[dict[str, Any]] = []
        for file in plan.files:
            if file.data is None:
                entries.append(
                    {"path": file.path, "mode": file.mode, "type": "blob", "sha": None}
                )
            else:
                entries.append(
                    {
                        "path": file.path,
                        "mode": file.mode,
                        "type": "blob",
                        "sha": self._create_blob(file.data),
                    }
                )
        tree = str(
            as_dict(
                self._post(
                    f"/repos/{slug}/git/trees",
                    {"base_tree": base_tree, "tree": entries},
                )
            )["sha"]
        )
        commit = str(
            as_dict(
                self._post(
                    f"/repos/{slug}/git/commits",
                    {"message": commit_message, "tree": tree, "parents": [base_sha]},
                )
            )["sha"]
        )
        try:
            self._post(
                f"/repos/{slug}/git/refs",
                {"ref": f"refs/heads/{branch}", "sha": commit},
            )
        except VcsError as exc:
            if "already exists" in str(exc).lower():
                raise BranchExistsError(f"branch {branch} already exists") from None
            raise
        try:
            pull = self._open_pull_request(branch, title, full_body)
        except VcsError:
            self._delete_ref(branch)
            raise
        number = int(pull["number"])
        self._label(number)
        return PullRequest(
            number=number,
            url=str(pull.get("html_url") or ""),
            branch=branch,
            state=PullRequestState.OPEN,
            fingerprints=tuple(group.fingerprints),
            group_id=group.id,
            run_id=self._run_id,
            closed_at=None,
        )

    def _open_pull_request(self, branch: str, title: str, body: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "title": title,
            "head": branch,
            "base": self._repo.base,
            "body": body,
            "draft": self._delivery.draft,
        }
        try:
            return as_dict(self._post(f"/repos/{self._repo.slug}/pulls", payload))
        except VcsError as exc:
            if self._delivery.draft and _drafts_unsupported(exc):
                raise VcsError(
                    "this repository does not support draft pull requests: "
                    "set delivery.draft to false to open them ready for review"
                ) from exc
            raise

    def _label(self, number: int) -> None:
        if not self._delivery.labels:
            return
        try:
            self._post(
                f"/repos/{self._repo.slug}/issues/{number}/labels",
                {"labels": list(self._delivery.labels)},
            )
        except VcsError as exc:
            log.warning("could not add labels to pull request %d: %s", number, exc)

    def _delete_ref(self, branch: str) -> None:
        try:
            self._api.request(
                "DELETE",
                f"/repos/{self._repo.slug}/git/refs/heads/{quote(branch, safe='/')}",
                headers=self._auth(),
            )
        except VcsError as exc:
            log.error(
                "could not delete branch %s after a failed pull request: %s",
                branch,
                exc,
            )

    def _create_blob(self, data: bytes) -> str:
        payload = {
            "content": base64.b64encode(data).decode("ascii"),
            "encoding": "base64",
        }
        return str(
            as_dict(self._post(f"/repos/{self._repo.slug}/git/blobs", payload))["sha"]
        )

    # Attempts in the status issue

    def load_attempts(self) -> Sequence[Attempt]:
        if not self._delivery.status_issue:
            return ()
        issue = self._status_issue()
        if issue is None:
            return ()
        return _parse_status(str(issue.get("body") or ""))

    def save_attempts(self, attempts: Sequence[Attempt]) -> None:
        if not self._delivery.status_issue:
            return
        body = _status_body(attempts)
        issue = self._status_issue()
        if issue is None:
            self._post(
                f"/repos/{self._repo.slug}/issues",
                {"title": STATUS_TITLE, "body": body},
            )
            return
        self._api.request(
            "PATCH",
            f"/repos/{self._repo.slug}/issues/{int(issue['number'])}",
            headers=self._auth(),
            body={"body": body},
        )

    def _status_issue(self) -> dict[str, Any] | None:
        identity = self._identity_login()
        if not identity:
            raise VcsError(
                "delivery.status_issue needs a token whose login can be read"
            )
        params = {"state": "all", "creator": identity, "per_page": 100}
        matches: list[dict[str, Any]] = []
        for raw in self._api.pages(
            f"/repos/{self._repo.slug}/issues", headers=self._auth(), params=params
        ):
            item = as_dict(raw)
            author = str(as_dict(item.get("user") or {}).get("login") or "")
            if (
                item.get("title") == STATUS_TITLE
                and "pull_request" not in item
                and author.casefold() == identity.casefold()
            ):
                matches.append(item)
        if not matches:
            return None
        if len(matches) > 1:
            log.warning("more than one status issue; using the oldest")
        return min(matches, key=lambda i: int(i["number"]))

    # Identity and HTTP

    def _identity_login(self) -> str | None:
        """App: the bot's login, always. Static token: the user's login, or None when
        GitHub will not say (installation tokens), which falls back to branch rules."""
        if self._identity_known:
            return self._identity
        if self._tokens.kind == "app":
            data = as_dict(
                self._api.json_of(
                    self._api.request(
                        "GET", "/app", headers=self._tokens.identity_headers()
                    )
                )
            )
            name: str | None = f"{data['slug']}[bot]"
        else:
            try:
                data = as_dict(
                    self._api.json_of(
                        self._api.request(
                            "GET", "/user", headers=self._tokens.identity_headers()
                        )
                    )
                )
                name = str(data["login"])
            except VcsError:
                name = None
        self._identity = name
        self._identity_known = True
        return name

    def _auth(self) -> dict[str, str]:
        token = self._tokens.token_for(
            self._repo.slug, issues=self._delivery.status_issue
        )
        return {
            "Authorization": f"Bearer {token}",
            "Accept": _JSON,
            "X-GitHub-Api-Version": API_VERSION,
        }

    def _get(self, target: str) -> Any:
        return self._api.json_of(self._api.request("GET", target, headers=self._auth()))

    def _post(self, target: str, body: dict[str, Any]) -> Any:
        return self._api.json_of(
            self._api.request("POST", target, headers=self._auth(), body=body)
        )


def _fit_body(body: str, marker: str) -> str:
    """The text, shortened if needed so that text plus marker fits the PR limit.
    The marker itself is never shortened."""
    separator = "\n\n"
    allowed = PR_BODY_LIMIT - len(separator) - len(marker)
    text = body
    if len(text) > allowed:
        text = text[: allowed - len(_TRUNCATED)] + _TRUNCATED
    return f"{text}{separator}{marker}" if text else marker


def _drafts_unsupported(exc: VcsError) -> bool:
    message = str(exc).lower()
    return (
        exc.status_code == 422
        and "draft" in message
        and (
            "not available" in message
            or "not supported" in message
            or "upgrade" in message
        )
    )
