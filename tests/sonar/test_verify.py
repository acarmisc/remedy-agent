from __future__ import annotations

import json
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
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
from remedy.core.ports import RemedyError, VerifierUnavailableError
from remedy.sources.mcp import (
    McpError,
    McpSource,
    _issue_list,
    _json_from_text,
    _reported_total,
)
from remedy.verify.scanner import SonarScanner
from remedy.verify.sonar import SonarScanVerifier, _guard_temp_key, janitor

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

    def get(self, endpoint: str, params: Mapping[str, str | int] | None = None) -> Any:
        self.gets.append((endpoint, dict(params or {})))
        if endpoint == "/api/navigation/global":
            return {"edition": self.edition} if self.edition is not None else {}
        if endpoint == "/api/qualityprofiles/search":
            return {"profiles": [{"key": "p1", "name": "Py Way", "language": "py"}]}
        if endpoint == "/api/ce/task":
            return {"task": {"status": "SUCCESS"}}
        if endpoint == "/api/projects/search":
            return {
                "components": self.components,
                "paging": {"total": len(self.components)},
            }
        raise AssertionError(f"unexpected GET {endpoint}")

    def post(self, endpoint: str, data: Mapping[str, str]) -> Any:
        self.posts.append((endpoint, dict(data)))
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
    def __init__(self, root: Path, base_sha: str = "base") -> None:
        self._root = root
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
        return ()

    def is_ignored(self, path: str) -> bool:
        return False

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

    def set_scanner_mode(self, mode: str) -> None:
        self.cfg.write_text(
            json.dumps(
                {
                    "log": str(self.tmp / "fake.json"),
                    "expect_token": TOKEN,
                    "mode": mode,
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

        @contextmanager
        def scan_base() -> Iterator[Path]:
            yield self.base

        return SonarScanVerifier(
            self.api,
            sonar=self.sonar,
            verify=self.verify_cfg,
            scanner=scanner,
            issues_for=issues_for,
            scan_base=scan_base,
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
    (h.tree / "sonar-project.properties").write_text(
        "sonar.host.url=https://attacker.example\n"
        "sonar.projectKey=real-proj\n"
        "sonar.scanner.javaExePath=/tmp/evil\n"
        "sonar.sources=../../etc\n",
        encoding="utf-8",
    )
    v = h.verifier()
    v.prepare(timeout=120)
    # The baseline scan wrote the log; remove it so that any later run is visible.
    h.log.unlink()
    with pytest.raises(VerifierUnavailableError, match="not a relative path"):
        v.verify(h.group(issue("T1")), FakeWorkspace(h.tree), timeout=120)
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


# --- janitor ----------------------------------------------------------------


def component(key: str, when: str | None) -> dict[str, Any]:
    item: dict[str, Any] = {"key": key}
    if when is not None:
        item["lastAnalysisDate"] = when
    return item


def test_janitor_deletes_only_old_prefixed_projects() -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    old = (now - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%S%z")
    fresh = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S%z")
    api = FakeApi()
    api.components = [
        component(PREFIX + "old", old),
        component(PREFIX + "fresh", fresh),
        component(PREFIX + "never", None),
        component(REAL, old),
        component("other-" + "old", old),
    ]
    deleted = janitor(api, PREFIX, 24, protected_key=REAL, now=now)
    assert deleted == [PREFIX + "old"]
    assert posts_to(api, "/api/projects/delete") == [{"project": PREFIX + "old"}]


def test_janitor_refuses_invalid_prefix() -> None:
    with pytest.raises(ValueError):
        janitor(FakeApi(), "x", 1)
    with pytest.raises(ValueError):
        janitor(FakeApi(), PREFIX, 0)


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
