from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pytest

from remedy.config.models import SelectConfig, SonarConfig, VerifyConfig
from remedy.core.models import (
    CheckStatus,
    Issue,
    IssueGroup,
    RuleInfo,
    Severity,
    StopReason,
)
from remedy.core.ports import (
    Change,
    RemedyError,
    SandboxLostError,
    VerifierUnavailableError,
)
from remedy.sources.client import SonarError
from remedy.sources.mcp import (
    McpError,
    McpSource,
    _issue_list,
    _json_from_text,
    _reported_total,
)
from remedy.verify.scanner import SonarScanner
from remedy.verify.sonar import (
    SonarScanVerifier,
    _guard_temp_key,
    remove_leftover_branches,
    remove_leftovers,
)

FAKE = Path(__file__).with_name("fake_scanner.py")
REAL = "real-proj"
PREFIX = "tmp-remedy-"
TOKEN = "tok-VERIFY-1"


def issue(key: str, line: int = 10, message: str = "bad") -> Issue:
    return Issue(
        key=key,
        rule="r:A",
        severity=Severity.HIGH,
        message=message,
        path="a.py",
        line=line,
        line_hash="h",
    )


class FakeApi:
    def __init__(
        self, edition: str | None = "community", fail_deletes: bool = False
    ) -> None:
        self.edition = edition
        self.fail_deletes = fail_deletes
        self.posts: list[tuple[str, dict[str, str]]] = []
        self.gets: list[tuple[str, Any]] = []
        self.components: list[dict[str, Any]] = []
        self.stuck: set[str] = set()
        self.indexed: set[str] = set()
        self.branches: list[dict[str, Any]] = []

    def get(self, endpoint: str, params: Mapping[str, str | int] | None = None) -> Any:
        self.gets.append((endpoint, dict(params or {})))
        if endpoint == "/api/navigation/global":
            return {"edition": self.edition} if self.edition is not None else {}
        if endpoint == "/api/qualityprofiles/search":
            return {"profiles": [{"key": "p1", "name": "Py Way", "language": "py"}]}
        if endpoint == "/api/ce/task":
            return {"task": {"status": "SUCCESS"}}
        if endpoint == "/api/components/search":
            # As the server does: every word of q must be part of the name.
            words = str((params or {})["q"]).split()
            return {
                "components": [
                    c for c in self.components if all(w in c["name"] for w in words)
                ]
            }
        if endpoint == "/api/components/show":
            path = str((params or {})["component"]).split(":")[1]
            if path not in self.indexed:
                raise SonarError("not found", status=404)
            return {}
        if endpoint == "/api/project_branches/list":
            return {"branches": self.branches}
        raise AssertionError(f"unexpected GET {endpoint}")

    def post(self, endpoint: str, data: Mapping[str, str]) -> Any:
        self.posts.append((endpoint, dict(data)))
        if endpoint == "/api/projects/create":
            self.components.append({"key": data["project"], "name": data["name"]})
        if endpoint == "/api/projects/delete" and data["project"] in self.stuck:
            raise RemedyError("HTTP 403")
        if self.fail_deletes and "delete" in endpoint:
            raise RemedyError("delete refused")
        return {}


class FakeSource:
    def __init__(
        self,
        queue: list[list[Issue]],
        log: list[tuple[str, str | None]],
        key: str,
        branch: str | None,
    ) -> None:
        self.queue = queue
        self.log = log
        self.key = key
        self.branch = branch

    def search(self) -> list[Issue]:
        self.log.append((self.key, self.branch))
        return list(self.queue.pop(0))

    def rule(self, key: str) -> RuleInfo:
        return RuleInfo(key=key, name=key)


