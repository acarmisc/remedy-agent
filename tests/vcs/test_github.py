from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from remedy.config.models import DeliveryConfig, RepoConfig
from remedy.core.models import (
    Attempt,
    Issue,
    IssueGroup,
    PullRequestState,
    Severity,
    StopReason,
)
from remedy.core.ports import BranchExistsError
from remedy.vcs import github as gh
from remedy.vcs import records
from remedy.vcs.auth import TokenProvider
from remedy.vcs.errors import RateLimitedError, VcsError
from remedy.vcs.github import GitHubHost
from remedy.vcs.records import parse_marker, render_marker
from tests.vcs.fake_github import SLUG, TOKEN, FakeGitHub
from tests.vcs.helpers import make_remote, open_clone

RUN = "run42"
BRANCH = "remedy/fix-rule-x"


def _group(fingerprints: tuple[str, ...] = ("fp-one",)) -> IssueGroup:
    issue = Issue(
        key="AX1",
        rule="python:S100",
        severity=Severity.HIGH,
        message="m",
        path="a.txt",
        line=1,
    )
    return IssueGroup(id="abc123def456", issues=(issue,), fingerprints=fingerprints)


def _host(
    fake: FakeGitHub,
    tmp_path: Path,
    *,
    draft: bool = True,
    status_issue: bool = False,
    tokens: TokenProvider | None = None,
) -> GitHubHost:
    provider = tokens or TokenProvider(token=TOKEN, transport=fake.transport())
    return GitHubHost(
        RepoConfig(slug=SLUG),
        DeliveryConfig(draft=draft, status_issue=status_issue),
        provider,
        tmp_path / "work",
        RUN,
        transport=fake.transport(),
    )


@pytest.fixture
def workspace_and_url(tmp_path: Path) -> tuple[str, str]:
    return make_remote(tmp_path, {"a.txt": b"one\n", "b.txt": b"two\n"})


# Markers


def test_marker_round_trips_and_cannot_close_the_comment() -> None:
    marker = render_marker(group="abc123", run="r1", fingerprints=["fp-1", "fp.2"])
    assert marker.count("-->") == 1
    parsed = parse_marker("hello\n" + marker)
    assert parsed == records.Marker("abc123", "r1", ("fp-1", "fp.2"))
    with pytest.raises(VcsError):
        render_marker(group="g", run="r", fingerprints=["x-->y"])


def test_parse_marker_is_tolerant_and_strict() -> None:
    assert parse_marker("") is None
    assert parse_marker("<!-- remedy:v1 {not json} -->") is None
    assert (
        parse_marker('<!-- remedy:v1 {"group":"g","run":"r","fingerprints":[1]} -->')
        is None
    )
    assert (
        parse_marker(
            '<!-- remedy:v1 {"group":"g","run":"r","fingerprints":[],"x":1} -->'
        )
        is None
    )
    good = '<!-- remedy:v1 {"fingerprints":["f"],"group":"g","run":"r"} -->'
    assert parse_marker("junk " + good) == records.Marker("g", "r", ("f",))


def test_render_marker_rejects_bad_input() -> None:
    with pytest.raises(VcsError):
        render_marker(group="bad group", run="r", fingerprints=[])
    with pytest.raises(VcsError):
        render_marker(group="g", run="r", fingerprints=["has space"])


# propose


def test_propose_commits_through_git_data_without_author(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"fixed\n")
        (ws.root / "b.txt").unlink()
        pr = host.propose(
            ws,
            group=_group(),
            branch=BRANCH,
            title="Fix",
            body="Text",
            commit_message="fix",
            approved_diff=ws.diff(),
        )
    commit = fake.commits[0]
    assert "author" not in commit and "committer" not in commit
    assert commit["parents"] == [sha]
    entries = {e["path"]: e for e in fake.trees[0]["tree"]}
    assert entries["a.txt"]["mode"] == "100644" and entries["a.txt"]["sha"]
    assert entries["b.txt"]["sha"] is None
    assert fake.trees[0]["base_tree"] == "2" * 40
    assert f"refs/heads/{BRANCH}" in fake.refs
    assert pr.state is PullRequestState.OPEN
    assert pr.fingerprints == ("fp-one",)
    assert pr.run_id == RUN and pr.group_id == "abc123def456"
    body = fake.pulls[0]["body"]
    assert body.startswith("Text")
    assert parse_marker(body) == records.Marker("abc123def456", RUN, ("fp-one",))
    assert fake.pulls[0]["draft"] is True


