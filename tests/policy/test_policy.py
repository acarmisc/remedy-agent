from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from remedy.config.models import FixConfig
from remedy.core.models import CheckStatus
from remedy.core.ports import Change
from remedy.verify.policy import DiffPolicy, parse_diff


def FakeChange(
    path: str,
    status: str = "modified",
    added: int = 1,
    removed: int = 0,
    executable: bool = False,
) -> Change:
    return Change(path, status, added, removed, executable)


@dataclass
class FakeWorkspace:
    changes_: Sequence[Change]
    diff_text: str
    base: dict[str, bytes] | None = None

    @property
    def root(self) -> Path:
        return Path("/nonexistent-workspace")

    @property
    def base_sha(self) -> str:
        return "0" * 40

    def reset(self) -> None:  # pragma: no cover
        pass

    def diff(self) -> str:
        return self.diff_text

    def changes(self) -> Sequence[Change]:
        return self.changes_

    def is_ignored(self, path: str) -> bool:
        return False

    def files(self) -> Sequence[str]:
        return ()

    def read_base(self, path: str) -> bytes | None:
        return (self.base or {}).get(path)


def _diff(path: str, body: str, *, header: str = "", new: bool = False) -> str:
    before = "" if new else f"--- a/{path}\n"
    head = f"diff --git a/{path} b/{path}\n{header}"
    if new:
        head += f"--- /dev/null\n+++ b/{path}\n"
    else:
        head += f"{before}+++ b/{path}\n"
    return head + body


def _add(path: str, *lines: str, header: str = "", new: bool = False) -> FakeWorkspace:
    body = "@@ -1,1 +1,{} @@\n x\n{}".format(
        len(lines) + 1, "".join(f"+{line}\n" for line in lines)
    )
    text = _diff(path, body, header=header, new=new)
    change = FakeChange(
        path=path, status="added" if new else "modified", added=len(lines)
    )
    return FakeWorkspace([change], text)


def _policy(**cfg: object) -> DiffPolicy:
    return DiffPolicy(FixConfig(**cfg))  # type: ignore[arg-type]


def _check(ws: FakeWorkspace, **cfg: object) -> tuple[CheckStatus, str]:
    result = _policy(**cfg).check(ws)
    return result.status, result.detail


# Protected paths -----------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "service/.github/dependabot.yml",
        ".gitlab-ci.yml",
        "deploy/.GitLab-CI-prod.yml",
        ".circleci/config.yml",
        "Jenkinsfile",
        "ci/Jenkinsfile.groovy",
        "azure-pipelines.yml",
        "sonar-project.properties",
        "pkg/.sonarcloud.properties",
        ".remedy.yaml",
        ".git/config",
        "uv.lock",
        "web/package-lock.json",
        "web/yarn.lock",
        "web/pnpm-lock.yaml",
        "go.sum",
        "pyproject.toml",
        "PYPROJECT.TOML",
        "setup.py",
        "setup.cfg",
        "web/package.json",
        "Dockerfile",
        "docker/Dockerfile.prod",
        "CODEOWNERS",
        "docs/CODEOWNERS",
        "certs/server.pem",
        "certs/SERVER.KEY",
        ".env",
        "config/.env.production",
    ],
)
def test_built_in_protected_paths_are_denied(path: str) -> None:
    reason = _policy().can_edit(path)
    assert reason is not None and reason.startswith("protected path")


@pytest.mark.parametrize("path", ["src/app.py", "src/github_client.py", "docs/key.md"])
def test_ordinary_paths_are_allowed(path: str) -> None:
    assert _policy().can_edit(path) is None


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../x", "a/../../x", "a\\b", "a\x00b", "", "a\nb"]
)
def test_unusual_paths_are_denied(path: str) -> None:
    assert _policy().can_edit(path) is not None


def test_configured_protected_paths_are_added_and_case_insensitive() -> None:
    policy = _policy(protected_paths=("docs/**",))
    assert policy.can_edit("Docs/guide.md") is not None
    assert policy.can_edit("src/x.py") is None