class FakeWorkspace:
    def __init__(
        self,
        root: Path,
        base_sha: str = "base",
        new: str = "",
        status: Any = "added",
    ) -> None:
        self._root = root
        self._new, self._status = new, status
        self._sha = base_sha

    @property
    def root(self) -> Path:
        return self._root

    @property
    def base_sha(self) -> str:
        return self._sha

    def reset(self) -> None:
        raise AssertionError("not used")

    def diff(self) -> str:
        return ""

    def changes(self) -> Any:
        return [Change(self._new, self._status, 1, 1, False)] if self._new else []

    def is_ignored(self, path: str) -> bool:
        return False

    def files(self) -> list[str]:
        return []

    def read_base(self, path: str) -> bytes | None:
        return None


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        *,
        edition: str | None = "community",
        queue: list[list[Issue]] | None = None,
        sonar: Literal["auto", "branch", "temp_project"] = "auto",
    ) -> None:
        self.tmp = tmp_path
        self.api = FakeApi(edition=edition)
        self.searches: list[tuple[str, str | None]] = []
        self.queue = queue if queue is not None else [[issue("B1")], [issue("A1")]]
        self.log = tmp_path / "fake.json"
        self.cfg = tmp_path / "fake-config.json"
        self.set_scanner_mode("ok")
        self.base = tmp_path / "base"
        self.base.mkdir()
        self.tree = tmp_path / "tree"
        self.tree.mkdir()
        (tmp_path / "work").mkdir()
        self.sonar = SonarConfig(url="https://sonar.example.test", project=REAL)
        self.verify_cfg = VerifyConfig(sonar=sonar, temp_project_prefix=PREFIX)

    def set_scanner_mode(self, mode: str, log_line: str = "") -> None:
        self.cfg.write_text(
            json.dumps(
                {
                    "log": str(self.tmp / "fake.json"),
                    "expect_token": TOKEN,
                    "mode": mode,
                    "log_line": log_line,
                }
            ),
            encoding="utf-8",
        )

    def verifier(self, run_id: str = "run-1") -> SonarScanVerifier:
        scanner = SonarScanner(
            [sys.executable, str(FAKE), str(self.cfg)],
            work_root=self.tmp / "work",
            token_provider=lambda: TOKEN,
        )

        def issues_for(key: str, branch: str | None) -> FakeSource:
            return FakeSource(self.queue, self.searches, key, branch)

        return SonarScanVerifier(
            self.api,
            sonar=self.sonar,
            verify=self.verify_cfg,
            scanner=scanner,
            issues_for=issues_for,
            base_tree=self.base,
            base_sha="base",
            run_id=run_id,
        )

    def group(self, *issues: Issue) -> IssueGroup:
        return IssueGroup(id="abcdef123456", issues=tuple(issues), fingerprints=("f",))

    def last_log(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.log.read_text(encoding="utf-8"))
        return data


def posts_to(api: FakeApi, endpoint: str) -> list[dict[str, str]]:
    return [data for ep, data in api.posts if ep == endpoint]


# --- happy paths ------------------------------------------------------------


def test_temp_project_resolves_fixed_issue(tmp_path: Path) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], []])
    v = h.verifier()
    v.prepare(timeout=120)
    result = v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    assert result.failure is None
    assert result.sonar_verified is True
    assert result.resolved == ("T1",)
    assert result.remaining == () and result.introduced == ()
    assert [c.name for c in result.checks] == ["sonar"]
    assert result.checks[0].status is CheckStatus.PASSED
    created = posts_to(h.api, "/api/projects/create")
    assert created == [
        {
            "project": PREFIX + "run-1",
            "name": "remedy verify run-1",
            "visibility": "private",
        }
    ]
    assert posts_to(h.api, "/api/qualityprofiles/add_project") == [
        {"project": PREFIX + "run-1", "language": "py", "qualityProfile": "Py Way"}
    ]
    assert h.searches[0][0] == PREFIX + "run-1"
    log = h.last_log()
    assert log["props"]["sonar.projectKey"] == PREFIX + "run-1"
    assert log["props"]["sonar.host.url"] == "https://sonar.example.test"


def test_remaining_and_introduced_fail_with_detail(tmp_path: Path) -> None:
    h = Harness(
        tmp_path,
        queue=[[issue("B1")], [issue("A1"), issue("A2", line=99, message="new")]],
    )
    v = h.verifier()
    v.prepare(timeout=120)
    result = v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    assert result.failure is StopReason.SONAR
    assert result.sonar_verified is True
    assert result.remaining == ("T1",)
    assert result.introduced == ("r:A a.py:99 new",)
    assert "still open" in result.checks[0].detail
    assert "introduced: r:A a.py:99 new" in result.checks[0].detail
    assert result.checks[0].status is CheckStatus.FAILED


