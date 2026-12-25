"""The tools the model can call, and the guard that watches every call.

Every tool is confined to the workspace root through `_fs.Root`. Repository text and
command output go back to the model inside untrusted wrappers. A refusal is raised as
`FsError`, whose message is short and written by this module.
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from strands import tool
from strands.hooks import (
    AfterToolCallEvent,
    BeforeToolCallEvent,
    HookProvider,
    HookRegistry,
)

from remedy.core.globs import matches as glob_matches
from remedy.core.ports import CommandRunner
from remedy.fixers._fs import FsError, Root, check_glob, validate_relpath
from remedy.fixers.untrusted import wrap_untrusted

TOOL_NAMES: Final = (
    "list_files",
    "search",
    "read_file",
    "edit_file",
    "create_file",
    "run_check",
    "decline",
)
MAX_READ_LINES: Final = 400
MAX_READ_CHARS: Final = 24_000
MAX_LIST_ENTRIES: Final = 300
MAX_SCAN_FILES: Final = 20_000
MAX_SEARCH_CHARS: Final = 12_000
MAX_EDIT_CHARS: Final = 20_000
MAX_CHECK_CHARS: Final = 6_000
MAX_REASON_CHARS: Final = 500
MAX_REGEX_CHARS: Final = 300
MAX_HINT_LINES: Final = 20_000
STUCK_REPEATS: Final = 3
STUCK_ERRORS: Final = 8
DEFAULT_CHECK_TIMEOUT: Final = 600.0
DEFAULT_SEARCH_TIMEOUT: Final = 3.0
_CONTROL: Final = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass
class ToolState:
    """Shared by the tools of one attempt. The stop event is set by `decline`, and by
    the guard when it sees a stuck loop."""

    root: Root
    runner: CommandRunner
    checks: Mapping[str, str]
    can_edit: Callable[[str], str | None]
    files: Callable[[], Iterable[str]]
    """What git tracks or would add. Installed packages would drown the search."""
    stop: threading.Event
    check_timeout: float = DEFAULT_CHECK_TIMEOUT
    search_timeout: float = DEFAULT_SEARCH_TIMEOUT
    search_python: str = sys.executable
    edits: int = 0
    edited: set[str] = field(default_factory=set)
    declined: str | None = None


def build_tools(state: ToolState) -> list[Any]:
    """The model's tools, in the order of TOOL_NAMES."""

    @tool
    def list_files(glob: str = "**/*") -> str:
        """List repository files whose path matches a glob.

        Symbolic links and `.git` are skipped.

        Args:
            glob: Glob relative to the repository root, for example "src/**/*.py".
        """
        pattern = check_glob(glob)
        found: list[str] = []
        cut = False
        for scanned, rel in enumerate(state.files(), start=1):
            if scanned > MAX_SCAN_FILES:
                cut = True
                break
            if glob_matches(rel, pattern):
                found.append(rel)
                if len(found) > MAX_LIST_ENTRIES:
                    break
        shown = found[:MAX_LIST_ENTRIES]
        body = "\n".join(shown) or "(no matches)"
        if len(found) > MAX_LIST_ENTRIES:
            body += f"\n[list cut at {MAX_LIST_ENTRIES} entries; use a narrower glob]"
        if cut:
            body += f"\n[only the first {MAX_SCAN_FILES} files were looked at]"
        return wrap_untrusted(body, source=f"list_files {glob}")

    @tool
    def search(regex: str, glob: str = "**/*") -> str:
        """Search file contents with a Python regular expression, one line at a time.

        Args:
            regex: Pattern matched against each line.
            glob: Files to search, relative to the repository root.
        """
        matches, truncated = _search(state, regex, glob)
        lines = [f"{path}:{number}: {text}" for path, number, text in matches]
        body = "\n".join(lines)
        if len(body) > MAX_SEARCH_CHARS:
            body = body[:MAX_SEARCH_CHARS] + "\n[output cut]"
        if truncated:
            body += "\n[more matches exist; narrow the glob or regex]"
        return wrap_untrusted(body or "(no matches)", source=f"search {regex}")

    @tool
    def read_file(path: str, start: int = 1, end: int = 0) -> str:
        """Read numbered lines of a text file, inclusive.

        Each read returns at most 400 lines.

        Args:
            path: File path relative to the repository root.
            start: First line to return, counted from 1.
            end: Last line to return; 0 means start plus 399.
        """
        text = state.root.read_text(path).text
        lines = text.split("\n")
        if text.endswith("\n"):
            lines.pop()
        total = len(lines)
        if not 1 <= start <= max(total, 1):
            raise FsError(f"start must be between 1 and {max(total, 1)}")
        last = end or start + MAX_READ_LINES - 1
        if last < start:
            raise FsError("end must not be before start")
        last = min(last, total, start + MAX_READ_LINES - 1)
        rendered: list[str] = []
        size = 0
        for number in range(start, last + 1):
            row = f"{number:6d}| {lines[number - 1]}"
            size += len(row) + 1
            if size > MAX_READ_CHARS:
                break
            rendered.append(row)
        shown_last = start + len(rendered) - 1
        header = f"[lines {start}-{shown_last} of {total}]"
        return wrap_untrusted(
            f"{header}\n" + "\n".join(rendered), source=f"file {path}"
        )

    @tool
    def edit_file(path: str, old: str, new: str, replace_all: bool = False) -> str:
        """Replace exact text in an existing file.

        `old` must match exactly once unless replace_all is true. Copy `old` from
        read_file output with its indentation, without the line-number prefix.

        Args:
            path: File path relative to the repository root.
            old: Exact text to replace. Must not be empty.
            new: Replacement text. An empty string deletes `old`.
            replace_all: Replace every occurrence instead of requiring exactly one.
        """
        rel = _editable(state, path)
        if not old:
            raise FsError("old must not be empty")
        if len(old) + len(new) > MAX_EDIT_CHARS:
            raise FsError(
                f"old and new together must be at most {MAX_EDIT_CHARS} characters"
            )
        file = state.root.read_text(rel)
        old_text = _normal(file.mixed, old)
        new_text = _normal(file.mixed, new)
        count = file.text.count(old_text)
        if count == 0:
            message = _no_match(rel, file.text, old_text)
            if file.mixed and "\n" in old:
                message += " This file mixes line endings: edit one line at a time."
            raise FsError(message)
        if count > 1 and not replace_all:
            raise FsError(
                f"old matches {count} times; add surrounding lines or set replace_all"
            )
        if replace_all:
            updated = file.text.replace(old_text, new_text)
        else:
            updated = file.text.replace(old_text, new_text, 1)
        if updated == file.text:
            raise FsError("the edit changes nothing")
        state.root.write_text(rel, file, updated)
        _record(state, rel)
        replaced = count if replace_all else 1
        return f"edited {rel}: {replaced} occurrence(s) replaced"

    @tool
    def create_file(path: str, content: str) -> str:
        """Create a new text file, failing if the file already exists.

        Missing parent directories are created.

        Args:
            path: New file path relative to the repository root.
            content: Full file content.
        """
        rel = _editable(state, path)
        state.root.create_text(rel, content)
        _record(state, rel)
        return f"created {rel}"

    @tool
    def run_check(name: str) -> str:
        """Run one named check from the task, for example build or test.

        Arguments cannot be passed.

        Args:
            name: The check name exactly as listed in the task.
        """
        command = state.checks.get(name)
        if command is None:
            available = ", ".join(sorted(state.checks)) or "none"
            raise FsError(f"unknown check {name!r}; available: {available}")
        result = state.runner.run(
            command, timeout=state.check_timeout, cancel=state.stop
        )
        output = result.output
        if len(output) > MAX_CHECK_CHARS:
            output = "[earlier output cut]\n" + output[-MAX_CHECK_CHARS:]
        status = "timed out" if result.timed_out else f"exit {result.exit_code}"
        body = f"{status} after {result.duration_seconds:.1f}s\n{output}"
        return wrap_untrusted(body, source=f"check {name}")

    @tool
    def decline(reason: str) -> str:
        """Stop without fixing.

        Use this when the right fix needs a design decision, the finding is a false
        positive, or any fix would change behaviour.

        Args:
            reason: One or two sentences with the concrete reason.
        """
        # A lone surrogate cannot be written to the result of the run.
        text = reason.encode("utf-8", "replace").decode("utf-8")
        cleaned = _CONTROL.sub(" ", text).strip()[:MAX_REASON_CHARS]
        state.declined = cleaned or "no reason given"
        state.stop.set()
        return "declined; stop now"

    return [list_files, search, read_file, edit_file, create_file, run_check, decline]