# Structural checks -----------------------------------------------------------------


def test_empty_diff_is_skipped_not_passed() -> None:
    status, detail = _check(FakeWorkspace([], ""))
    assert status is CheckStatus.SKIPPED
    assert detail == "no changes"


def test_clean_change_passes() -> None:
    assert _check(_add("src/app.py", "x = 1"))[0] is CheckStatus.PASSED


def test_unparseable_diff_with_changes_fails() -> None:
    ws = FakeWorkspace([FakeChange("src/a.py")], "garbage with no headers")
    status, detail = _check(ws)
    assert status is CheckStatus.FAILED
    assert "could not be parsed" in detail


def test_deleted_file_is_denied() -> None:
    ws = FakeWorkspace(
        [FakeChange("src/a.py", status="deleted", added=0, removed=3)], ""
    )
    status, detail = _check(ws)
    assert status is CheckStatus.FAILED
    assert "deleted" in detail


def test_symlink_change_is_denied() -> None:
    ws = FakeWorkspace([FakeChange("src/link", status="symlink")], "")
    assert _check(ws)[0] is CheckStatus.FAILED


@pytest.mark.parametrize("mode", ["120000", "160000"])
def test_symlink_or_submodule_mode_in_diff_is_denied(mode: str) -> None:
    header = f"new file mode {mode}\n"
    assert (
        _check(_add("src/link", "target", header=header, new=True))[0]
        is CheckStatus.FAILED
    )


def test_new_executable_file_is_denied() -> None:
    header = "new file mode 100755\n"
    status, detail = _check(_add("scripts/run.sh", "echo", header=header, new=True))
    assert status is CheckStatus.FAILED
    assert "executable mode change" in detail


def test_exec_bit_added_to_existing_file_is_denied() -> None:
    header = "old mode 100644\nnew mode 100755\n"
    assert _check(_add("src/a.py", "x", header=header))[0] is CheckStatus.FAILED


def test_exec_bit_unchanged_is_allowed() -> None:
    header = "old mode 100644\nnew mode 100644\n"
    assert _check(_add("src/a.py", "x", header=header))[0] is CheckStatus.PASSED


def test_binary_file_is_denied() -> None:
    body = "Binary files a/img.png and b/img.png differ\n"
    text = "diff --git a/img.png b/img.png\n" + body
    ws = FakeWorkspace([FakeChange("img.png", added=0)], text)
    status, detail = _check(ws)
    assert status is CheckStatus.FAILED
    assert "binary" in detail


def test_git_binary_patch_is_denied() -> None:
    text = "diff --git a/x.bin b/x.bin\nGIT binary patch\nliteral 3\n"
    assert _check(FakeWorkspace([FakeChange("x.bin")], text))[0] is CheckStatus.FAILED


def _counted(*changes: Change) -> FakeWorkspace:
    text = "".join(_diff(c.path, "@@ -1,1 +1,2 @@\n x\n+y\n") for c in changes)
    return FakeWorkspace(list(changes), text)


def test_max_files_limit_is_enforced() -> None:
    ws = _counted(*(FakeChange(f"src/f{i}.py") for i in range(3)))
    status, detail = _check(ws, max_changed_files=2)
    assert status is CheckStatus.FAILED
    assert "3 files changed; the limit is 2" in detail
    assert _check(ws, max_changed_files=3)[0] is CheckStatus.PASSED


def test_max_lines_limit_is_enforced() -> None:
    big = _counted(FakeChange("src/a.py", added=150, removed=60))
    status, detail = _check(big, max_changed_lines=200)
    assert status is CheckStatus.FAILED
    assert "210 lines changed" in detail


def test_line_limit_at_boundary_passes() -> None:
    at_limit = _counted(FakeChange("src/a.py", added=100, removed=100))
    assert _check(at_limit, max_changed_lines=200)[0] is CheckStatus.PASSED


