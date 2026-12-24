"""Decides whether a fixer's diff may become a pull request.

The model's diff is untrusted. Every rule here fails closed: a path that cannot be
normalised is denied, and a diff that cannot be parsed while files changed is denied.
Content rules compare added with removed lines, so existing code with a suppression does
not block a fix. Where the diff cannot be attributed to a file, the content rules still
apply to the whole diff.

Known limits: `group_paths` is stored for callers and reported, but changes outside it
are not denied, because a correct fix may touch a helper file. Binary files are
detected from the diff text.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from remedy.config.models import FixConfig
from remedy.core.models import CheckResult, CheckStatus
from remedy.core.ports import Change, Workspace
from remedy.verify.globs import matches, matches_any

NAME = "policy"
NO_CHANGE = "no changes"
MAX_PROBLEMS = 50

BUILT_IN_PROTECTED: tuple[str, ...] = (
    "**/.git/**",
    "**/.github/**",
    "**/.gitlab-ci*",
    "**/.circleci/**",
    "**/Jenkinsfile*",
    "**/azure-pipelines*",
    "**/sonar-project.properties",
    "**/.sonarcloud.properties",
    "**/.remedy.yaml",
    "**/uv.lock",
    "**/poetry.lock",
    "**/package-lock.json",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/go.sum",
    "**/.gitattributes",
    "**/.gitignore",
    "**/.gitmodules",
    # Build manifests run code when a build starts: as sensitive as CI files.
    "**/pyproject.toml",
    "**/setup.py",
    "**/setup.cfg",
    "**/requirements*.txt",
    "**/tox.ini",
    "**/noxfile.py",
    "**/Makefile",
    "**/pom.xml",
    "**/build.gradle*",
    "**/settings.gradle*",
    "**/*.csproj",
    "**/package.json",
    "**/npm-shrinkwrap.json",
    "**/bun.lock*",
    "**/deno.json*",
    "**/deno.lock",
    "**/.npmrc",
    "**/.yarnrc*",
    "**/pnpm-workspace.yaml",
    # Compiler, linter and test settings decide what counts as a problem.
    "**/tsconfig*.json",
    "**/jsconfig*.json",
    "**/eslint.config.*",
    "**/vite.config.*",
    "**/vitest.config.*",
    "**/jest.config.*",
    "**/webpack.config.*",
    "**/rollup.config.*",
    "**/babel.config.*",
    "**/next.config.*",
    "**/playwright.config.*",
    "**/cypress.config.*",
    "**/karma.config.*",
    "**/postcss.config.*",
    "**/tsup.config.*",
    "**/esbuild.config.*",
    "**/prettier.config.*",
    "**/commitlint.config.*",
    "**/.eslintrc*",
    "**/.eslintignore",
    "**/biome.json*",
    "**/.babelrc*",
    "**/ruff.toml",
    "**/.ruff.toml",
    "**/mypy.ini",
    "**/.mypy.ini",
    "**/pytest.ini",
    "**/.flake8",
    "**/.pylintrc",
    "**/.coveragerc",
    "**/.pre-commit-config.yaml",
    "**/Dockerfile*",
    "**/CODEOWNERS",
    # Instructions for other coding agents.
    "**/AGENTS.md",
    "**/CLAUDE.md",
    "**/*.pem",
    "**/*.key",
    "**/.env*",
)

TEST_PATTERNS: tuple[str, ...] = (
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    "**/*.test.*",
    "**/*.spec.*",
    "**/*.cy.*",
    "**/cypress/**",
    "**/e2e/**",
    "**/__mocks__/**",
    "**/*.snap",
    "**/*test.java",
    "**/*tests.java",
)

SUPPRESSIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("NOSONAR", re.compile(r"nosonar", re.I)),
    ("noqa", re.compile(r"\bnoqa\b", re.I)),
    ("type: ignore", re.compile(r"type:\s*ignore", re.I)),
    ("pylint: disable", re.compile(r"pylint:\s*disable", re.I)),
    ("pyright: ignore", re.compile(r"pyright:\s*ignore", re.I)),
    ("@SuppressWarnings", re.compile(r"@suppresswarnings", re.I)),
    ("eslint-disable", re.compile(r"eslint-disable", re.I)),
    ("ts-ignore", re.compile(r"ts-ignore", re.I)),
    ("ts-expect-error", re.compile(r"ts-expect-error", re.I)),
    ("ts-nocheck", re.compile(r"ts-nocheck", re.I)),
    ("biome-ignore", re.compile(r"biome-ignore", re.I)),
    ("oxlint-disable", re.compile(r"oxlint-disable", re.I)),
    ("coverage ignore", re.compile(r"\b(istanbul|c8|v8)\s+ignore\b", re.I)),
    ("no_type_check", re.compile(r"\bno_type_check\b")),
    ("nolint", re.compile(r"\bnolint\b", re.I)),
    ("pragma: no cover", re.compile(r"pragma:\s*no\s*cover", re.I)),
)

# Silences the compiler instead of fixing the type. `any` in prose does not match.
TYPE_ESCAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "any",
        re.compile(
            r"\bas\s+any\b(?!\s+[a-z])|<any>|,\s*any\s*>"
            r"|[:|&<]\s*any\s*[;,)=\]>|&{\[]"
        ),
    ),
    ("double cast", re.compile(r"\bas\s+unknown\s+as\b")),
)
_TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")

SKIP_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pytest skip/xfail",
        re.compile(r"pytest\.mark\.(skip|skipif|xfail)\b|pytest\.skip\("),
    ),
    ("unittest skip", re.compile(r"@unittest\.skip|\bskipTest\(")),
    (
        "JS skipped test",
        re.compile(
            r"\b(it|test|describe|context|suite)\.(skip|only|todo|fixme)\b|\bxit\(|\bxdescribe\(|\bxtest\("
        ),
    ),
    ("JUnit @Disabled/@Ignore", re.compile(r"@Disabled\b|@Ignore\b")),
    ("Go t.Skip", re.compile(r"\bt\.Skipf?\(")),
)

SECRETS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY")),
    ("GitHub token", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
)

INVISIBLE = re.compile(
    "[\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MODE = re.compile(r"^(old mode|new mode|new file mode|deleted file mode) (\d+)$")
_SYMLINK_OR_SUBMODULE = (0o120000, 0o160000)


@dataclass
class FileDiff:
    path: str
    binary: bool = False
    symlink: bool = False
    exec_change: bool = False
    hunks: list[tuple[int, int]] = field(default_factory=list)
    added: list[tuple[int, str]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def _path_from_header(line: str) -> str:
    rest = line[len("diff --git ") :]
    if " b/" in rest:
        return rest.rsplit(" b/", 1)[1].strip().strip('"')
    return rest.strip()


def parse_diff(text: str) -> list[FileDiff]:
    """Parse `git diff` output. Content lines are only read inside hunks, so a line such
    as `+++ b/x` inside a hunk is counted as an added line, not as a header."""
    files: list[FileDiff] = []
    current: FileDiff | None = None
    in_hunk = False
    old_no = new_no = 0
    old_modes: dict[str, int] = {}
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            current = FileDiff(path=_path_from_header(line))
            files.append(current)
            in_hunk = False
            old_modes = {}
            continue
        if current is None:
            continue
        if line.startswith("@@"):
            match = _HUNK.match(line)
            if match is None:
                current.binary = True
                continue
            old_no = int(match.group(1))
            new_no = int(match.group(3))
            current.hunks.append((old_no, int(match.group(2) or 1)))
            in_hunk = True
            continue
        if in_hunk:
            if line.startswith("+"):
                current.added.append((new_no, line[1:]))
                new_no += 1
            elif line.startswith("-"):
                current.removed.append(line[1:])
                old_no += 1
            elif line.startswith(" "):
                old_no += 1
                new_no += 1
            continue
        if line.startswith("+++ b/"):
            current.path = line[len("+++ b/") :].strip('"')
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            current.binary = True
        else:
            mode = _MODE.match(line)
            if mode is not None:
                _apply_mode(current, mode.group(1), int(mode.group(2), 8), old_modes)
    return files


def _apply_mode(
    file: FileDiff, kind: str, value: int, old_modes: dict[str, int]
) -> None:
    if (value & 0o170000) in _SYMLINK_OR_SUBMODULE:
        file.symlink = True
    if kind == "old mode":
        old_modes["old"] = value
        return
    if kind in ("new mode", "new file mode"):
        old = old_modes.get("old", 0)
        if (old & 0o111) != (value & 0o111):
            file.exec_change = True
    if kind == "deleted file mode":
        file.exec_change = file.exec_change or bool(value & 0o111)


def _normalise(path: str) -> str | None:
    if not path or "\x00" in path or "\\" in path or path.startswith("/"):
        return None
    if any(ord(ch) < 32 for ch in path):
        return None
    parts = [p for p in PurePosixPath(path).parts if p not in (".",)]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


class DiffPolicy:
    def __init__(self, config: FixConfig, group_paths: Iterable[str] = ()) -> None:
        self._config = config
        self.group_paths: tuple[str, ...] = tuple(group_paths)
        self._protected = tuple(
            p.lower() for p in (*BUILT_IN_PROTECTED, *config.protected_paths)
        )

    def can_edit(self, path: str) -> str | None:
        """None when the path may be edited, otherwise the reason it may not."""
        normal = _normalise(path)
        if normal is None:
            return f"invalid path: {path[:200]!r}"
        lowered = normal.lower()
        for pattern in self._protected:
            if matches(lowered, pattern):
                return f"protected path: {path}"
        return None

    def is_test(self, path: str) -> bool:
        return matches_any(path.lower(), (p.lower() for p in TEST_PATTERNS))

    def is_empty(self, workspace: Workspace) -> bool:
        return not tuple(workspace.changes())

    def check(self, workspace: Workspace) -> CheckResult:
        """PASSED when the diff may become a PR, FAILED with reasons otherwise. SKIPPED
        means no change; the caller maps it to StopReason.NO_CHANGE."""
        started = time.monotonic()
        changes = tuple(workspace.changes())
        if not changes:
            return CheckResult(name=NAME, status=CheckStatus.SKIPPED, detail=NO_CHANGE)
        problems = self._change_problems(changes)
        files = parse_diff(workspace.diff())
        if not files:
            problems.append("the diff could not be parsed; nothing is approved")
        for file in files:
            problems.extend(self._file_problems(file, workspace))
        elapsed = time.monotonic() - started
        if problems:
            shown = problems[:MAX_PROBLEMS]
            if len(problems) > MAX_PROBLEMS:
                shown.append(f"... and {len(problems) - MAX_PROBLEMS} more")
            return CheckResult(
                name=NAME,
                status=CheckStatus.FAILED,
                detail="\n".join(shown),
                duration_seconds=elapsed,
            )
        lines = sum(c.added + c.removed for c in changes)
        return CheckResult(
            name=NAME,
            status=CheckStatus.PASSED,
            detail=f"{len(changes)} files, {lines} changed lines",
            duration_seconds=elapsed,
        )

    def _change_problems(self, changes: Sequence[Change]) -> list[str]:
        cfg = self._config
        problems: list[str] = []
        if len(changes) > cfg.max_changed_files:
            problems.append(
                f"{len(changes)} files changed; the limit is {cfg.max_changed_files}"
            )
        lines = sum(c.added + c.removed for c in changes)
        if lines > cfg.max_changed_lines:
            problems.append(
                f"{lines} lines changed (added and removed); the limit is "
                f"{cfg.max_changed_lines}"
            )
        for change in changes:
            reason = self.can_edit(change.path)
            if reason is not None:
                problems.append(f"{change.path}: {reason}")
            if change.status == "deleted":
                problems.append(f"{change.path}: deleted files are not allowed")
            if change.status == "symlink":
                problems.append(f"{change.path}: link or submodule change")
            if not cfg.allow_test_changes and self.is_test(change.path):
                problems.append(f"{change.path}: test files may not change")
        return problems

    def _file_problems(self, file: FileDiff, workspace: Workspace) -> list[str]:
        where = file.path
        problems: list[str] = []
        if file.binary:
            problems.append(f"{where}: binary files are not allowed")
        if file.symlink:
            problems.append(f"{where}: link or submodule mode")
        if file.exec_change:
            problems.append(f"{where}: executable mode change")
        silencers = SUPPRESSIONS
        if file.path.endswith(_TYPESCRIPT):
            silencers += TYPE_ESCAPES
        for label, pattern in silencers:
            # Editing a line that already carried a suppression is not adding one.
            hits = [number for number, text in file.added if pattern.search(text)]
            if len(hits) > sum(bool(pattern.search(text)) for text in file.removed):
                problems.append(f"{where}:{hits[-1]}: suppression added ({label})")
        for number, text in file.added:
            location = f"{where}:{number}"
            for label, pattern in SKIP_MARKERS:
                if pattern.search(text):
                    problems.append(f"{location}: test skip added ({label})")
            for label, pattern in SECRETS:
                if pattern.search(text):
                    problems.append(f"{location}: secret-looking value added ({label})")
            if INVISIBLE.search(text):
                problems.append(
                    f"{location}: invisible or bidirectional control character"
                )
        return problems
