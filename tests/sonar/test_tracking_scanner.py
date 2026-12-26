from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from remedy.config.models import SonarConfig
from remedy.core.models import Issue, Severity
from remedy.core.ports import RemedyError
from remedy.verify import scanner as scanner_module
from remedy.verify.scanner import (
    ScanError,
    ScanRequest,
    SonarScanner,
    allowed_repo_properties,
    await_task,
    build_properties,
    escape_property,
    parse_properties,
    read_repo_properties,
    render_properties,
)
from remedy.verify.tracking import compare_detailed

FAKE = Path(__file__).with_name("fake_scanner.py")
TOKEN = "tok-SCAN-987654"


def issue(
    key: str,
    *,
    rule: str = "r:A",
    path: str = "a.py",
    line: int | None = 10,
    hash_: str = "h1",
    message: str = "msg",
) -> Issue:
    return Issue(
        key=key,
        rule=rule,
        severity=Severity.HIGH,
        message=message,
        path=path,
        line=line,
        line_hash=hash_,
    )


def compare(
    target: Sequence[Issue], before: Sequence[Issue], after: Sequence[Issue]
) -> tuple[tuple[Issue, ...], tuple[Issue, ...], tuple[Issue, ...]]:
    r = compare_detailed(target, before, after)
    return r.resolved, r.remaining, r.introduced


# --- tracking ----------------------------------------------------------------


def test_fixed_issue_is_resolved() -> None:
    target = [issue("T1")]
    before = [issue("B1")]
    resolved, remaining, introduced = compare(target, before, [])
    assert [i.key for i in resolved] == ["T1"]
    assert remaining == () and introduced == ()


def test_unchanged_issue_remains() -> None:
    resolved, remaining, introduced = compare(
        [issue("T1")], [issue("B1")], [issue("A1")]
    )
    assert resolved == ()
    assert [i.key for i in remaining] == ["T1"]
    assert introduced == ()


def test_moved_line_is_not_introduced() -> None:
    before = [issue("B1", line=10, hash_="same")]
    after = [issue("A1", line=42, hash_="same")]
    _, remaining, introduced = compare(
        [issue("T1", line=10, hash_="same")], before, after
    )
    assert [i.key for i in remaining] == ["T1"]
    assert introduced == ()


def test_identical_issues_are_one_to_one() -> None:
    twins = [issue("B1", line=5), issue("B2", line=5)]
    targets = [issue("T1", line=5), issue("T2", line=5)]
    after = [issue("A1", line=5)]  # one of the two was fixed
    resolved, remaining, introduced = compare(targets, twins, after)
    assert len(resolved) == 1 and len(remaining) == 1
    assert introduced == ()


def test_new_duplicate_is_introduced() -> None:
    before = [issue("B1", line=5)]
    after = [issue("A1", line=5), issue("A2", line=9)]
    _, _, introduced = compare([], before, after)
    assert [i.key for i in introduced] == ["A2"]


def test_target_missing_from_baseline_is_unprovable_and_remaining() -> None:
    result = compare_detailed([issue("T1", message="other")], [issue("B1")], [])
    assert [i.key for i in result.remaining] == ["T1"]
    assert result.resolved == ()
    assert (
        result.unprovable
        and result.unprovable[0][1] == "not found in the baseline scan"
    )


def test_each_before_issue_is_used_once_across_targets() -> None:
    before = [issue("B1", line=5)]
    targets = [issue("T1", line=5), issue("T2", line=5)]
    result = compare_detailed(targets, before, [issue("A1", line=5)])
    # T1 owns the only baseline twin, which still exists. T2 has no counterpart.
    assert [i.key for i in result.remaining] == ["T1", "T2"]
    assert [i.key for i, _ in result.unprovable] == ["T2"]


# --- properties -------------------------------------------------------------


def test_a_doubt_between_two_issues_is_not_a_fix() -> None:
    ours = issue("T", line=40, hash_="t")
    other = issue("O", line=10, hash_="o")
    left = issue("N", line=70, hash_="n")
    for before in ([ours, other], [other, ours]):
        assert compare_detailed([ours], before, [left]).remaining == (ours,)


def test_parse_handles_comments_separators_and_continuations() -> None:
    text = (
        "# comment\n"
        "! also comment\n"
        "sonar.sources = src,\\\n"
        "     lib\n"
        "sonar.projectKey:spaced\n"
        "sonar.a=tab\\there\\u00e9\n"
        "sonar.b\\=odd=value\n"
    )
    props = parse_properties(text)
    assert props["sonar.sources"] == "src,lib"
    assert props["sonar.projectKey"] == "spaced"
    assert props["sonar.a"] == "tab\there\u00e9"
    assert props["sonar.b=odd"] == "value"


def test_escaped_values_round_trip_through_the_writer() -> None:
    value = 'line\nbreak\\ "quote" = #hash é 🙂 trailing '
    rendered = render_properties({"sonar.x": value})
    assert rendered.isascii()
    assert parse_properties(rendered)["sonar.x"] == value
    assert parse_properties(render_properties({"a b=c": "v"}))["a b=c"] == "v"