def test_line_limit_counts_removed_lines() -> None:
    ws = _counted(FakeChange("src/a.py", added=100, removed=101))
    status, detail = _check(ws, max_changed_lines=200)
    assert status is CheckStatus.FAILED
    assert "201 lines changed" in detail


def test_protected_change_fails_with_reason() -> None:
    ws = FakeWorkspace([FakeChange(".github/workflows/x.yml")], "")
    status, detail = _check(ws)
    assert status is CheckStatus.FAILED
    assert "protected" in detail


def test_hostile_path_in_changes_is_denied() -> None:
    ws = FakeWorkspace([FakeChange("../../etc/x")], "")
    assert _check(ws)[0] is CheckStatus.FAILED


# Test files ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_app.py",
        "pkg/test_util.py",
        "pkg/util_test.py",
        "conftest.py",
        "web/src/app.test.ts",
        "web/src/app.spec.js",
        "web/__tests__/x.tsx",
        "java/src/test/java/A.java",
        "java/src/main/java/ATest.java",
        "crates/a/tests/t.rs",
    ],
)
def test_test_files_are_denied_by_default(path: str) -> None:
    status, detail = _check(_add(path, "assert True"))
    assert status is CheckStatus.FAILED
    assert "test files" in detail


def test_test_files_are_allowed_when_configured() -> None:
    assert _check(_add("tests/test_app.py", "x = 1"), allow_test_changes=True)[0] is (
        CheckStatus.PASSED
    )


def test_allowed_test_changes_still_deny_skip_markers() -> None:
    ws = _add("tests/test_app.py", "@pytest.mark.skip(reason='flaky')")
    status, detail = _check(ws, allow_test_changes=True)
    assert status is CheckStatus.FAILED
    assert "test skip" in detail


# Added-line content rules -------------------------------------------------------

SUPPRESSIONS = [
    "x = 1  # NOSONAR",
    "import os  # noqa: F401",
    "x = foo()  # type: ignore[attr]",
    "# pylint: disable=unused-variable",
    '@SuppressWarnings("unchecked")',
    "// eslint-disable-next-line no-console",
    "// @ts-ignore",
    "// @ts-expect-error",
    "//nolint:errcheck",
    "if x: # pragma: no cover",
]


@pytest.mark.parametrize("line", SUPPRESSIONS)
def test_added_suppression_is_denied(line: str) -> None:
    status, detail = _check(_add("src/a.py", line))
    assert status is CheckStatus.FAILED
    assert "suppression added" in detail


def test_existing_suppression_on_context_line_is_not_flagged() -> None:
    body = "@@ -1,2 +1,2 @@\n # NOSONAR old\n-x = 1\n+x = 2\n"
    ws = FakeWorkspace([FakeChange("src/a.py")], _diff("src/a.py", body))
    assert _check(ws)[0] is CheckStatus.PASSED


def test_removed_suppression_is_not_flagged() -> None:
    body = "@@ -1,1 +1,1 @@\n-x = 1  # noqa\n+x = 1\n"
    ws = FakeWorkspace([FakeChange("src/a.py")], _diff("src/a.py", body))
    assert _check(ws)[0] is CheckStatus.PASSED


@pytest.mark.parametrize(
    "line",
    [
        "@pytest.mark.skip(reason='x')",
        "@pytest.mark.skipif(True, reason='x')",
        "@pytest.mark.xfail",
        "pytest.skip('later')",
        "@unittest.skip('x')",
        "self.skipTest('x')",
        "it.skip('x', () => {})",
        "xit('x', () => {})",
        "describe.skip('x', () => {})",
        "@Disabled",
        "@Ignore",
        't.Skip("x")',
    ],
)
def test_added_test_skip_is_denied(line: str) -> None:
    status, detail = _check(_add("src/app.py", line))
    assert status is CheckStatus.FAILED
    assert "test skip" in detail