def _search(state: ToolState, regex: str, glob: str) -> tuple[list[list[Any]], bool]:
    if not 0 < len(regex) <= MAX_REGEX_CHARS:
        raise FsError(f"regex must be 1 to {MAX_REGEX_CHARS} characters")
    try:
        re.compile(regex)
    except re.error as exc:
        raise FsError(f"invalid regex: {exc}") from None
    check_glob(glob)
    request = json.dumps(
        {
            "root": str(state.root.path),
            "regex": regex,
            "glob": glob,
            "files": list(state.files()),
        }
    )
    try:
        done = subprocess.run(
            [state.search_python, "-I", "-m", "remedy.fixers._search_worker"],
            input=request.encode("utf-8"),
            capture_output=True,
            timeout=state.search_timeout,
            cwd="/",
            env={},
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise FsError(
            "search timed out; simplify the regex or narrow the glob"
        ) from None
    except OSError:
        raise FsError("search worker could not start") from None
    try:
        reply = json.loads(done.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        raise FsError("search worker returned unreadable output") from None
    if not isinstance(reply, dict) or not reply.get("ok"):
        raise FsError(f"search failed: {reply.get('error', 'unknown error')}")
    return list(reply["matches"]), bool(reply["truncated"])


def _editable(state: ToolState, path: str) -> str:
    rel = "/".join(validate_relpath(path))
    denial = state.can_edit(rel)
    if denial is not None:
        raise FsError(f"edit refused: {denial}")
    return rel


def _record(state: ToolState, rel: str) -> None:
    state.edits += 1
    state.edited.add(rel)


def _normal(mixed: bool, text: str) -> str:
    return text if mixed else text.replace("\r\n", "\n")


def _no_match(rel: str, text: str, old: str) -> str:
    # Cut: the comparison takes quadratic time.
    probe = next((line.strip() for line in old.split("\n") if line.strip()), "")[:200]
    lines = text.split("\n")[:MAX_HINT_LINES]
    message = f"old text not found in {rel}"
    if probe:
        best_score, best_line = 0.0, 0
        for number, line in enumerate(lines, start=1):
            score = difflib.SequenceMatcher(None, probe, line.strip()[:200]).ratio()
            if score > best_score:
                best_score, best_line = score, number
        if best_line and best_score >= 0.5:
            snippet = _CONTROL.sub(" ", lines[best_line - 1])[:200]
            message += f"; closest line {best_line}: " + wrap_untrusted(
                snippet, source=f"file {rel}"
            )
    return message + ". Copy old exactly from read_file, including indentation."


def _is_error(result: Any) -> bool:
    if isinstance(result, BaseException):
        return True
    return isinstance(result, dict) and result.get("status") == "error"


class ToolGuard(HookProvider):
    """Refuses tools outside the allowed set and trips on stuck loops.

    A stuck loop is the same call three times in a row, or eight failing calls in a
    row. Tripping sets the stop event, so the agent ends at its next checkpoint.
    """

    def __init__(self, allowed: frozenset[str], stop: threading.Event) -> None:
        self._allowed = allowed
        self._stop = stop
        self._last_key: str | None = None
        self._repeats = 0
        self._errors = 0
        self.refused = 0
        self.stuck: str | None = None

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self._before)
        registry.add_callback(AfterToolCallEvent, self._after)

    def _before(self, event: BeforeToolCallEvent) -> None:
        name = str(event.tool_use["name"])
        if name not in self._allowed or event.selected_tool is None:
            self.refused += 1
            event.cancel_tool = f"tool {name!r} is not available to this agent"
            return
        key = name + json.dumps(
            event.tool_use.get("input"), sort_keys=True, default=str
        )
        self._repeats = self._repeats + 1 if key == self._last_key else 1
        self._last_key = key
        if self._repeats >= STUCK_REPEATS:
            self._trip("the same tool call was repeated without progress")
            event.cancel_tool = "stopped: repeated call without progress"

    def _after(self, event: AfterToolCallEvent) -> None:
        failed = event.cancel_message is not None or _is_error(event.result)
        self._errors = self._errors + 1 if failed else 0
        if self._errors >= STUCK_ERRORS:
            self._trip(f"{STUCK_ERRORS} consecutive tool calls failed")

    def _trip(self, reason: str) -> None:
        if self.stuck is None:
            self.stuck = reason
        self._stop.set()