def test_scan_failure_during_verify_ends_the_run_and_hides_token(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    v = h.verifier()
    v.prepare(timeout=120)
    h.set_scanner_mode("fail")
    with pytest.raises(VerifierUnavailableError) as info:
        v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    assert TOKEN not in str(info.value)
    assert "[redacted]" in str(info.value)


def test_branch_strategy_on_developer_edition(tmp_path: Path) -> None:
    h = Harness(tmp_path, edition="developer")
    v = h.verifier()
    v.prepare(timeout=120)
    v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    assert posts_to(h.api, "/api/projects/create") == []
    assert {key for key, _ in h.searches} == {REAL}
    assert {branch for _, branch in h.searches} == {"remedy-verify-run-1"}
    assert h.last_log()["props"]["sonar.branch.name"] == "remedy-verify-run-1"
    v.close()
    assert posts_to(h.api, "/api/project_branches/delete") == [
        {"project": REAL, "branch": "remedy-verify-run-1"}
    ]
    assert posts_to(h.api, "/api/projects/delete") == []


def test_auto_with_unknown_edition_uses_temp_project(tmp_path: Path) -> None:
    h = Harness(tmp_path, edition=None)
    v = h.verifier()
    v.prepare(timeout=120)
    assert posts_to(h.api, "/api/projects/create")


def test_explicit_branch_on_community_is_refused(tmp_path: Path) -> None:
    h = Harness(tmp_path, edition="community", sonar="branch")
    with pytest.raises(RemedyError, match="non-community"):
        h.verifier().prepare(timeout=120)


# --- guards and lifecycle ---------------------------------------------------


def test_verify_before_prepare_raises(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    with pytest.raises(RemedyError, match="prepare"):
        h.verifier().verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=10)


def test_base_sha_mismatch_raises(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    v = h.verifier()
    v.prepare(timeout=120)
    with pytest.raises(RemedyError, match="base"):
        v.verify(
            h.group(issue("T1")), FakeWorkspace(h.tree, base_sha="other"), timeout=10
        )


def test_baseline_failure_raises_and_close_removes_what_was_created(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    h.set_scanner_mode("fail")
    v = h.verifier()
    with pytest.raises(RemedyError):
        v.prepare(timeout=120)
    v.close()
    assert posts_to(h.api, "/api/projects/delete") == [{"project": PREFIX + "run-1"}]
    v.close()
    assert len(posts_to(h.api, "/api/projects/delete")) == 1


def test_close_never_raises_and_is_idempotent(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.api.fail_deletes = True
    v = h.verifier()
    v.prepare(timeout=120)
    v.close()
    v.close()


def test_second_prepare_after_failure_is_refused(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.set_scanner_mode("fail")
    v = h.verifier()
    with pytest.raises(RemedyError):
        v.prepare(timeout=120)
    with pytest.raises(RemedyError, match="earlier prepare"):
        v.prepare(timeout=120)
    assert len(posts_to(h.api, "/api/projects/create")) == 1


def test_temp_key_equal_to_real_key_is_refused() -> None:
    with pytest.raises(RemedyError):
        _guard_temp_key("real-proj", "real-", "real-proj")


def test_temp_key_without_prefix_is_refused() -> None:
    with pytest.raises(RemedyError):
        _guard_temp_key(REAL, PREFIX, REAL)
    with pytest.raises(RemedyError):
        _guard_temp_key("other-project", PREFIX, REAL)


def test_bad_run_id_is_rejected(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    with pytest.raises(ValueError):
        h.verifier(run_id="../evil")


def test_malicious_tree_cannot_redirect_the_scanner(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    (h.base / "sonar-project.properties").write_text(
        "sonar.host.url=https://attacker.example\n"
        "sonar.projectKey=real-proj\n"
        "sonar.scanner.javaExePath=/tmp/evil\n"
        "sonar.sources=../../etc\n",
        encoding="utf-8",
    )
    with pytest.raises(RemedyError, match="not a relative path"):
        h.verifier().prepare(timeout=120)
    assert not h.log.exists(), "the scanner must not start on a hostile tree"


def test_symlinked_scan_root_is_refused(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(h.tree)
    v = h.verifier()
    v.prepare(timeout=120)
    h.log.unlink()
    with pytest.raises(VerifierUnavailableError, match="plain directory"):
        v.verify(h.group(issue("T1")), FakeWorkspace(link), timeout=120)
    assert not h.log.exists(), "the scanner must not start on a symlinked root"


# --- leftovers --------------------------------------------------------------


def test_only_old_projects_of_killed_runs_are_deleted() -> None:
    api = FakeApi()
    old = PREFIX + "20261222-030000-0a1b2c3d"
    names = [
        old,
        PREFIX + "20261224-090000-0a1b2c3d",
        PREFIX + "handmade",
        "x" + old,
        REAL,
    ]
    api.components = [{"key": name, "name": "remedy verify x"} for name in names]
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert remove_leftovers(api, PREFIX, now) == [old]
    assert posts_to(api, "/api/projects/delete") == [{"project": old}]


def test_a_later_run_finds_the_project_of_a_killed_run(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    killed = "20261222-030000-0a1b2c3d"
    h.verifier(run_id=killed).prepare(timeout=120)
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert remove_leftovers(h.api, PREFIX, now) == [PREFIX + killed]


def test_one_leftover_that_can_not_go_does_not_keep_the_others() -> None:
    api = FakeApi()
    names = [
        PREFIX + "99999999-999999-0a",
        PREFIX + "20261221-030000-0a1b2c3d",
        PREFIX + "20261222-030000-0a1b2c3d",
    ]
    api.components = [{"key": name, "name": "remedy verify x"} for name in names]
    api.stuck = {names[1]}
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert remove_leftovers(api, PREFIX, now) == [names[2]]


def test_only_old_branches_of_killed_runs_are_deleted(tmp_path: Path) -> None:
    h = Harness(tmp_path, edition="developer")
    old = "remedy-verify-20201222-030000-0a1b2c3d"
    live = f"remedy-verify-{datetime.now(UTC):%Y%m%d-%H%M%S}-0a1b2c3d"
    names = ["main", old, live, "remedy-verify-handmade", "x" + old]
    h.api.branches = [{"name": name, "isMain": name == "main"} for name in names]
    h.verifier().prepare(timeout=120)
    assert posts_to(h.api, "/api/project_branches/delete") == [
        {"project": REAL, "branch": old}
    ]
    h.api.branches = [{"name": old, "isMain": True}]
    assert remove_leftover_branches(h.api, REAL, datetime.now(UTC)) == []


# --- files that Sonar could not read -----------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "ERROR Unable to parse file: a.py",
        "ERROR Unable to parse source file : 'src/A.java'",
        "WARN  Failed to parse file [file:///w/a.ts] at line 3: ';' expected",
        "ERROR Failed to analyze file [a.ts] from TypeScript: boom",
        "WARN  Cannot analyse 'main.tf': boom",
    ],
)
def test_issues_of_a_file_that_no_longer_parses_are_not_resolved(
    tmp_path: Path, line: str
) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], []])
    v = h.verifier()
    v.prepare(timeout=120)
    h.set_scanner_mode("unparsed", line)
    result = v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    assert result.failure is StopReason.SONAR and result.resolved == ()
    assert result.checks[0].status is CheckStatus.FAILED
    assert f"not analysed: {line[6:]}" in result.checks[0].detail


def test_code_moved_out_of_the_scan_is_not_fixed(tmp_path: Path) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], [], []])
    v = h.verifier()
    v.prepare(timeout=120)
    moved = FakeWorkspace(h.tree, new="generated/b.py")
    result = v.verify(h.group(issue("T1")), moved, timeout=120)
    assert result.failure is StopReason.SONAR and result.resolved == ()
    assert "generated/b.py" in result.checks[0].detail
    h.api.indexed = {"generated/b.py"}
    assert v.verify(h.group(issue("T1")), moved, timeout=120).ok


def test_code_under_test_can_not_change_what_is_scanned(tmp_path: Path) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], []])
    (h.base / "sonar-project.properties").write_text("sonar.sources=src\n")
    (h.base / "python").symlink_to("/usr/bin/env")
    v = h.verifier()
    v.prepare(timeout=120)
    (h.tree / "sonar-project.properties").write_text("sonar.exclusions=a.py\n")
    (h.tree / "python").symlink_to("/usr/bin/env")
    (h.tree / "secret.py").symlink_to("/etc/hosts")
    v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    properties = json.dumps(h.last_log())
    assert "sonar.sources" in properties and "sonar.exclusions" not in properties
    assert not (h.tree / "secret.py").is_symlink()
    assert (h.tree / "python").is_symlink()