def test_malicious_repo_keys_never_reach_the_scanner() -> None:
    repo = parse_properties(
        "sonar.host.url=https://attacker.example\n"
        "sonar.scanner.javaExePath=/tmp/evil\n"
        "sonar.projectKey=real-project\n"
        "sonar.projectBaseDir=/\n"
        "sonar.working.directory=/etc\n"
        "sonar.rust.clippy.enabled=true\n"
        "sonar.sources=src\n"
    )
    kept = allowed_repo_properties(repo)
    assert kept == {"sonar.sources": "src"}


@pytest.mark.parametrize(
    "value",
    ["/etc", "..", "src/../../etc", "C:\\x", "\\\\share", "ok,/abs"],
)
def test_path_values_must_be_relative_without_dotdot(value: str) -> None:
    with pytest.raises(ScanError):
        allowed_repo_properties({"sonar.sources": value})


def test_coverage_and_ignore_keys_are_checked_too() -> None:
    with pytest.raises(ScanError):
        allowed_repo_properties({"sonar.coverage.exclusions": "/x"})
    with pytest.raises(ScanError):
        allowed_repo_properties(
            {"sonar.issue.ignore.multicriteria.e1.resourceKey": "../x"}
        )
    ok = allowed_repo_properties(
        {"sonar.issue.ignore.multicriteria.e1.ruleKey": "py:S1"}
    )
    assert ok == {"sonar.issue.ignore.multicriteria.e1.ruleKey": "py:S1"}


def test_line_continuation_cannot_smuggle_a_key() -> None:
    repo = parse_properties("sonar.sources=src\\\nsonar.host.url=https://evil\n")
    assert "sonar.host.url" not in repo
    assert repo == {"sonar.sources": "srcsonar.host.url=https://evil"}
    assert allowed_repo_properties(repo) == {
        "sonar.sources": "srcsonar.host.url=https://evil"
    }


def test_mission_may_not_override_mandatory_keys(tmp_path: Path) -> None:
    for key in ("sonar.projectKey", "sonar.host.url", "sonar.scanner.javaExePath"):
        request = ScanRequest(
            project_key="tmp-remedy-x",
            base_dir=tmp_path,
            repo_properties={},
            host_url="https://sonar.example.test",
            mission_properties={key: "evil"},
        )
        with pytest.raises(ScanError):
            build_properties(
                {}, request, work_dir=tmp_path, metadata_path=tmp_path / "m"
            )


def test_mandatory_keys_win_over_everything(tmp_path: Path) -> None:
    request = ScanRequest(
        project_key="tmp-remedy-x",
        base_dir=tmp_path,
        repo_properties={},
        host_url="https://sonar.example.test",
        branch="remedy-verify-1",
        mission_properties={"sonar.exclusions": "**/gen/**"},
    )
    props = build_properties(
        {"sonar.sources": "src", "sonar.exclusions": "x"},
        request,
        work_dir=tmp_path / "w",
        metadata_path=tmp_path / "m",
    )
    assert props["sonar.projectKey"] == "tmp-remedy-x"
    assert props["sonar.scm.disabled"] == "true"
    assert props["sonar.rust.clippy.enabled"] == "false"
    assert props["sonar.rust.clippy.enable"] == "false"
    assert props["sonar.qualitygate.wait"] == "false"
    assert props["sonar.branch.name"] == "remedy-verify-1"
    assert props["sonar.exclusions"] == "**/gen/**"
    assert props["sonar.sources"] == "src"


def test_symlinked_properties_file_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "secret.txt"
    target.write_text("sonar.host.url=x\n", encoding="utf-8")
    (tmp_path / "base").mkdir()
    os.symlink(target, tmp_path / "base" / "sonar-project.properties")
    with pytest.raises(ScanError):
        read_repo_properties(tmp_path / "base")


def test_missing_properties_file_is_empty(tmp_path: Path) -> None:
    assert read_repo_properties(tmp_path) == {}


def test_escape_property_uses_unicode_escapes_for_non_ascii() -> None:
    assert escape_property("é", is_key=False) == "\\u00e9"
    assert escape_property("🙂", is_key=False) == "\\ud83d\\ude42"


# --- scanner process --------------------------------------------------------


def make_scanner(tmp_path: Path, **config: object) -> SonarScanner:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    cfg = tmp_path / "fake-config.json"
    cfg.write_text(
        json.dumps(
            {"log": str(tmp_path / "fake.json"), "expect_token": TOKEN, **config}
        ),
        encoding="utf-8",
    )
    return SonarScanner(
        [sys.executable, str(FAKE), str(cfg)],
        work_root=work,
        token_provider=lambda: TOKEN,
    )


def request_for(base: Path) -> ScanRequest:
    return ScanRequest(
        project_key="tmp-remedy-run1",
        base_dir=base,
        repo_properties=read_repo_properties(base),
        host_url="https://sonar.example.test",
        mission_properties={"sonar.javascript.lcov.reportPaths": "cov.info"},
    )


@pytest.fixture
def scan_env(tmp_path: Path) -> Path:
    return tmp_path / "fake.json"


