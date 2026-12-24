"""What the simulated GitLab of tests/e2e cannot show: hostile and unusual answers."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from remedy.config.models import DeliveryConfig, RepoConfig
from remedy.core.models import Issue, IssueGroup, PullRequestState, Severity
from remedy.core.ports import BranchExistsError
from remedy.vcs.errors import VcsError
from remedy.vcs.git import blob_sha
from remedy.vcs.gitlab import GitLabHost
from remedy.vcs.records import parse_marker, render_marker
from tests.vcs.helpers import make_remote, open_clone

TOKEN = "glpat-TEST_SECRET_1234567890"
BRANCH = "remedy/fix-rule-x"
SHA = "a" * 40
Handler = Callable[[httpx.Request], httpx.Response]


def _host(handler: Handler, tmp_path: Path) -> GitLabHost:
    return GitLabHost(
        RepoConfig(
            host="gitlab", slug="group/sub/app", git_url="https://git.example.com"
        ),
        DeliveryConfig(),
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

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().partition("?")[0]
        assert path.startswith("/api/v4/projects/group%2Fsub%2Fapp/"), path
        assert request.headers["private-token"] == TOKEN
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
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


def _propose(
    tmp_path: Path, stored: dict[str, tuple[bytes, str]], error: httpx.Response | None
) -> Fake:
    url, base = make_remote(tmp_path, {"d/a.txt": b"one\n", "b.txt": b"two\n"})
    fake = Fake(base, stored)
    fake.commit_error = error
    issue = Issue(
        key="AX1",
        rule="python:S100",
        severity=Severity.HIGH,
        message="m",
        path="d/a.txt",
        line=1,
    )
    with open_clone(tmp_path, url, base) as ws:
        (ws.root / "d/a.txt").write_bytes(b"fixed\r\n")
        (ws.root / "b.txt").unlink()
        (ws.root / "run.sh").write_bytes(b"#!/bin/sh\n")
        (ws.root / "run.sh").chmod(0o755)
        try:
            _host(fake, tmp_path).propose(
                ws,
                group=IssueGroup(id="g1", issues=(issue,), fingerprints=("fp",)),
                branch=BRANCH,
                title="T" * 300,
                body="Text\n/merge\n  /approve\na/b",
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
    assert not [line for line in text.splitlines() if line.strip().startswith("/")]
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
    with pytest.raises(VcsError, match="something else"):
        _propose(tmp_path, stored, None)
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
    assert FAKES[-1].did("DELETE") == [], "the branch may belong to another run"
    assert TOKEN not in str(info.value)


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