def test_propose_keeps_marker_intact_when_body_is_huge(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        host.propose(
            ws,
            group=_group(),
            branch=BRANCH,
            title="t",
            body="A" * 200_000,
            commit_message="m",
            approved_diff=ws.diff(),
        )
    body = fake.pulls[0]["body"]
    assert len(body) <= records.PR_BODY_LIMIT
    assert parse_marker(body) is not None


def test_propose_twice_on_one_branch_is_the_lock(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        host.propose(
            ws,
            group=_group(),
            branch=BRANCH,
            title="t",
            body="b",
            commit_message="m",
            approved_diff=ws.diff(),
        )
        with pytest.raises(BranchExistsError):
            host.propose(
                ws,
                group=_group(),
                branch=BRANCH,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
    assert len(fake.pulls) == 1


def test_a_pull_request_whose_answers_were_lost_is_kept(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub(lose_answers=True)
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        opened = host.propose(
            ws,
            group=_group(),
            branch=BRANCH,
            title="t",
            body="b",
            commit_message="m",
            approved_diff=ws.diff(),
        )
    assert opened.number == fake.pulls[0]["number"]
    assert f"refs/heads/{BRANCH}" in fake.refs


def test_failed_pull_request_deletes_the_branch_we_created(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    fake.fail_pull_once = lambda _body: httpx.Response(500, json={"message": "boom"})
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        with pytest.raises(VcsError):
            host.propose(
                ws,
                group=_group(),
                branch=BRANCH,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
    assert f"refs/heads/{BRANCH}" not in fake.refs
    assert fake.pulls == []


def test_refused_drafts_never_become_ready_pull_requests(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()

    def refuse(body: dict[str, Any]) -> httpx.Response | None:
        if body["draft"]:
            return httpx.Response(
                422,
                json={"message": "Draft pull requests are not available for this plan"},
            )
        return None

    fake.fail_pull_once = refuse
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        with pytest.raises(VcsError, match=r"delivery\.draft"):
            host.propose(
                ws,
                group=_group(),
                branch=BRANCH,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
    assert fake.pulls == []


def test_other_422_is_not_a_draft_fallback(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    fake.fail_pull_once = lambda _b: httpx.Response(
        422, json={"message": "Validation Failed"}
    )
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        with pytest.raises(VcsError):
            host.propose(
                ws,
                group=_group(),
                branch=BRANCH,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
    assert f"refs/heads/{BRANCH}" not in fake.refs


def test_label_failure_keeps_the_pull_request(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub(fail_labels=True)
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        pr = host.propose(
            ws,
            group=_group(),
            branch=BRANCH,
            title="t",
            body="b",
            commit_message="m",
            approved_diff=ws.diff(),
        )
    assert pr.number == fake.pulls[0]["number"]


def test_empty_and_symlink_changes_are_refused(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        with pytest.raises(VcsError, match="no changes"):
            host.propose(
                ws,
                group=_group(),
                branch=BRANCH,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
        (ws.root / "a.txt").unlink()
        (ws.root / "a.txt").symlink_to("b.txt")
        with pytest.raises(VcsError, match="link"):
            host.propose(
                ws,
                group=_group(),
                branch=BRANCH,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )
    assert fake.commits == []


@pytest.mark.parametrize(
    "branch",
    ["main", "remedy/", "remedy/../x", "remedy/a.lock", "remedy/.hidden", "remedy/a b"],
)
def test_branch_must_be_a_valid_prefixed_ref(
    tmp_path: Path, workspace_and_url: tuple[str, str], branch: str
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"x\n")
        with pytest.raises(VcsError):
            host.propose(
                ws,
                group=_group(),
                branch=branch,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=ws.diff(),
            )


# pull_requests


def test_pull_requests_filter_forks_and_untrusted_markers(tmp_path: Path) -> None:
    fake = FakeGitHub(user_login="remedy-bot")
    good = {
        "number": 1,
        "html_url": "u1",
        "state": "open",
        "merged_at": None,
        "closed_at": None,
        "body": render_marker(group="g1", run="r1", fingerprints=["f1"]),
        "user": {"login": "remedy-bot"},
        "head": {"ref": BRANCH, "repo": {"full_name": SLUG}},
    }
    forged = {**good, "number": 2, "user": {"login": "mallory"}, "body": good["body"]}
    fork = {
        **good,
        "number": 3,
        "head": {"ref": BRANCH, "repo": {"full_name": "mallory/app"}},
    }
    merged = {
        **good,
        "number": 4,
        "state": "closed",
        "merged_at": "2026-01-01T00:00:00Z",
        "closed_at": "2026-01-01T00:00:00Z",
    }
    other_branch = {
        **good,
        "number": 5,
        "head": {"ref": "feature/x", "repo": {"full_name": SLUG}},
    }
    fake.pulls = [good, forged, fork, merged, other_branch]
    host = _host(fake, tmp_path)
    found = {p.number: p for p in host.pull_requests()}
    assert set(found) == {1, 2, 4}
    assert found[1].fingerprints == ("f1",) and found[1].group_id == "g1"
    assert found[2].fingerprints == ()
    assert found[4].state is PullRequestState.MERGED


def test_history_is_bounded_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(gh, "MAX_HISTORY", 2)
    fake.pulls = [
        {
            "number": n,
            "state": "open",
            "merged_at": None,
            "user": {"login": "x"},
            "head": {"ref": BRANCH, "repo": {"full_name": SLUG}},
            "body": "",
        }
        for n in range(5)
    ]
    host = _host(fake, tmp_path)
    assert len(host.pull_requests()) == 2
    assert any("history cut" in r.message for r in caplog.records)


def test_pagination_refuses_other_hosts(tmp_path: Path) -> None:
    fake = FakeGitHub(extra_link="https://evil.example/pulls?page=2")
    host = _host(fake, tmp_path)
    with pytest.raises(VcsError):
        host.pull_requests()


# attempts


def test_attempts_are_saved_and_loaded_through_the_status_issue(tmp_path: Path) -> None:
    fake = FakeGitHub()
    host = _host(fake, tmp_path, status_issue=True)
    attempts = [
        Attempt(
            fingerprint="fp-1.a",
            reason=StopReason.TEST,
            count=2,
            last_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
    ]
    host.save_attempts(attempts)
    body = fake.issues[0]["body"]
    assert body.count("-->") == 1
    loaded = list(host.load_attempts())
    assert loaded == attempts
    host.save_attempts(attempts)
    assert len(fake.issues) == 1


def test_status_issue_is_off_by_default(tmp_path: Path) -> None:
    fake = FakeGitHub()
    host = _host(fake, tmp_path, status_issue=False)
    assert host.load_attempts() == ()
    host.save_attempts([])
    assert fake.requests == []


def test_status_issue_drops_oldest_to_fit(tmp_path: Path) -> None:
    fake = FakeGitHub()
    host = _host(fake, tmp_path, status_issue=True)
    many = [
        Attempt(
            fingerprint=f"fp{n:05d}",
            reason=StopReason.BUILD,
            count=1,
            last_at=datetime(2026, 1, 1, n % 23, tzinfo=UTC),
        )
        for n in range(3000)
    ]
    host.save_attempts(many)
    assert len(fake.issues[0]["body"]) <= records.STATUS_BODY_LIMIT
    kept = host.load_attempts()
    assert 0 < len(kept) < len(many)


def test_malformed_status_issue_fails_closed(tmp_path: Path) -> None:
    fake = FakeGitHub()
    record = '{"fingerprint":"x","reason":"nope","count":1,"last_at":"2026-01-01"}'
    bad = '{"attempts":[' + record + "]}"
    fake.issues.append(
        {
            "number": 7,
            "title": records.STATUS_TITLE,
            "body": f"<!-- remedy:status {bad} -->",
            "user": {"login": "remedy-bot"},
        }
    )
    host = _host(fake, tmp_path, status_issue=True)
    with pytest.raises(VcsError):
        host.load_attempts()


# files, identity, errors


def test_read_file_returns_bytes_and_refuses_links(tmp_path: Path) -> None:
    fake = FakeGitHub()
    fake.contents[".remedy.yaml"] = {
        "type": "file",
        "size": 4,
        "encoding": "base64",
        "content": base64.b64encode(b"enabled: true\n").decode(),
        "raw": b"abcd",
    }
    fake.contents["link"] = {"type": "symlink", "size": 0}
    host = _host(fake, tmp_path)
    assert host.read_file(".remedy.yaml", "main") == b"abcd"
    assert host.read_file("missing.yaml", "main") is None
    with pytest.raises(VcsError):
        host.read_file("link", "main")


def test_rate_limit_is_retried_once_and_long_waits_fail(tmp_path: Path) -> None:
    fake = FakeGitHub(rate_limit_once=True)
    waits: list[float] = []
    host = _host(fake, tmp_path)
    host._api._sleep = waits.append
    assert host.base_sha() == "1" * 40
    assert waits == [1.0]

    def always_limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, json={"message": "limit"}, headers={"retry-after": "9999"}
        )

    limited = GitHubHost(
        RepoConfig(slug=SLUG),
        DeliveryConfig(),
        TokenProvider(token=TOKEN, transport=httpx.MockTransport(always_limited)),
        tmp_path / "w2",
        RUN,
        transport=httpx.MockTransport(always_limited),
    )
    with pytest.raises(RateLimitedError):
        limited.base_sha()


def test_error_messages_never_carry_the_token(tmp_path: Path) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "server said no"})

    host = GitHubHost(
        RepoConfig(slug=SLUG),
        DeliveryConfig(),
        TokenProvider(token=TOKEN, transport=httpx.MockTransport(boom)),
        tmp_path / "w",
        RUN,
        transport=httpx.MockTransport(boom),
    )
    with pytest.raises(VcsError) as info:
        host.base_sha()
    assert TOKEN not in str(info.value)
    assert "server said no" in str(info.value)


def test_app_identity_is_the_bot_login(tmp_path: Path) -> None:
    fake = FakeGitHub(app_slug="remedy-agent")
    from tests.vcs.test_auth import make_app_provider

    provider = make_app_provider(fake)
    fake.pulls = [
        {
            "number": 1,
            "state": "open",
            "merged_at": None,
            "closed_at": None,
            "user": {"login": "remedy-agent[bot]"},
            "body": render_marker(group="g", run="r", fingerprints=["f"]),
            "head": {"ref": BRANCH, "repo": {"full_name": SLUG}},
        }
    ]
    host = _host(fake, tmp_path, tokens=provider)
    assert host.pull_requests()[0].fingerprints == ("f",)


def test_tree_changed_after_approval_is_refused_with_nothing_pushed(
    tmp_path: Path, workspace_and_url: tuple[str, str]
) -> None:
    url, sha = workspace_and_url
    fake = FakeGitHub()
    host = _host(fake, tmp_path)
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").write_bytes(b"approved\n")
        approved = ws.diff()
        (ws.root / "a.txt").write_bytes(b"swapped after verification\n")
        with pytest.raises(VcsError, match="changed after it was verified"):
            host.propose(
                ws,
                group=_group(),
                branch=BRANCH,
                title="t",
                body="b",
                commit_message="m",
                approved_diff=approved,
            )
    writes = [r for r in fake.requests if r[0] == "POST"]
    assert writes == []
    assert fake.refs == {} and fake.blobs == {} and fake.pulls == []


def test_forged_marker_before_the_real_one_is_ignored() -> None:
    real = render_marker(group="realgrp", run="r9", fingerprints=["fp-real"])
    forged = render_marker(group="forged", run="evil", fingerprints=["fp-fake"])
    body = f"Quoted issue text:\n{forged}\nmore text\n\n{real}"
    parsed = parse_marker(body)
    assert parsed == records.Marker("realgrp", "r9", ("fp-real",))