def test_scan_returns_task_id_and_keeps_token_out_of_argv(
    tmp_path: Path, scan_env: Path
) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    scan = make_scanner(tmp_path).scan(request_for(base), timeout=60)
    assert scan.task_id == "task-1" and scan.unparsed == frozenset()
    log = json.loads(scan_env.read_text(encoding="utf-8"))
    assert TOKEN not in " ".join(log["argv"])
    assert log["env_token_matches"] is True
    assert log["props"]["sonar.projectKey"] == "tmp-remedy-run1"
    assert log["props"]["sonar.host.url"] == "https://sonar.example.test"
    assert log["props"]["sonar.scm.disabled"] == "true"
    assert log["props"]["sonar.javascript.lcov.reportPaths"] == "cov.info"
    assert Path(log["cwd"]).is_relative_to(tmp_path / "work")
    assert not any(
        p.name.startswith("remedy-scan-") for p in (tmp_path / "work").iterdir()
    )


def test_scanner_path_cannot_reach_cargo(
    tmp_path: Path, scan_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    cargo_bin = tmp_path / "cargo-bin"
    cargo_bin.mkdir()
    (cargo_bin / "cargo").touch()
    keep_bin = tmp_path / "keep-bin"
    keep_bin.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join((str(cargo_bin), str(keep_bin))))
    make_scanner(tmp_path).scan(request_for(base), timeout=60)
    log = json.loads(scan_env.read_text(encoding="utf-8"))
    assert log["env_path"] == str(keep_bin)


def test_scanner_path_keeps_node_when_rust_bin_is_separate(
    tmp_path: Path, scan_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    # Mirrors the image layout: /opt/rust/bin holds cargo, /usr/local/bin holds node.
    rust_bin = tmp_path / "opt" / "rust" / "bin"
    node_bin = tmp_path / "usr" / "local" / "bin"
    rust_bin.mkdir(parents=True)
    node_bin.mkdir(parents=True)
    (rust_bin / "cargo").touch()
    (rust_bin / "rustc").touch()
    (node_bin / "node").touch()
    monkeypatch.setenv("PATH", os.pathsep.join((str(rust_bin), str(node_bin))))
    make_scanner(tmp_path).scan(request_for(base), timeout=60)
    log = json.loads(scan_env.read_text(encoding="utf-8"))
    assert log["env_path"] == str(node_bin)
    assert str(rust_bin) not in log["env_path"]


def test_a_log_that_can_not_be_checked_for_parse_errors_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    monkeypatch.setattr(scanner_module, "MAX_OUTPUT_BYTES", 50)
    scanner = make_scanner(tmp_path, mode="unparsed", log_line="INFO " + "x" * 60)
    with pytest.raises(ScanError, match="too much"):
        scanner.scan(request_for(base), timeout=60)
    quiet = ScanRequest(
        project_key="tmp-remedy-run1",
        base_dir=base,
        repo_properties=read_repo_properties(base),
        host_url="https://sonar.example.test",
        mission_properties={"sonar.log.level": "ERROR"},
    )
    with pytest.raises(ScanError, match="not allowed"):
        make_scanner(tmp_path).scan(quiet, timeout=60)


def test_nonzero_exit_is_redacted(tmp_path: Path, scan_env: Path) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    with pytest.raises(ScanError) as info:
        make_scanner(tmp_path, mode="fail").scan(request_for(base), timeout=60)
    assert TOKEN not in str(info.value)
    assert "[redacted]" in str(info.value)


def test_timeout_kills_the_process_group(tmp_path: Path, scan_env: Path) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    with pytest.raises(ScanError, match="timed out"):
        make_scanner(tmp_path, mode="sleep").scan(request_for(base), timeout=1)


def test_metadata_with_a_bad_task_id_is_refused(tmp_path: Path, scan_env: Path) -> None:
    base = tmp_path / "tree"
    base.mkdir()
    with pytest.raises(ScanError, match="task id"):
        make_scanner(tmp_path, task="bad id!").scan(request_for(base), timeout=60)


class FakeTasks:
    def __init__(self, statuses: list[str]) -> None:
        self.statuses = statuses

    def get(self, endpoint: str, params: object = None) -> dict[str, object]:
        return {"task": {"status": self.statuses.pop(0)}}

    def post(self, endpoint: str, data: object) -> object:
        raise AssertionError("not used")


def test_await_task_polls_until_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner_module, "_sleep", lambda _s: None)
    await_task(FakeTasks(["PENDING", "IN_PROGRESS", "SUCCESS"]), "t", timeout=60)


@pytest.mark.parametrize("status", ["FAILED", "CANCELED", "WHATEVER"])
def test_await_task_fails_closed(status: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner_module, "_sleep", lambda _s: None)
    with pytest.raises(ScanError):
        await_task(FakeTasks([status]), "t", timeout=60)


def test_sonar_config_import_still_valid() -> None:
    # The verifier relies on this shape for path prefixes and project keys.
    assert SonarConfig(url="https://s.example", project="p").path_prefix == ""


def test_remedy_error_is_the_base() -> None:
    assert issubclass(ScanError, RemedyError)