@pytest.mark.parametrize("name", ["generated/old.py"])
def test_code_moved_into_an_excluded_file_is_not_fixed(
    tmp_path: Path, name: str
) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], []])
    v = h.verifier()
    v.prepare(timeout=120)
    result = v.verify(
        h.group(issue("T1")),
        FakeWorkspace(h.tree, new=name, status="modified"),
        timeout=120,
    )
    assert result.failure is StopReason.SONAR


def test_a_link_to_a_folder_outside_stops_the_base_scan(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    (h.base / "lib").symlink_to("/etc")
    with pytest.raises(RemedyError, match=r"out of the workspace: lib"):
        h.verifier().prepare(timeout=120)
    assert not h.log.exists(), "the scanner must not start"


def test_ignored_scan_settings_are_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    h = Harness(tmp_path)
    (h.base / "sonar-project.properties").write_text(
        "sonar.projectKey=x\nsonar.sources=src\nsonar.modules=web,api\n"
        "sonar.javascript.lcov.reportPaths=c.info\n"
    )
    with caplog.at_level("WARNING"):
        h.verifier().prepare(timeout=120)
    (text,) = [m for m in caplog.messages if "does not use" in m]
    assert "sonar.modules" in text
    assert "reportPaths" not in text and "projectKey" not in text
    assert "sonar.sources" not in text


def test_an_old_link_can_not_be_pointed_at_a_secret(tmp_path: Path) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], []])
    (h.base / "python").symlink_to("/usr/bin/env")
    v = h.verifier()
    v.prepare(timeout=120)
    (h.tree / "python").symlink_to("/etc/hosts")
    v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    assert not (h.tree / "python").is_symlink()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can remove it")
