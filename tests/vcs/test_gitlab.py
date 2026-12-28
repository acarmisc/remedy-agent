"""What the simulated GitLab of tests/e2e cannot show: hostile and unusual answers."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from remedy.config.models import DeliveryConfig, RepoConfig
from remedy.core.models import (
    Issue,
    IssueGroup,
    PullRequest,
    PullRequestState,
    Severity,
)
from remedy.core.ports import BranchExistsError, RemedyError
from remedy.vcs.errors import VcsError
from remedy.vcs.git import blob_sha
from remedy.vcs.gitlab import GitLabHost
from remedy.vcs.records import parse_marker, render_marker
from tests.vcs.helpers import make_remote, open_clone

TOKEN = "glpat-TEST_SECRET_1234567890"
BRANCH = "remedy/fix-rule-x"
SHA = "a" * 40
Handler = Callable[[httpx.Request], httpx.Response]


def _host(
    handler: Handler, tmp_path: Path, reviewers: tuple[str, ...] = ()
) -> GitLabHost:
    return GitLabHost(
        RepoConfig(
            host="gitlab", slug="group/sub/app", git_url="https://git.example.com"
        ),
        DeliveryConfig(reviewers=reviewers),
        lambda: TOKEN,
        tmp_path / "work",
        "run42",
        transport=httpx.MockTransport(handler),
    )


class Fake:
    """Accepts one commit and one merge request. `stored` is what HEAD then reports."""

    def __init__(self, base: str, stored: dict[str, tuple[bytes, str]]) -> None:
        self.base, self.stored = base, stored
        self.calls: list[tuple[str, str, Any]] = []
        self.commit_error: httpx.Response | None = None
        # Exact username matches, as GET /users?username= answers them.
        self.users: dict[str, list[dict[str, Any]]] = {
            "review-bot": [{"id": 7, "username": "review-bot"}]
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().partition("?")[0]
        assert request.headers["private-token"] == TOKEN
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if path == "/api/v4/users":
            return httpx.Response(
                200, json=self.users.get(request.url.params["username"], [])
            )
        assert path.startswith("/api/v4/projects/group%2Fsub%2Fapp/"), path
        if request.method == "HEAD":
            name = path.rpartition("/")[2].replace("%2F", "/")
            if name not in self.stored:
                return httpx.Response(404)
            data, executable = self.stored[name]
            headers = {
                "X-Gitlab-Blob-Id": blob_sha(data),
                "X-Gitlab-Execute-Filemode": executable,
            }
            return httpx.Response(200, headers=headers)
        if path.endswith("/repository/commits"):
            reply = {"id": SHA, "parent_ids": [self.base]}
            return self.commit_error or httpx.Response(201, json=reply)
        if path.endswith("/merge_requests"):
            return httpx.Response(201, json={"iid": 3, "web_url": "u"})
        return httpx.Response(204)

    def body(self, end: str) -> dict[str, Any]:
        (found,) = [b for _, path, b in self.calls if path.endswith(end) and b]
        assert isinstance(found, dict)
        return found

    def did(self, method: str) -> list[str]:
        return [path for verb, path, _ in self.calls if verb == method]


class LostAnswers(Fake):
    """Does what a POST to one of `lost` asks, or not, but always answers 502."""

    def __init__(
        self, base: str, *lost: str, run: str = "run42", done: bool = True
    ) -> None:
        super().__init__(base, GOOD)
        self.lost, self.run, self.done = lost, run, done

    def __call__(self, request: httpx.Request) -> httpx.Response:
        reply = super().__call__(request)
        path = request.url.raw_path.decode().partition("?")[0]
        if request.method == "POST" and path.endswith(self.lost):
            return httpx.Response(502)
        if request.method != "GET":
            return reply
        if path.endswith("/merge_requests"):
            text = render_marker(group="g1", run=self.run, fingerprints=["fp"])
            found = [{"iid": 9, "web_url": "u9", "description": text}]
            return httpx.Response(200, json=found if self.done else [])
        assert path.endswith("/repository/branches/remedy%2Ffix-rule-x")
        if not self.done:
            return httpx.Response(404)
        message = f"fix\n\nRemedy-Run: {self.run}"
        commit = {"id": SHA, "parent_ids": [self.base], "message": message}
        return httpx.Response(200, json={"commit": commit})


def _send(
    tmp_path: Path,
    make: Callable[[str], Fake],
    token: Callable[[], str] | None = None,
    reviewers: tuple[str, ...] = (),
) -> tuple[Fake, PullRequest | Exception]:
    url, base = make_remote(tmp_path, {"d/a.txt": b"one\n", "b.txt": b"two\n"})
    fake = make(base)
    host = _host(fake, tmp_path, reviewers)
    host._api._sleep = lambda _seconds: None
    if token is not None:
        host._token = token
    with open_clone(tmp_path, url, base) as ws:
        (ws.root / "d/a.txt").write_bytes(b"fixed\r\n")
        try:
            return fake, host.propose(
                ws,
                group=IssueGroup(id="g1", issues=(ISSUE,), fingerprints=("fp",)),
                branch=BRANCH,
                title="T",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
        except RemedyError as exc:
            return fake, exc


ISSUE = Issue(
    key="AX1",
    rule="python:S100",
    severity=Severity.HIGH,
    message="m",
    path="d/a.txt",
    line=1,
)


def _propose(
    tmp_path: Path, stored: dict[str, tuple[bytes, str]], error: httpx.Response | None
) -> Fake:
    url, base = make_remote(tmp_path, {"d/a.txt": b"one\n", "b.txt": b"two\n"})
    fake = Fake(base, stored)
    fake.commit_error = error
    with open_clone(tmp_path, url, base) as ws:
        (ws.root / "d/a.txt").write_bytes(b"fixed\r\n")
        (ws.root / "b.txt").unlink()
        (ws.root / "run.sh").write_bytes(b"#!/bin/sh\n")
        (ws.root / "run.sh").chmod(0o755)
        try:
            _host(fake, tmp_path).propose(
                ws,
                group=IssueGroup(id="g1", issues=(ISSUE,), fingerprints=("fp",)),
                branch=BRANCH,
                title="T" * 300,
                body="Text\n/merge\n  /approve\n\r/close\na/b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
        finally:
            FAKES.append(fake)
    return fake


FAKES: list[Fake] = []
GOOD = {"d/a.txt": (b"fixed\r\n", "false"), "run.sh": (b"#!/bin/sh\n", "true")}


def test_the_commit_and_the_merge_request(tmp_path: Path) -> None:
    fake = _propose(tmp_path, GOOD, None)
    commit = fake.body("/repository/commits")
    assert commit["start_sha"] == fake.base and "force" not in commit
    actions = {a["file_path"]: a for a in commit["actions"]}
    assert {p: a["action"] for p, a in actions.items()} == {
        "d/a.txt": "update",
        "b.txt": "delete",
        "run.sh": "create",
    }
    assert actions["run.sh"]["execute_filemode"] is True
    request = fake.body("/merge_requests")
    assert request["title"].startswith("Draft: T") and len(request["title"]) == 255
    assert request["labels"] == "remedy"
    assert parse_marker(request["description"]) is not None
    assert fake.did("DELETE") == []


def test_text_can_not_run_quick_actions(tmp_path: Path) -> None:
    text = _propose(tmp_path, GOOD, None).body("/merge_requests")["description"]
    # GitLab deletes carriage returns before it looks for commands.
    lines = text.replace("\r", "").split("\n")
    assert not [line for line in lines if line.strip().startswith("/")]
    assert "\\/merge" in text and "a/b" in text


@pytest.mark.parametrize(
    "stored",
    [
        {**GOOD, "d/a.txt": (b"fixed\n", "false")},
        {**GOOD, "run.sh": (b"#!/bin/sh\n", "false")},
        {**GOOD, "b.txt": (b"two\n", "false")},
        {"run.sh": GOOD["run.sh"]},
    ],
    ids=["other bytes", "other mode", "not deleted", "missing"],
)
def test_a_commit_that_differs_is_removed(
    tmp_path: Path, stored: dict[str, tuple[bytes, str]]
) -> None:
    with pytest.raises(VcsError, match="something else") as info:
        _propose(tmp_path, stored, None)
    assert info.value.refused, "it would be paid for again every night"
    fake = FAKES[-1]
    assert not [p for p in fake.did("POST") if p.endswith("/merge_requests")]
    assert [p.rpartition("/")[2] for p in fake.did("DELETE")] == ["remedy%2Ffix-rule-x"]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (f"A branch called '{BRANCH}' already exists.", BranchExistsError),
        ("A file with this name already exists", VcsError),
        ({"base": ["refused by a push rule"]}, VcsError),
    ],
)
def test_a_refused_commit_deletes_nothing(
    tmp_path: Path, message: object, expected: type[Exception]
) -> None:
    error = httpx.Response(400, json={"message": message})
    with pytest.raises(expected) as info:
        _propose(tmp_path, GOOD, error)
    assert type(info.value) is expected
    assert getattr(info.value, "refused", False) == (expected is VcsError)
    assert FAKES[-1].did("DELETE") == [], "the branch may belong to another run"
    assert TOKEN not in str(info.value)


COMMITS, REQUESTS = "/repository/commits", "/merge_requests"


def test_a_commit_whose_answer_was_lost_is_used(tmp_path: Path) -> None:
    fake, result = _send(tmp_path, lambda base: LostAnswers(base, COMMITS))
    assert isinstance(result, PullRequest) and result.number == 3
    assert len([p for p in fake.did("POST") if p.endswith(COMMITS)]) == 1
    assert fake.did("DELETE") == []


@pytest.mark.parametrize(("run", "done"), [("other", True), ("run42", False)])
def test_a_lost_answer_never_touches_the_branch_of_another_run(
    tmp_path: Path, run: str, done: bool
) -> None:
    fake, result = _send(
        tmp_path, lambda base: LostAnswers(base, COMMITS, run=run, done=done)
    )
    assert isinstance(result, VcsError) and result.status_code == 502
    assert fake.did("DELETE") == []
    assert not [p for p in fake.did("POST") if p.endswith(REQUESTS)]


def test_a_merge_request_whose_answer_was_lost_keeps_its_branch(
    tmp_path: Path,
) -> None:
    fake, result = _send(tmp_path, lambda base: LostAnswers(base, REQUESTS))
    assert isinstance(result, PullRequest) and result.number == 9
    assert fake.did("DELETE") == [], "GitLab closes requests that lose their branch"


@pytest.mark.parametrize(("run", "done"), [("other", True), ("run42", False)])
def test_without_a_merge_request_of_this_run_the_branch_goes(
    tmp_path: Path, run: str, done: bool
) -> None:
    fake, result = _send(
        tmp_path, lambda base: LostAnswers(base, REQUESTS, run=run, done=done)
    )
    assert isinstance(result, VcsError)
    assert len(fake.did("DELETE")) == 1


def test_the_branch_goes_when_the_token_can_not_be_read(tmp_path: Path) -> None:
    fakes: list[Fake] = []

    def make(base: str) -> Fake:
        fakes.append(Fake(base, GOOD))
        return fakes[0]

    failed: list[bool] = []

    def token() -> str:
        if fakes[0].did("HEAD") and not failed:
            failed.append(True)
            raise RemedyError("secret file is empty")
        return TOKEN

    fake, result = _send(tmp_path, make, token)
    assert isinstance(result, RemedyError) and len(fake.did("DELETE")) == 1


class Flaky(Fake):
    """Answers the first request of one method and path end with `status`."""

    def __init__(self, base: str, method: str, end: str, status: int) -> None:
        super().__init__(base, {**GOOD, "d/a.txt": (b"other", "false")})
        self.method, self.end, self.status = method, end, status
        self.failed = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        reply = super().__call__(request)
        path = request.url.path
        if not self.failed and request.method == self.method and self.end in path:
            self.failed = True
            return httpx.Response(self.status, headers={"Retry-After": "1"})
        return reply


def test_the_clean_up_of_a_branch_is_retried(tmp_path: Path) -> None:
    fake, result = _send(tmp_path, lambda b: Flaky(b, "DELETE", "/branches/", 503))
    assert isinstance(result, VcsError) and len(fake.did("DELETE")) == 2


@pytest.mark.parametrize(("status", "sent"), [(429, 2), (503, 1)])
def test_only_a_rate_limited_post_is_sent_again(
    tmp_path: Path, status: int, sent: int
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status if len(calls) == 1 else 201, json={"iid": 1})

    host = _host(handler, tmp_path)
    host._api._sleep = lambda _seconds: None
    try:
        host._call("POST", "/issues", {})
    except VcsError as exc:
        assert exc.status_code == status
    assert len(calls) == sent


@pytest.mark.parametrize("admin", [True, False])
def test_an_administrator_token_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, admin: bool
) -> None:
    user = {"username": "bot", **({"is_admin": True} if admin else {})}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=user if request.url.path[-5:] == "/user" else []
        )

    with caplog.at_level(logging.WARNING, logger="remedy.vcs"):
        assert _host(handler, tmp_path).pull_requests() == ()
    assert ("administrator" in caplog.text) is admin
    assert TOKEN not in caplog.text


def test_only_own_merge_requests_of_this_project_count(tmp_path: Path) -> None:
    good = {
        "iid": 1,
        "state": "merged",
        "merged_at": "2026-01-01T00:00:00.000Z",
        "source_branch": BRANCH,
        "source_project_id": 7,
        "target_project_id": 7,
        "author": {"username": "bot"},
        "description": render_marker(group="g", run="r", fingerprints=["f"]),
    }
    items = [
        good,
        {**good, "iid": 2, "author": {"username": "mallory"}},
        {**good, "iid": 3, "source_project_id": 8},
        {**good, "iid": 4, "source_branch": "feature/x"},
        {**good, "iid": 5, "state": "locked", "merged_at": None},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        user = request.url.path == "/api/v4/user"
        return httpx.Response(200, json={"username": "bot"} if user else items)

    found = {p.number: p for p in _host(handler, tmp_path).pull_requests()}
    assert set(found) == {1, 5}
    assert found[1].state is PullRequestState.MERGED and found[1].closed_at
    assert found[1].fingerprints == ("f",)
    assert found[5].state is PullRequestState.OPEN


def test_branch_exists(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        known = b"/repository/branches/remedy%2Fx" in request.url.raw_path
        return httpx.Response(200 if known else 404, json={})

    host = _host(handler, tmp_path)
    assert host.branch_exists("remedy/x")
    assert not host.branch_exists("remedy/y")


def test_a_moved_project_is_an_error(tmp_path: Path) -> None:
    host = _host(lambda _: httpx.Response(301, headers={"location": "/x"}), tmp_path)
    with pytest.raises(VcsError, match="301"):
        host.branch_exists("remedy/x")


def test_read_file(tmp_path: Path) -> None:
    sizes = {".remedy.yaml": 3, "big": 10**7}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=b"a:1")
        size = sizes.get(request.url.path.rpartition("/")[2])
        if size is None:
            return httpx.Response(404)
        return httpx.Response(200, headers={"X-Gitlab-Size": str(size)})

    host = _host(handler, tmp_path)
    assert host.read_file(".remedy.yaml", SHA) == b"a:1"
    assert host.read_file("absent", SHA) is None
    with pytest.raises(VcsError, match="too large"):
        host.read_file("big", SHA)


def test_addresses() -> None:
    assert RepoConfig(slug="a/b").api_url == "https://api.github.com"
    assert RepoConfig(host="gitlab", slug="a/b").api_url == "https://gitlab.com/api/v4"
    own = RepoConfig(host="gitlab", slug="a/b/c", git_url="https://git.x/")
    assert own.api_url == "https://git.x/api/v4"
    with pytest.raises(ValidationError, match="owner/name"):
        RepoConfig(slug="a/b/c")
    with pytest.raises(ValidationError, match="same server"):
        RepoConfig(host="gitlab", slug="a/b", api_url="https://api.github.com")


def test_reviewers_are_in_the_request_that_opens_the_merge_request(
    tmp_path: Path,
) -> None:
    fake, result = _send(
        tmp_path, lambda base: Fake(base, GOOD), reviewers=("review-bot",)
    )
    assert isinstance(result, PullRequest)
    assert fake.body(REQUESTS)["reviewer_ids"] == [7]
    assert fake.did("PUT") == [] and fake.did("PATCH") == []


def test_without_reviewers_the_request_has_no_reviewer_field(tmp_path: Path) -> None:
    fake, result = _send(tmp_path, lambda base: Fake(base, GOOD))
    assert isinstance(result, PullRequest)
    assert "reviewer_ids" not in fake.body(REQUESTS)
    assert not [p for p in fake.did("GET") if p.endswith("/users")]


@pytest.mark.parametrize(
    "users",
    [
        {},
        {"review-bot": [{"id": 7, "username": "review-botx"}]},
        {"review-bot": [{"id": 7, "username": "review-bot"}] * 2},
    ],
    ids=["unknown", "not an exact match", "two matches"],
)
def test_a_reviewer_that_is_not_one_user_fails_before_the_commit(
    tmp_path: Path, users: dict[str, list[dict[str, Any]]]
) -> None:
    def make(base: str) -> Fake:
        fake = Fake(base, GOOD)
        fake.users = users
        return fake

    fake, result = _send(tmp_path, make, reviewers=("review-bot",))
    assert isinstance(result, VcsError) and "review-bot" in str(result)
    assert fake.did("POST") == [] and fake.did("DELETE") == []
    assert TOKEN not in str(result)
