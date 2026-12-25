"""GitHub as a CodeHost: branches and pull requests through the REST API only.

Commits go through the Git Data API, so an App's commits are verified by GitHub. The
branch ref is the lock between runs.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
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
)
from remedy.core.ports import BranchExistsError, RemedyError, Workspace
from remedy.vcs.auth import TokenProvider
from remedy.vcs.errors import NotFoundError, VcsError
from remedy.vcs.git import clone
from remedy.vcs.http import API_VERSION, Api, as_dict
from remedy.vcs.records import (
    MAX_HISTORY,
    MAX_READ_BYTES,
    RUN_ID,
    SHA,
    STATUS_TITLE,
    approved_plan,
    check_branch,
    fit_body,
    parse_marker,
    parse_status,
    render_marker,
    status_body,
)

log = logging.getLogger("remedy.vcs")

_JSON: Final = "application/vnd.github+json"
_RAW: Final = "application/vnd.github.raw"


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
        if not RUN_ID.fullmatch(run_id):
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
        if not SHA.fullmatch(sha):
            raise VcsError("the base branch did not resolve to a commit")
        return sha

    @contextmanager
    def checkout(self, sha: str) -> Iterator[Workspace]:
        if not SHA.fullmatch(sha):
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

    def branch_exists(self, branch: str) -> bool:
        ref = f"/repos/{self._repo.slug}/git/ref/heads/{quote(branch, safe='/')}"
        try:
            self._get(ref)
        except NotFoundError:
            return False
        return True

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
        check_branch(branch, self._delivery.branch_prefix)
        marker = render_marker(
            group=group.id, run=self._run_id, fingerprints=group.fingerprints
        )
        full_body = fit_body(body, marker)
        plan = approved_plan(workspace, approved_diff)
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
            if not exc.outcome_unknown or not self._ref_is(branch, commit):
                raise
        try:
            pull = self._open_pull_request(branch, title, full_body)
        except RemedyError:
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
            # Deleting the branch would close a pull request that does exist, and
            # closed means "a person refused this fix".
            own = self._own_pull_request(branch) if exc.outcome_unknown else None
            if own is None:
                raise
            return own

    def _own_pull_request(self, branch: str) -> dict[str, Any] | None:
        slug = self._repo.slug
        head = quote(f"{slug.partition('/')[0]}:{branch}", safe="")
        for raw in self._get(f"/repos/{slug}/pulls?state=open&head={head}"):
            item = as_dict(raw)
            marker = parse_marker(str(item.get("body") or ""))
            if marker is not None and marker.run == self._run_id:
                return item
        return None

    def _ref_is(self, branch: str, commit: str) -> bool:
        """Whether a request whose answer was lost made our branch. An orphan branch
        would block these issues in every later run."""
        try:
            ref = f"/repos/{self._repo.slug}/git/ref/heads/{quote(branch, safe='/')}"
            found = as_dict(as_dict(self._get(ref)).get("object")).get("sha")
        except NotFoundError:
            return False
        except VcsError as exc:
            log.error("branch %s may be left behind: %s", branch, exc)
            return False
        return found == commit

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
        except NotFoundError:
            return
        except RemedyError as exc:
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
        closed = issue.get("state") == "closed"
        return parse_status(str(issue.get("body") or ""), closed=closed)

    def save_attempts(self, attempts: Sequence[Attempt]) -> None:
        if not self._delivery.status_issue:
            return
        body = status_body(attempts)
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
