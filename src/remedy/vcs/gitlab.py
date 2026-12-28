"""GitLab as a CodeHost: branches and merge requests through the REST API only.

One call creates the branch and its commit, so the branch is the lock between runs.
GitLab does not say what it stored, so every file is compared with the approved bytes
before the merge request is opened.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, urlsplit

import httpx

from remedy.config.models import DeliveryConfig, RepoConfig
from remedy.core.models import Attempt, IssueGroup, PullRequest, PullRequestState
from remedy.core.ports import BranchExistsError, RemedyError, Workspace
from remedy.vcs.errors import NotFoundError, StoredDifferentlyError, VcsError
from remedy.vcs.git import CommitPlan, blob_sha, clone
from remedy.vcs.http import Api, as_dict, as_list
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

TITLE_LIMIT: Final = 255
_EXECUTABLE: Final = "100755"
_QUICK_ACTION: Final = re.compile(r"(?m)^([ \t]*)/")
# "locked" lasts while GitLab merges.
_STATES: Final = {
    "opened": PullRequestState.OPEN,
    "locked": PullRequestState.OPEN,
    "merged": PullRequestState.MERGED,
    "closed": PullRequestState.CLOSED,
}


class GitLabHost:
    def __init__(
        self,
        repo: RepoConfig,
        delivery: DeliveryConfig,
        token: Callable[[], str],
        workdir: Path,
        run_id: str,
        transport: httpx.BaseTransport | None = None,
        *,
        shared_dir: Path | None = None,
    ) -> None:
        """`workdir` and `shared_dir` as in GitHubHost."""
        if not RUN_ID.fullmatch(run_id):
            raise VcsError("run id must be a short identifier")
        self._repo = repo
        self._delivery = delivery
        self._token = token
        self._workdir = workdir
        self._shared_dir = shared_dir
        self._run_id = run_id
        self._api = Api(repo.api_url, transport=transport)
        self._project = f"/projects/{quote(repo.slug, safe='')}"
        self._login: str | None = None

    # Repository

    def base_sha(self) -> str:
        data = self._call("GET", f"/repository/branches/{_part(self._repo.base)}")
        sha = str(as_dict(as_dict(data)["commit"])["id"])
        if not SHA.fullmatch(sha):
            raise VcsError("the base branch did not resolve to a commit")
        return sha

    @contextmanager
    def checkout(self, sha: str) -> Iterator[Workspace]:
        git_url = self._repo.git_url.rstrip("/")
        with clone(
            url=f"{git_url}/{self._repo.slug}.git",
            allowed_host=urlsplit(git_url).netloc,
            sha=sha,
            token=self._token(),
            parent=self._workdir,
            shared=self._shared_dir,
        ) as workspace:
            yield workspace

    def read_file(self, path: str, ref: str) -> bytes | None:
        target = f"{self._project}/repository/files/{_part(path)}"
        found = self._head(path, ref)
        if found is None:
            return None
        if int(found.get("x-gitlab-size", MAX_READ_BYTES + 1)) > MAX_READ_BYTES:
            raise VcsError("file is too large to read through the API")
        raw = self._api.request(
            "GET", f"{target}/raw", headers=self._auth(), params={"ref": ref}
        )
        return raw.content

    # Merge requests

    def pull_requests(self) -> Sequence[PullRequest]:
        login = self._identity()
        params = {
            "state": "all",
            "scope": "all",
            "author_username": login,
            "order_by": "created_at",
            "sort": "desc",
            "per_page": 100,
        }
        found: list[PullRequest] = []
        pages = self._pages("/merge_requests", params)
        for scanned, item in enumerate(pages):
            if scanned >= MAX_HISTORY:
                log.warning("merge request history cut at %d entries", MAX_HISTORY)
                break
            branch = str(item.get("source_branch") or "")
            if (
                item.get("source_project_id") != item.get("target_project_id")
                or not branch.startswith(self._delivery.branch_prefix)
                or _author(item) != login
            ):
                continue
            state = _STATES.get(str(item.get("state")))
            if state is None:
                raise VcsError("a merge request has an unknown state")
            marker = parse_marker(str(item.get("description") or ""))
            found.append(
                PullRequest(
                    number=int(item["iid"]),
                    url=str(item.get("web_url") or ""),
                    branch=branch,
                    state=state,
                    fingerprints=marker.fingerprints if marker else (),
                    group_id=marker.group if marker else "",
                    run_id=marker.run if marker else "",
                    closed_at=_when(item.get("merged_at") or item.get("closed_at")),
                )
            )
        return tuple(found)

    def branch_exists(self, branch: str) -> bool:
        try:
            self._call("GET", f"/repository/branches/{_part(branch)}")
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
        plan = approved_plan(workspace, approved_diff)
        # Before the commit: an unknown reviewer must not leave a branch behind.
        reviewers = self._reviewer_ids()
        commit = self._commit(plan, workspace.base_sha, branch, commit_message)
        try:
            self._check_commit(commit, plan, workspace.base_sha)
            draft = "Draft: " if self._delivery.draft else ""
            request: dict[str, Any] = {
                "source_branch": branch,
                "target_branch": self._repo.base,
                "title": f"{draft}{title}"[:TITLE_LIMIT],
                "description": fit_body(_no_quick_actions(body), marker),
                "labels": ",".join(self._delivery.labels),
                "remove_source_branch": True,
            }
            # Reviewers must be in the POST that opens the merge request: the review
            # bot starts only on the open event of a non-draft merge request.
            if reviewers:
                request["reviewer_ids"] = reviewers
            merge_request = self._open_merge_request(request)
        except RemedyError:
            self._delete_branch(branch)
            raise
        return PullRequest(
            number=int(merge_request["iid"]),
            url=str(merge_request.get("web_url") or ""),
            branch=branch,
            state=PullRequestState.OPEN,
            fingerprints=tuple(group.fingerprints),
            group_id=group.id,
            run_id=self._run_id,
            closed_at=None,
        )

    def _open_merge_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return as_dict(self._call("POST", "/merge_requests", payload))
        except VcsError as exc:
            if not exc.outcome_unknown:
                raise
            # Deleting the branch would make GitLab close a merge request that does
            # exist, and closed means "a person refused this fix".
            params = {"source_branch": payload["source_branch"], "state": "opened"}
            for item in self._pages("/merge_requests", params):
                marker = parse_marker(str(item.get("description") or ""))
                if marker is not None and marker.run == self._run_id:
                    return item
            raise

    def _reviewer_ids(self) -> list[int]:
        """Ids of `delivery.reviewers`. `/users` is an instance path, so it is called
        on the API base, not on the project."""
        ids: list[int] = []
        for name in dict.fromkeys(self._delivery.reviewers):
            response = self._api.request(
                "GET", "/users", headers=self._auth(), params={"username": name}
            )
            found = [
                as_dict(user)
                for user in as_list(self._api.json_of(response))
                if as_dict(user).get("username") == name
            ]
            if len(found) != 1:
                raise VcsError(f"delivery.reviewers: {name!r} is not one GitLab user")
            ids.append(int(found[0]["id"]))
        return ids

    def _commit(
        self, plan: CommitPlan, base_sha: str, branch: str, message: str
    ) -> dict[str, Any]:
        new = {change.path for change in plan.changes if change.status == "added"}
        actions: list[dict[str, Any]] = []
        for file in plan.files:
            if file.data is None:
                actions.append({"action": "delete", "file_path": file.path})
                continue
            action: dict[str, Any] = {
                "action": "create" if file.path in new else "update",
                "file_path": file.path,
                "content": base64.b64encode(file.data).decode("ascii"),
                "encoding": "base64",
            }
            if file.path in new and file.mode == _EXECUTABLE:
                action["execute_filemode"] = True
            actions.append(action)
        payload = {
            "branch": branch,
            "start_sha": base_sha,
            "commit_message": message,
            "actions": actions,
            "stats": False,
        }
        try:
            return as_dict(self._call("POST", "/repository/commits", payload))
        except VcsError as exc:
            text = str(exc).lower()
            if "branch" in text and "already exists" in text:
                raise BranchExistsError(f"branch {branch} already exists") from None
            own = self._own_commit(branch) if exc.outcome_unknown else None
            if own is None:
                raise
            return own

    def _own_commit(self, branch: str) -> dict[str, Any] | None:
        """The commit of a request whose answer was lost, if GitLab did make it. An
        orphan branch would block these issues in every later run."""
        try:
            data = self._call("GET", f"/repository/branches/{_part(branch)}")
            commit = as_dict(as_dict(data).get("commit"))
        except NotFoundError:
            return None
        except VcsError as exc:
            log.error("branch %s may be left behind: %s", branch, exc)
            return None
        # The message names the run, so the branch of another run never matches.
        return commit if self._run_id in str(commit.get("message")) else None

    def _check_commit(
        self, commit: dict[str, Any], plan: CommitPlan, base_sha: str
    ) -> None:
        sha = str(commit.get("id"))
        if not SHA.fullmatch(sha) or commit.get("parent_ids") != [base_sha]:
            raise VcsError("GitLab did not commit on top of the verified base")
        for file in plan.files:
            stored = self._head(file.path, sha)
            if file.data is None:
                same = stored is None
            else:
                executable = "true" if file.mode == _EXECUTABLE else "false"
                same = (
                    stored is not None
                    and stored.get("x-gitlab-blob-id") == blob_sha(file.data)
                    and stored.get("x-gitlab-execute-filemode") == executable
                )
            if not same:
                raise StoredDifferentlyError(
                    f"GitLab stored something else than what was verified: {file.path}"
                )

    def _delete_branch(self, branch: str) -> None:
        try:
            self._api.request(
                "DELETE",
                f"{self._project}/repository/branches/{_part(branch)}",
                headers=self._auth(),
            )
        except NotFoundError:
            return
        except RemedyError as exc:
            log.error("could not delete branch %s after a failure: %s", branch, exc)

    # Attempts in the status issue

    def load_attempts(self) -> Sequence[Attempt]:
        issue = self._status_issue() if self._delivery.status_issue else None
        if issue is None:
            return ()
        closed = issue.get("state") == "closed"
        return parse_status(str(issue.get("description") or ""), closed=closed)

    def save_attempts(self, attempts: Sequence[Attempt]) -> None:
        if not self._delivery.status_issue:
            return
        text = status_body(attempts)
        issue = self._status_issue()
        if issue is None:
            self._call("POST", "/issues", {"title": STATUS_TITLE, "description": text})
        else:
            self._call("PUT", f"/issues/{int(issue['iid'])}", {"description": text})

    def _status_issue(self) -> dict[str, Any] | None:
        login = self._identity()
        params = {
            "state": "all",
            "scope": "all",
            "author_username": login,
            "search": STATUS_TITLE,
            "in": "title",
            "per_page": 100,
        }
        matches = [
            item
            for item in self._pages("/issues", params)
            if item.get("title") == STATUS_TITLE and _author(item) == login
        ]
        if len(matches) > 1:
            log.warning("more than one status issue; using the oldest")
        return min(matches, key=lambda i: int(i["iid"]), default=None)

    # Identity and HTTP

    def _identity(self) -> str:
        if self._login is None:
            response = self._api.request("GET", "/user", headers=self._auth())
            user = as_dict(self._api.json_of(response))
            self._login = str(user["username"])
            # GitLab sends this field to administrators only.
            if user.get("is_admin"):
                log.warning(
                    "GITLAB_TOKEN belongs to a GitLab administrator: use a project "
                    "access token with role Developer"
                )
        return self._login

    def _auth(self) -> dict[str, str]:
        return {"PRIVATE-TOKEN": self._token()}

    def _head(self, path: str, ref: str) -> httpx.Headers | None:
        target = f"{self._project}/repository/files/{_part(path)}"
        try:
            return self._api.request(
                "HEAD", target, headers=self._auth(), params={"ref": ref}
            ).headers
        except NotFoundError:
            return None

    def _pages(self, target: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        pages = self._api.pages(
            f"{self._project}{target}", headers=self._auth(), params=params
        )
        return (as_dict(item) for item in pages)

    def _call(self, method: str, target: str, body: Any = None) -> Any:
        response = self._api.request(
            method, f"{self._project}{target}", headers=self._auth(), body=body
        )
        return self._api.json_of(response)


def _part(text: str) -> str:
    """One URL segment: GitLab wants the slashes of paths and branches encoded."""
    return quote(text, safe="")


def _author(item: dict[str, Any]) -> str:
    return str(as_dict(item.get("author") or {}).get("username") or "")


def _when(raw: object) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _no_quick_actions(text: str) -> str:
    """GitLab executes description lines such as `/merge`. The body quotes the model
    and Sonar, so no line may start with a slash. GitLab drops carriage returns before
    it looks for them."""
    return _QUICK_ACTION.sub(r"\1\\/", text.replace("\r", ""))
