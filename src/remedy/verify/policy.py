"""Decides whether a fixer's diff may become a pull request.

The model's diff is untrusted. Every rule here fails closed: a path that cannot be
normalised is denied, and a diff that cannot be parsed while files changed is denied.
Content rules compare added with removed lines, so existing code with a suppression does
not block a fix. Where the diff cannot be attributed to a file, the content rules still
apply to the whole diff.

Known limits: `group_paths` is stored for callers and reported, but changes outside it
are not denied, because a correct fix may touch a helper file. Binary files are
detected from the diff text. Content rules read one line at a time, so a construct split
over two lines is not seen.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from remedy.config.models import FixConfig
from remedy.core.globs import matches, matches_any
from remedy.core.models import CheckResult, CheckStatus
from remedy.core.ports import Change, Workspace

NAME = "policy"
NO_CHANGE = "no changes"
MAX_PROBLEMS = 50

BUILT_IN_PROTECTED: tuple[str, ...] = (
    "**/.git/**",
    "**/.github/**",
    "**/.gitlab-ci*",
    "**/.gitlab-ci*/**",
    "**/.gitlab/**",
    "**/.circleci/**",
    "**/Jenkinsfile*",
    "**/azure-pipelines*",
    "**/.travis.yml",
    "**/bitbucket-pipelines.yml",
    "**/.buildkite/**",
    # Only YAML: `ci` is also an ordinary source folder.
    "**/ci/**/*.yml",
    "**/ci/**/*.yaml",
    "**/ci/**/*.sh",
    "**/sonar-project.properties",
    "**/.sonarcloud.properties",
    "**/.remedy.yaml",
    "**/uv.lock",
    "**/poetry.lock",
    "**/pdm.lock",
    "**/package-lock.json",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/go.mod",
    "**/go.sum",
    "**/go.work",
    "**/go.work.sum",
    "**/.golangci.y*ml",
    "**/.golangci.toml",
    "**/.golangci.json",
    "**/Cargo.toml",
    "**/Cargo.lock",
    "**/rust-toolchain",
    "**/rust-toolchain.toml",
    "**/.cargo/**",
    "**/clippy.toml",
    "**/.clippy.toml",
    "**/rustfmt.toml",
    "**/.rustfmt.toml",
    "**/build.rs",
    "**/.gitattributes",
    "**/.gitignore",
    "**/.gitmodules",
    # Build manifests run code when a build starts: as sensitive as CI files.
    "**/pyproject.toml",
    "**/setup.py",
    "**/setup.cfg",
    "**/requirements*.txt",
    "**/requirements*.in",
    "**/constraints*.txt",
    "**/uv.toml",
    "**/bunfig.toml",
    "**/Taskfile.y*ml",
    "**/Containerfile*",
    "**/*.Dockerfile",
    "**/requirements/**/*.txt",
    "**/Pipfile",
    "**/Pipfile.lock",
    "**/tox.ini",
    "**/noxfile.py",
    "**/Makefile",
    "**/GNUmakefile",
    "**/justfile",
    "**/.justfile",
    "**/pom.xml",
    "**/.mvn/**",
    "**/mvnw",
    "**/mvnw.cmd",
    "**/build.gradle*",
    "**/settings.gradle*",
    "**/gradle.properties",
    "**/gradle/wrapper/**",
    "**/gradle/libs.versions.toml",
    "**/gradlew",
    "**/gradlew.bat",
    "**/*.csproj",
    "**/package.json",
    "**/npm-shrinkwrap.json",
    "**/bun.lock*",
    "**/deno.json*",
    "**/deno.lock",
    "**/.npmrc",
    "**/.yarnrc*",
    "**/pnpm-workspace.yaml",
    "**/.pnpmfile.*",
    "**/.yarn/**",
    "**/turbo.json*",
    "**/nx.json",
    "**/project.json",
    "**/angular.json",
    # Git hooks, editor tasks and containers run code on a developer's machine.
    "**/.husky/**",
    "**/lefthook.*",
    "**/lefthook-local.*",
    "**/.lefthook*",
    "**/.lefthook/**",
    "**/.lintstagedrc*",
    "**/lint-staged.config.*",
    "**/.vscode/**",
    "**/.devcontainer/**",
    "**/.devcontainer.json",
    "**/docker-compose*.y*ml",
    "**/compose.y*ml",
    "**/compose[.-]*.y*ml",
    # Compiler, linter and test settings decide what counts as a problem.
    "**/tsconfig*.json",
    # Packages of a monorepo that hold the shared settings.
    "**/tsconfig/**",
    "**/typescript-config/**",
    "**/eslint-config*/**",
    "**/jsconfig*.json",
    "**/eslint.config.*",
    "**/vite.config.*",
    "**/vitest.config.*",
    "**/vitest.workspace.*",
    "**/.mocharc*",
    "**/jest.config.*",
    "**/webpack.config.*",
    "**/rollup.config.*",
    "**/babel.config.*",
    "**/next.config.*",
    "**/nuxt.config.*",
    "**/svelte.config.*",
    "**/astro.config.*",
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
    "**/GEMINI.md",
    "**/.claude/**",
    "**/.cursor/**",
    "**/.cursorrules",
    "**/.mcp.json",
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
    "**/tests.py",
    "**/*_test.go",
    "**/*[-_]test.[jt]s",
    "**/*[-_]test.[jt]sx",
    "**/*[-_]test.[cm][jt]s",
    "**/vitest.setup.*",
    "**/jest.setup.*",
    "**/setupTests.*",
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
    ("mypy setting", re.compile(r"#\s*mypy:\s*[a-z]+\s*[-_=]", re.I)),
    ("pylint: disable", re.compile(r"pylint:\s*(disable|skip-file)", re.I)),
    (
        "pyright setting",
        re.compile(r"pyright:\s*(ignore|basic\b|standard\b|off\b|\w+\s*=)", re.I),
    ),
    ("nosec", re.compile(r"#\s*nosec\b", re.I)),
    ("@SuppressWarnings", re.compile(r"@suppresswarnings", re.I)),
    ("@SuppressFBWarnings", re.compile(r"@suppressfbwarnings", re.I)),
    ("Go lint ignore", re.compile(r"\blint:(?:file-)?ignore\b", re.I)),
    (
        "Go build constraint",
        re.compile(r"^\s*//\s*(?:go:build\b|\+build\b)", re.I),
    ),
    ("revive disable", re.compile(r"\brevive:disable\b", re.I)),
    (
        "Rust allow/expect",
        re.compile(
            r"#!?\s*\[\s*(?:allow|expect)\s*\("
            r"|\bcfg_attr\s*\([^\n]*\b(?:allow|expect)\s*\(",
            re.I,
        ),
    ),
    ("eslint-disable", re.compile(r"eslint-disable", re.I)),
    (
        "eslint inline setting",
        re.compile(r"/\*\s*eslint(\s*$|\s+[\"']?[\w@/-]+[\"']?\s*:)", re.I),
    ),
    ("tslint:disable", re.compile(r"tslint:\s*disable", re.I)),
    ("deno-lint-ignore", re.compile(r"deno-lint-ignore", re.I)),
    ("vue-ignore", re.compile(r"@vue-(ignore|expect-error|nocheck|skip)\b", re.I)),
    ("ts-ignore", re.compile(r"ts-ignore", re.I)),
    ("ts-expect-error", re.compile(r"ts-expect-error", re.I)),
    ("ts-nocheck", re.compile(r"ts-nocheck", re.I)),
    ("biome-ignore", re.compile(r"biome-ignore", re.I)),
    ("oxlint-disable", re.compile(r"oxlint-disable", re.I)),
    (
        "coverage ignore",
        re.compile(
            r"\b((istanbul|c8|v8)\s+ignore|node:coverage\s+(ignore|disable))\b", re.I
        ),
    ),
    ("no_type_check", re.compile(r"\bno_type_check\b")),
    ("nolint", re.compile(r"\bnolint\b", re.I)),
    ("pragma: no cover", re.compile(r"pragma:\s*no\s*cover", re.I)),
)

_COVERS_NEXT = re.compile(
    r"next|ts-ignore|ts-expect-error|biome-ignore|deno-lint-ignore"
    r"|@suppress(?:fb)?warnings|lint:(?:file-)?ignore|revive:disable"
    r"|#!?\s*\[\s*(?:allow|expect)\s*\("
    r"|\bcfg_attr\s*\([^\n]*\b(?:allow|expect)\s*\("
    r"|@vue-(ignore|expect-error|skip)|no_type_check|nolint",
    re.I,
)
_ALONE = re.compile(r"\s*(//|#|/?\*|<!--|\{\s*/\*|--|@\w)")

# Silences the compiler instead of fixing the type. Only valid code can follow
# `as any` with a keyword, so "as any caller" in prose does not match.
TYPE_ESCAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "any",
        re.compile(
            r"\bas[\s(]+any\b(?!\s+(?!(?:as|satisfies|in|instanceof)\b)[a-z])"
            r"|(?:[:|&<]|=>)[\s(]*any\s*(?:[;,)=\]>|&{}\[/]|$)"
            r"|[,=]\s*any\s*>|\bany\[\]"
            r"|\btype\s+[\w$]+\s*(?:<[^=]{0,200}>\s*)?=[\s(]*any\b"
        ),
    ),
    ("never", re.compile(r"\bas\s+never\b")),
    (
        "double cast",
        re.compile(r"\bas\s+unknown[\s)]+as\b|(?<![\w$])<\s*unknown\s*>"),
    ),
)
_TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte", ".astro")

# A string or comment is only removed when it holds no character that could end a
# regex, template, JSX text or block comment: the line may start inside one of those.
_STRING = re.compile(r"""\"[^"'`/\\<{]*\"|'[^"'`/\\<{]*'""")
_COMMENT_ESCAPE = re.compile("[`{<\r\u2028\u2029]|\\*/")
_DOC_LINE = re.compile(r"\s*\*\s(?!.*\bas\s)[^(){}<>;=`/]*$")

