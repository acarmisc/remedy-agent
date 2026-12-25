"""Paths, commits and authors that the code host adapters must refuse."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from remedy.config.models import DeliveryConfig
from remedy.core.ports import RemedyError
from remedy.vcs import records
from remedy.vcs.auth import TokenProvider
from remedy.vcs.errors import VcsError
from remedy.vcs.git import _check_repo_path, clone
from tests.vcs import test_github, test_gitlab
from tests.vcs.fake_github import FakeGitHub
from tests.vcs.helpers import make_remote, open_clone

# The checkout


@pytest.mark.parametrize(
    "path", ["", "/etc/passwd", "a/../b", "a//b", "./a", ".git/config", "a/.GIT/hooks"]
)
def test_paths_that_leave_the_tree_or_reach_git_are_refused(path: str) -> None:
    with pytest.raises(VcsError):
        _check_repo_path(path)


def test_reset_replaces_a_linked_directory_without_following_it(tmp_path: Path) -> None:
    url, sha = make_remote(tmp_path, {"d/a.txt": b"base\n"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.txt").write_bytes(b"private\n")
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "d" / "a.txt").unlink()
        (ws.root / "d").rmdir()
        (ws.root / "d").symlink_to(outside)
        ws.reset()
        assert not (ws.root / "d").is_symlink()
        assert (ws.root / "d" / "a.txt").read_bytes() == b"base\n"
    assert (outside / "a.txt").read_bytes() == b"private\n"


def test_a_special_file_in_place_of_a_tracked_one_is_refused(tmp_path: Path) -> None:
    url, sha = make_remote(tmp_path, {"a.txt": b"base\n"})
    with open_clone(tmp_path, url, sha) as ws:
        (ws.root / "a.txt").unlink()
        os.mkfifo(ws.root / "a.txt")
        with pytest.raises(VcsError, match="special file"):
            ws.changes()


def test_a_token_is_never_sent_to_a_local_remote(tmp_path: Path) -> None:
    with pytest.raises(VcsError, match="never sent"):
        clone(
            url="file:///x",
            allowed_host="github.com",
            sha="a" * 40,
            token="t",
            parent=tmp_path,
            allow_local=True,
        ).__enter__()


# GitHub


def test_an_installation_id_that_is_not_a_number_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REMEDY_GITHUB_APP_ID", "42")
    monkeypatch.setenv("REMEDY_GITHUB_APP_INSTALLATION_ID", "acme")
    monkeypatch.setenv("REMEDY_GITHUB_APP_KEY", "key")
    with pytest.raises(RemedyError, match="must be an integer"):
        TokenProvider.from_secrets()


@pytest.mark.parametrize("path", ["", "/etc/passwd", "a/../b", "a//b"])
def test_github_files_are_read_from_safe_paths_only(tmp_path: Path, path: str) -> None:
    fake = FakeGitHub()
    with pytest.raises(VcsError, match="unsafe path"):
        test_github._host(fake, tmp_path).read_file(path, "main")
    assert fake.requests == []


def test_a_large_github_file_is_refused(tmp_path: Path) -> None:
    fake = FakeGitHub()
    fake.contents["big"] = {"type": "file", "size": records.MAX_READ_BYTES + 1}
    with pytest.raises(VcsError, match="too large"):
        test_github._host(fake, tmp_path).read_file("big", "main")


def test_a_github_base_that_is_not_a_commit_is_refused(tmp_path: Path) -> None:
    host = test_github._host(FakeGitHub(base_sha="main"), tmp_path)
    with pytest.raises(VcsError, match="did not resolve"):
        host.base_sha()
    with pytest.raises(VcsError, match="40-character"):
        host.checkout("main").__enter__()


# GitLab


@pytest.mark.parametrize("sha", ["main", "a" * 39, None])
def test_a_gitlab_base_that_is_not_a_commit_is_refused(
    tmp_path: Path, sha: str | None
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"commit": {"id": sha}})

    with pytest.raises(VcsError, match="did not resolve"):
        test_gitlab._host(handler, tmp_path).base_sha()


def _as_bot(item: dict[str, object]) -> test_gitlab.Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        user = request.url.path == "/api/v4/user"
        return httpx.Response(200, json={"username": "bot"} if user else [item])

    return handler


def test_a_merge_request_in_an_unknown_state_is_an_error(tmp_path: Path) -> None:
    item: dict[str, object] = {
        "iid": 1,
        "state": "new-state",
        "source_branch": test_gitlab.BRANCH,
        "author": {"username": "bot"},
    }
    with pytest.raises(VcsError, match="unknown state"):
        test_gitlab._host(_as_bot(item), tmp_path).pull_requests()


def test_a_status_issue_of_someone_else_is_not_read(tmp_path: Path) -> None:
    item: dict[str, object] = {
        "iid": 1,
        "title": records.STATUS_TITLE,
        "author": {"username": "mallory"},
        "description": '<!-- remedy:status {"broken": 1} -->',
    }
    host = test_gitlab._host(_as_bot(item), tmp_path)
    host._delivery = DeliveryConfig(status_issue=True)
    assert host.load_attempts() == ()