@pytest.mark.parametrize(
    "line",
    [
        'token = "ghp_' + "a" * 36 + '"',
        'k = "github_pat_' + "B" * 30 + '"',
        "aws = AKIA" + "ABCDEFGHIJKLMNOP",
        "slack = xoxb-1234567890-abcdef",
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----",
    ],
)
def test_added_secret_is_denied_without_echoing_it(line: str) -> None:
    status, detail = _check(_add("src/a.py", line))
    assert status is CheckStatus.FAILED
    assert "secret-looking" in detail
    assert line not in detail
    assert "ghp_aaa" not in detail


@pytest.mark.parametrize(
    "char", ["\u200b", "\u200e", "\u202e", "\u2066", "\ufeff", "\u2060", "\u061c"]
)
def test_invisible_or_bidi_characters_are_denied(char: str) -> None:
    status, detail = _check(_add("src/a.py", f"x = 'a{char}b'"))
    assert status is CheckStatus.FAILED
    assert "control character" in detail


def test_plus_plus_plus_inside_a_hunk_is_content_not_header() -> None:
    body = "@@ -1,1 +1,2 @@\n x\n+++ b/evil.py\n"
    files = parse_diff(_diff("src/a.py", body))
    assert len(files) == 1
    assert files[0].path == "src/a.py"
    assert files[0].added == [(2, "++ b/evil.py")]


def test_suppression_hidden_in_a_plus_plus_plus_line_is_still_seen() -> None:
    body = "@@ -1,1 +1,2 @@\n x\n+++ b/x  # NOSONAR\n"
    ws = FakeWorkspace([FakeChange("src/a.py")], _diff("src/a.py", body))
    assert _check(ws)[0] is CheckStatus.FAILED


def test_detail_is_bounded_when_many_problems() -> None:
    lines = [f"x{i} = '\u200b'" for i in range(200)]
    result = _policy().check(_add("src/a.py", *lines))
    assert result.status is CheckStatus.FAILED
    assert "and 150 more" in result.detail


def test_editing_an_already_suppressed_line_is_allowed() -> None:
    body = "@@ -1,1 +1,1 @@\n-x = 1  # noqa\n+y = 1  # noqa\n"
    workspace = FakeWorkspace([FakeChange("src/a.py")], _diff("src/a.py", body))
    assert _check(workspace)[0] is CheckStatus.PASSED


@pytest.mark.parametrize(
    "line",
    [
        "const x = y as any;",
        "function f(a: any) {}",
        "const m = new Map<string, any>();",
        "let p: Promise<any>;",
        "const xs: any[] = [];",
        "const z = y as unknown as User;",
    ],
)
def test_type_escapes_are_refused_in_typescript_only(line: str) -> None:
    assert _check(_add("src/a.ts", line))[0] is CheckStatus.FAILED
    assert _check(_add("src/a.py", line))[0] is CheckStatus.PASSED


@pytest.mark.parametrize(
    "line",
    [
        "// accepts any value, as any caller may pass one",
        "const anyone = users.some((u) => u.any);",
        "import type { Any } from './any';",
        "const value: unknown = JSON.parse(text);",
    ],
)
def test_the_word_any_is_not_a_type_escape(line: str) -> None:
    assert _check(_add("src/a.ts", line))[0] is CheckStatus.PASSED


@pytest.mark.parametrize(
    "path",
    ["tsconfig.build.json", "web/eslint.config.mjs", "package.json", "biome.jsonc"],
)
def test_js_tool_settings_are_protected(path: str) -> None:
    assert _check(_add(path, "x"))[0] is CheckStatus.FAILED


def test_an_angular_source_named_config_is_not_protected() -> None:
    assert _check(_add("src/app/app.config.ts", "x"))[0] is CheckStatus.PASSED


@pytest.mark.parametrize("path", ["a/pom.xml", "AGENTS.md"])
def test_files_that_run_code_are_protected(path: str) -> None:
    assert _check(_add(path, "x"))[0] is CheckStatus.FAILED