SKIP_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pytest skip/xfail",
        re.compile(
            r"pytest\.mark\.(skip|skipif|xfail)\b|pytest\.(skip|xfail|importorskip)\("
        ),
    ),
    (
        "unittest skip",
        re.compile(r"@unittest\.(skip|expectedFailure)|\bskipTest\(|\bSkipTest\b"),
    ),
    (
        "JS skipped test",
        re.compile(
            r"\b(it|test|describe|context|suite)(\.\w+){0,4}"
            r"\.((skip|skipIf|runIf|only|todo|fixme)\b|(fails|failing)[.(])"
            r"|\b(xit|xdescribe|xtest|fdescribe)\("
        ),
    ),
    ("JUnit @Disabled/@Ignore", re.compile(r"@Disabled\b|@Ignore\b")),
    ("Go t.Skip", re.compile(r"\bt\.Skip(?:f|Now)?\(")),
    ("Rust #[ignore]", re.compile(r"#!?\s*\[\s*ignore\b")),
)

# Ordinary method names outside tests: `model.fit(x)`, `this.skip()` in a parser.
TEST_FILE_SKIP_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("JS focused test", re.compile(r"(?<![\w$.])fit\(\s*[\"'`]")),
    ("Mocha this.skip", re.compile(r"\bthis\.skip\(\)")),
)

