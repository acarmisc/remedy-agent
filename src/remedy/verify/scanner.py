"""Runs sonar-scanner on a tree the agent does not trust.

The scanner process holds the scan token, so the workspace must not steer it. The
repository's sonar-project.properties is read here, and only an allow-list of data
keys is copied into a properties file that this module writes into a private
directory. The scanner is told to read that file and nothing else. Mandatory keys
are written last, and no mission property may override them.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from remedy.core.ports import RemedyError

log = logging.getLogger(__name__)

MAX_PROPERTIES_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_UNPARSED_CHARS = 300
# How the Python, Java, JavaScript, PHP, Kotlin, Go, XML and IaC analyzers say it.
_UNPARSED = re.compile(
    r"\b(?:unable to|failed to|cannot|could not) (?:parse|analy[sz]e)\b.*",
    re.IGNORECASE,
)
TASK_POLL_SECONDS = 2.0
_ENV_PASSTHROUGH = (
    "PATH",
    "LANG",
    "LC_ALL",
    "JAVA_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SONAR_SCANNER_JAVA_OPTS",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)

_sleep: Callable[[float], None] = time.sleep


class ScanError(RemedyError):
    """A scan did not complete. Never carries the token."""


class SonarApi(Protocol):
    """The subset of the SonarQube client that the verifier uses."""

    def get(
        self, endpoint: str, params: Mapping[str, str | int] | None = None
    ) -> Any: ...

    def post(self, endpoint: str, data: Mapping[str, str]) -> Any: ...


# --- properties -------------------------------------------------------------

_PATH_KEYS = frozenset(
    {
        "sonar.sources",
        "sonar.tests",
        "sonar.inclusions",
        "sonar.exclusions",
        "sonar.test.inclusions",
        "sonar.test.exclusions",
        "sonar.cpd.exclusions",
        "sonar.typescript.tsconfigPath",
        "sonar.typescript.tsconfigPaths",
        "sonar.java.binaries",
        "sonar.java.libraries",
    }
)
_PATH_KEY_PATTERNS = (re.compile(r"sonar\.coverage\.[A-Za-z0-9_.-]*exclusions"),)
_SCALAR_KEYS = frozenset(
    {"sonar.sourceEncoding", "sonar.python.version", "sonar.java.source"}
)
_IGNORE_PREFIX = "sonar.issue.ignore."
_SCALAR_RE = re.compile(r"[A-Za-z0-9_.,\- ]{1,200}")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

MANDATORY_KEYS = frozenset(
    {
        "sonar.host.url",
        "sonar.projectKey",
        "sonar.projectBaseDir",
        "sonar.scm.disabled",
        "sonar.working.directory",
        "sonar.scanner.metadataFilePath",
        # Sonar documents both spellings, depending on the version. Clippy runs build
        # scripts of the repository, and here they would sit next to the scan token.
        "sonar.rust.clippy.enable",
        "sonar.rust.clippy.enabled",
        "sonar.qualitygate.wait",
        "sonar.branch.name",
        # A higher level would hide the files that Sonar could not parse.
        "sonar.log.level",
        "project.settings",
    }
)
_MISSION_FORBIDDEN_PREFIXES = (
    "sonar.host.",
    "sonar.login",
    "sonar.password",
    "sonar.token",
    "sonar.scanner.",
)
_MISSION_KEY_RE = re.compile(r"sonar\.[A-Za-z0-9_.-]+")


def parse_properties(text: str) -> dict[str, str]:
    """Java .properties syntax: comments, continuation lines, escapes, and the
    `=`, `:` or whitespace separators. A later duplicate wins, as in Java."""
    result: dict[str, str] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].lstrip(" \t\f")
        i += 1
        if not line or line[0] in "#!":
            continue
        while _ends_with_continuation(line):
            if i >= len(lines):
                line = line[:-1]
                break
            line = line[:-1] + lines[i].lstrip(" \t\f")
            i += 1
        raw_key, raw_value = _split_pair(line)
        result[_unescape(raw_key)] = _unescape(raw_value)
    return result


def _ends_with_continuation(line: str) -> bool:
    trailing = len(line) - len(line.rstrip("\\"))
    return trailing % 2 == 1


def _split_pair(line: str) -> tuple[str, str]:
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch in "=: \t\f":
            break
        i += 1
    key = line[:i]
    rest = line[i:].lstrip(" \t\f")
    if rest[:1] in ("=", ":"):
        rest = rest[1:].lstrip(" \t\f")
    return key, rest


def _unescape(text: str) -> str:
    # \uXXXX escapes are UTF-16 code units: rejoin surrogate pairs.
    decoded = _unescape_units(text)
    return decoded.encode("utf-16-le", "surrogatepass").decode(
        "utf-16-le", "surrogatepass"
    )


def _unescape_units(text: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch != "\\" or i + 1 >= len(text):
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt == "u" and i + 6 <= len(text) and _is_hex(text[i + 2 : i + 6]):
            out.append(chr(int(text[i + 2 : i + 6], 16)))
            i += 6
            continue
        out.append({"t": "\t", "n": "\n", "r": "\r", "f": "\f"}.get(nxt, nxt))
        i += 2
    return "".join(out)


def _is_hex(text: str) -> bool:
    return all(c in "0123456789abcdefABCDEF" for c in text)


def escape_property(text: str, *, is_key: bool) -> str:
    """Escapes so that any Java reader, Latin-1 or Reader based, reads the same text."""
    out: list[str] = []
    for index, ch in enumerate(text):
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\f":
            out.append("\\f")
        elif ch == " " and (is_key or index == 0):
            out.append("\\ ")
        elif is_key and ch in "=:#!":
            out.append("\\" + ch)
        elif 0x20 <= ord(ch) < 0x7F:
            out.append(ch)
        else:
            units = ch.encode("utf-16-be", errors="surrogatepass")
            for k in range(0, len(units), 2):
                out.append(f"\\u{int.from_bytes(units[k : k + 2], 'big'):04x}")
    return "".join(out)


def render_properties(entries: Mapping[str, str]) -> str:
    return "".join(
        f"{escape_property(k, is_key=True)}={escape_property(v, is_key=False)}\n"
        for k, v in entries.items()
    )


def _check_relative_paths(key: str, value: str) -> None:
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        if (
            item.startswith(("/", "\\"))
            or _DRIVE_RE.match(item)
            or ".." in item
            or "\\" in item
            or "\x00" in item
        ):
            raise ScanError(f"repository property {key} is not a relative path")


def _is_data_key(key: str) -> bool:
    return (
        key in _PATH_KEYS
        or key in _SCALAR_KEYS
        or key.startswith(_IGNORE_PREFIX)
        or any(p.fullmatch(key) for p in _PATH_KEY_PATTERNS)
    )


def ignored_repo_properties(repo: Mapping[str, str]) -> list[str]:
    """Keys that change what is scanned, but not here. The caller tells the operator."""
    own = {"sonar.projectKey", "sonar.projectName", "sonar.projectVersion"}
    known = {*own, *MANDATORY_KEYS}
    # Coverage and test reports do not change the issues.
    return sorted(
        k
        for k in repo
        if not _is_data_key(k) and k not in known and "report" not in k.lower()
    )


def allowed_repo_properties(repo: Mapping[str, str]) -> dict[str, str]:
    """The data keys of the repository file that may reach the scanner. Any value
    that would point outside the project is an error, not a silent drop."""
    kept: dict[str, str] = {}
    for key, value in repo.items():
        if not _is_data_key(key):
            continue
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ScanError(f"repository property {key} is not valid text") from None
        if key in _SCALAR_KEYS:
            if not _SCALAR_RE.fullmatch(value):
                raise ScanError(f"repository property {key} has an invalid value")
        elif (
            key in _PATH_KEYS
            or key.endswith(".resourceKey")
            or any(p.fullmatch(key) for p in _PATH_KEY_PATTERNS)
        ):
            _check_relative_paths(key, value)
        kept[key] = value
    return kept


def read_repo_properties(base_dir: Path) -> dict[str, str]:
    """Reads base_dir/sonar-project.properties. A symlink or non-file is refused."""
    path = base_dir / "sonar-project.properties"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return {}
    except OSError:
        raise ScanError(
            "repository sonar-project.properties cannot be opened safely"
        ) from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ScanError("repository sonar-project.properties is not a regular file")
        data = handle.read(MAX_PROPERTIES_BYTES + 1)
    if len(data) > MAX_PROPERTIES_BYTES:
        raise ScanError("repository sonar-project.properties is too large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ScanError("repository sonar-project.properties is not UTF-8") from None
    return parse_properties(text)


@dataclass(frozen=True)
class Scan:
    task_id: str
    unparsed: frozenset[str]
    """What the log says about files that an analyzer gave up on. Sonar reports no
    issues for them, which must not look like issues that were fixed."""


@dataclass(frozen=True)
class ScanRequest:
    project_key: str
    base_dir: Path
    host_url: str
    repo_properties: Mapping[str, str]
    """Read once from the untouched base: code under test can write a new file that git
    ignores, and exclude from the scan what it should find."""
    branch: str | None = None
    mission_properties: Mapping[str, str] = field(default_factory=dict)


def build_properties(
    repo: Mapping[str, str],
    request: ScanRequest,
    *,
    work_dir: Path,
    metadata_path: Path,
) -> dict[str, str]:
    for key in request.mission_properties:
        if (
            not _MISSION_KEY_RE.fullmatch(key)
            or key in MANDATORY_KEYS
            or key.startswith(_MISSION_FORBIDDEN_PREFIXES)
        ):
            raise ScanError(f"mission scanner property {key!r} is not allowed")
    entries: dict[str, str] = allowed_repo_properties(repo)
    entries.update(request.mission_properties)
    entries.update(
        {
            "sonar.host.url": request.host_url,
            "sonar.projectKey": request.project_key,
            "sonar.projectBaseDir": str(request.base_dir),
            "sonar.scm.disabled": "true",
            "sonar.working.directory": str(work_dir),
            "sonar.scanner.metadataFilePath": str(metadata_path),
            "sonar.rust.clippy.enable": "false",
            "sonar.rust.clippy.enabled": "false",
            "sonar.qualitygate.wait": "false",
        }
    )
    if request.branch:
        entries["sonar.branch.name"] = request.branch
    return entries


# --- process ----------------------------------------------------------------


def _path_without_cargo(path: str) -> str:
    """The credentialed analyzer must not invoke Cargo, even to import a report."""
    entries = [e for e in path.split(os.pathsep) if not os.path.exists(f"{e}/cargo")]
    return os.pathsep.join(entries)


class SonarScanner:
    """Runs one scan. The token reaches the process only through SONAR_TOKEN."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        work_root: Path,
        token_provider: Callable[[], str],
        cancel: threading.Event | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        """`cache_dir` keeps downloaded analyzers between scans. The scanner executes
        them, so it must be as private as `work_root`."""
        if not argv:
            raise ValueError("scanner argv must not be empty")
        self._argv = tuple(argv)
        self._work_root = work_root
        self._token_provider = token_provider
        self._cache_dir = cache_dir
        self._cancel = cancel or threading.Event()

    def scan(self, request: ScanRequest, *, timeout: float) -> Scan:
        """Returns once the scanner has finished uploading."""
        private = Path(tempfile.mkdtemp(prefix="remedy-scan-", dir=self._work_root))
        try:
            return self._scan_in(private, request, timeout)
        finally:
            shutil.rmtree(private, ignore_errors=True)

    def _scan_in(self, private: Path, request: ScanRequest, timeout: float) -> Scan:
        for name in ("home", "sonar-user", "tmp", "work"):
            (private / name).mkdir()
        metadata = private / "report-task.txt"
        props = build_properties(
            request.repo_properties,
            request,
            work_dir=private / "work",
            metadata_path=metadata,
        )
        settings = private / "sonar-project.properties"
        fd = os.open(settings, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(render_properties(props))

        token = self._token_provider()
        env = self._environment(private, token)
        argv = [*self._argv, f"-Dproject.settings={settings}"]
        code, output, cut = _run_group(
            argv, env=env, cwd=private, timeout=timeout, cancel=self._cancel
        )
        output = output.replace(token, "[redacted]") if token else output
        if code != 0:
            tail = output[-1000:]
            raise ScanError(f"sonar-scanner exited with status {code}: {tail}")
        if cut:
            raise ScanError("sonar-scanner wrote too much to look for parse errors")
        return Scan(
            _read_task_id(metadata, project_key=request.project_key),
            frozenset(m[0][:MAX_UNPARSED_CHARS] for m in _UNPARSED.finditer(output)),
        )

    def _environment(self, private: Path, token: str) -> dict[str, str]:
        env = {k: os.environ[k] for k in _ENV_PASSTHROUGH if k in os.environ}
        env["PATH"] = _path_without_cargo(env.get("PATH", os.defpath))
        env.update(
            {
                "HOME": str(private / "home"),
                "SONAR_USER_HOME": str(self._cache_dir or private / "sonar-user"),
                "TMPDIR": str(private / "tmp"),
                "SONAR_TOKEN": token,
            }
        )
        return env

    def await_task(self, api: SonarApi, task_id: str, *, timeout: float) -> None:
        await_task(api, task_id, timeout=timeout, cancel=self._cancel)


def _run_group(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
    cancel: threading.Event,
) -> tuple[int, str, bool]:
    """The exit status, the end of the output, and whether its start was dropped."""
    buffer = bytearray()
    cut = False
    lock = threading.Lock()
    proc = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
    stream = proc.stdout
    if stream is None:
        raise ScanError("sonar-scanner produced no output stream")

    def pump() -> None:
        nonlocal cut
        for chunk in iter(lambda: stream.read(4096), b""):
            with lock:
                buffer.extend(chunk)
                if len(buffer) > MAX_OUTPUT_BYTES:
                    del buffer[: len(buffer) - MAX_OUTPUT_BYTES]
                    cut = True

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    while (code := proc.poll()) is None:
        if cancel.wait(0.1) or time.monotonic() >= deadline:
            _kill_group(proc)
            reader.join(5)
            reason = "was cancelled" if cancel.is_set() else "timed out"
            raise ScanError(f"sonar-scanner {reason}")
    reader.join(5)
    with lock:
        return code, bytes(buffer).decode("utf-8", errors="replace"), cut


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    proc.wait()


def _read_task_id(metadata: Path, *, project_key: str) -> str:
    # serverUrl is not compared: it is the server's public URL, which often differs
    # from the internal one used here.
    try:
        text = metadata.read_text(encoding="utf-8")
    except OSError:
        raise ScanError("scanner wrote no metadata file") from None
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            name, _, value = line.partition("=")
            fields[name.strip()] = value.strip()
    if fields.get("projectKey") != project_key:
        raise ScanError("scanner metadata names another project")
    task_id = fields.get("ceTaskId", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id):
        raise ScanError("scanner metadata has no valid analysis task id")
    return task_id


def await_task(
    api: SonarApi,
    task_id: str,
    *,
    timeout: float,
    cancel: threading.Event | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        data = api.get("/api/ce/task", {"id": task_id})
        task = data.get("task") if isinstance(data, dict) else None
        status = str(task.get("status", "")) if isinstance(task, dict) else ""
        if status == "SUCCESS":
            return
        if status in {"FAILED", "CANCELED"}:
            raise ScanError(f"SonarQube analysis task ended as {status}")
        if status not in {"PENDING", "IN_PROGRESS"}:
            raise ScanError("SonarQube analysis task has an unknown status")
        if cancel is not None and cancel.is_set():
            raise ScanError("cancelled while waiting for the SonarQube analysis task")
        if time.monotonic() >= deadline:
            raise ScanError("timed out waiting for the SonarQube analysis task")
        _sleep(TASK_POLL_SECONDS)