def test_a_link_that_can_not_be_removed_ends_the_run(tmp_path: Path) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], []])
    v = h.verifier()
    v.prepare(timeout=120)
    locked = h.tree / "locked"
    locked.mkdir()
    (locked / "x").symlink_to("/etc/hosts")
    locked.chmod(0o555)
    try:
        with pytest.raises(SandboxLostError):
            v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    finally:
        locked.chmod(0o755)


def test_a_file_that_never_parsed_does_not_block_other_fixes(tmp_path: Path) -> None:
    h = Harness(tmp_path, queue=[[issue("B1")], []])
    h.set_scanner_mode("unparsed", "ERROR Unable to parse file: template.py")
    v = h.verifier()
    v.prepare(timeout=120)
    result = v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
    assert result.failure is None and result.resolved == ("T1",)


# --- MCP response parsing ----------------------------------------------------


def test_mcp_text_must_be_json() -> None:
    class Block:
        type = "text"
        text = "not json"

    class Result:
        content = (Block(),)

    with pytest.raises(McpError):
        _json_from_text(Result(), "tool")


def test_mcp_issue_list_requires_fields_and_known_severity() -> None:
    good = {
        "key": "k",
        "rule": "r",
        "component": "p:a",
        "message": "m",
        "severity": "MAJOR",
    }
    assert _issue_list({"issues": [good]}) == [good]
    with pytest.raises(McpError):
        _issue_list({"issues": [{"key": "k"}]})
    with pytest.raises(McpError):
        _issue_list({"issues": [{**good, "severity": "WAT"}]})
    with pytest.raises(McpError):
        _issue_list({"nope": []})
    assert _reported_total({"paging": {"total": 7}}) == 7
    assert _reported_total({}) is None


def test_mcp_session_error_hides_token(tmp_path: Path) -> None:
    source = McpSource(
        SonarConfig(url="https://sonar.example.test", project=REAL),
        SelectConfig(),
        lambda: TOKEN,
        mcp_url="nope://invalid.example/mcp",
    )
    with pytest.raises(McpError) as info:
        source.search()
    assert TOKEN not in str(info.value)
    assert issubclass(McpError, RemedyError)