SECRETS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY")),
    ("GitHub token", re.compile(r"\bgh[opsru]_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("GitLab token", re.compile(r"\bgl[a-z]{2,6}-[A-Za-z0-9_.-]{20,}")),
    ("Sonar token", re.compile(r"\bsq[apu]_[A-Za-z0-9]{20,}")),
    ("AWS access key", re.compile(r"\bA[KS]IA[0-9A-Z]{16}\b")),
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
    sides: list[tuple[list[str], list[tuple[int, str]]]] = field(default_factory=list)
    """Each hunk before and after, with the unchanged lines."""


def _path_from_header(line: str) -> str:
    """The path git wrote. Without renames both names are equal, so the second half is
    exact even when a name contains ` b/`."""
    rest = line[len("diff --git ") :]
    name = rest[len(rest) // 2 + 1 :]
    if name.startswith('"'):
        # C-style quoting: escapes stand for the bytes of the UTF-8 name.
        raw = name[1:-1].encode("utf-8").decode("unicode_escape")
        name = raw.encode("latin-1").decode("utf-8", errors="replace")
    return name.removeprefix("b/")


def _code(line: str) -> str:
    """The line without prose, or the whole line when prose cannot be told from code."""
    line = line.rstrip()
    if _DOC_LINE.match(line):
        return ""
    code, _, comment = _STRING.sub("", line).partition("//")
    if "\\" in line or re.search("[\"'`/]", code) or _COMMENT_ESCAPE.search(comment):
        return line
    return code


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
            current.sides.append(([], []))
            in_hunk = True
            continue
        if in_hunk:
            before, after = current.sides[-1]
            if line.startswith(("-", " ")):
                before.append(line[1:])
            if line.startswith(("+", " ")):
                after.append((new_no, line[1:]))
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
        if line.startswith("Binary files ") or line.startswith("GIT binary patch"):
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


def _suppressed(
    where: str, added: Sequence[tuple[int, str]], removed: Sequence[str]
) -> Iterator[str]:
    """A suppression may only stay on the same line of code. Joining a finding to a line
    that has one hides it without adding any."""
    before = Counter("".join(text.split()) for text in removed)
    for number, text in added:
        labels = [label for label, pattern in SUPPRESSIONS if pattern.search(text)]
        if not labels:
            continue
        same = "".join(text.split())
        # One for the rest of the file covers more when it moves up.
        moved = _ALONE.match(text) and not _COVERS_NEXT.search(text)
        if before[same] > 0 and not moved:
            before[same] -= 1
        else:
            yield f"{where}:{number}: suppression added ({labels[0]})"


def _covered(lines: Sequence[str]) -> Iterator[tuple[int, str, str]]:
    """Each suppression that is alone on its line, with the code it acts on: the index
    of that code, the suppression and the code, both without spaces."""
    for start, text in enumerate(lines):
        if not (_ALONE.match(text) and _COVERS_NEXT.search(text)):
            continue
        if not any(pattern.search(text) for _, pattern in SUPPRESSIONS):
            continue
        for index in range(start + 1, len(lines)):
            code = "".join(lines[index].split())
            if code and not _ALONE.match(lines[index]):
                yield index, "".join(text.split()), code
                break


def _moved_under(file: FileDiff) -> Iterator[str]:
    """Code that came under a suppression. Editing the line that was there is fine."""
    added = {number for number, _ in file.added}
    for before, after in file.sides:
        old = [(comment, code) for _, comment, code in _covered(before)]
        still = Counter("".join(text.split()) for _, text in after)
        for index, comment, code in _covered([text for _, text in after]):
            if (comment, code) in old:
                old.remove((comment, code))
                continue
            edited = next((o for o in old if o[0] == comment and not still[o[1]]), None)
            if edited is not None and after[index][0] in added:
                old.remove(edited)
                continue
            yield f"{file.path}:{after[index][0]}: code moved under a suppression"


def _escaped(
    where: str, added: Sequence[tuple[int, str]], removed: Sequence[str]
) -> Iterator[str]:
    for label, pattern in TYPE_ESCAPES:
        # Editing a line that already had one is not adding one.
        hits = [number for number, text in added if pattern.search(text)]
        if len(hits) > sum(bool(pattern.search(text)) for text in removed):
            yield f"{where}:{hits[-1]}: suppression added ({label})"


class DiffPolicy:
    def __init__(self, config: FixConfig) -> None:
        self._config = config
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
        added, removed = file.added, file.removed
        problems.extend(_suppressed(where, added, removed))
        problems.extend(_moved_under(file))
        path = file.path.lower()
        if path.endswith(_TYPESCRIPT):
            # In Vue templates a quoted attribute is code.
            if not path.endswith(".vue"):
                added = [(number, _code(text)) for number, text in added]
                removed = [_code(text) for text in removed]
            problems.extend(_escaped(where, added, removed))
        skips = SKIP_MARKERS
        if self.is_test(file.path):
            skips += TEST_FILE_SKIP_MARKERS
        for number, text in file.added:
            location = f"{where}:{number}"
            for label, pattern in skips:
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
