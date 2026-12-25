"""Verifies a fix by comparing SonarQube scans of the base and of the change.

Each scan goes under a key that the verifier owns: a temporary project, or a branch
of the real project on editions that support branches. Community Build analyses only
the main branch, so there the temporary project is the only safe key. The real
project key is never a scan target on that edition, and every key is checked before
any request is sent.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

from remedy.config.models import SonarConfig, VerifyConfig
from remedy.core.models import (
    CheckResult,
    CheckStatus,
    Issue,
    IssueGroup,
    StopReason,
    Verification,
)
from remedy.core.ports import (
    IssueSource,
    RemedyError,
    SandboxLostError,
    VerifierUnavailableError,
    Workspace,
)
from remedy.verify.scanner import (
    ScanRequest,
    SonarApi,
    SonarScanner,
    ignored_repo_properties,
    read_repo_properties,
)
from remedy.verify.tracking import compare_detailed, in_baseline

log = logging.getLogger(__name__)

LEFTOVER_AGE = timedelta(hours=24)
MAX_LOST_LINES = 10

# Sonar searches names, not parts of keys, so this is how leftovers are found.
TEMP_PROJECT_NAME = "remedy verify"
BRANCH_PREFIX = "remedy-verify-"
# Code can move from any of these to any other.
_SCRIPTS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue"}
_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{4,400}")
_RUN_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
_PREFIX_RE = re.compile(r"[A-Za-z0-9_.-]{4,100}")
NOT_COPIED = (
    "quality gate",
    "new code period",
    "project settings",
    "permissions",
    "links and tags",
)
IssuesFor = Callable[[str, str | None], IssueSource]


class SonarScanVerifier:
    """Implements SonarVerifier. prepare() must succeed before verify() runs."""

    def __init__(
        self,
        client: SonarApi,
        *,
        sonar: SonarConfig,
        verify: VerifyConfig,
        scanner: SonarScanner,
        issues_for: IssuesFor,
        base_tree: Path,
        base_sha: str,
        run_id: str,
    ) -> None:
        if verify.sonar == "none":
            raise ValueError("verify.sonar is none: no verifier is needed")
        if not _RUN_RE.fullmatch(run_id):
            raise ValueError("run id must be lowercase letters, digits and dashes")
        if not _PREFIX_RE.fullmatch(verify.temp_project_prefix):
            raise ValueError("temp_project_prefix has characters Sonar does not allow")
        self._client = client
        self._sonar = sonar
        self._verify = verify
        self._scanner = scanner
        self._issues_for = issues_for
        self._base_tree = base_tree
        self._base_sha = base_sha
        self._run_id = run_id

        self._strategy: str | None = None
        self._scan_project = sonar.project
        self._scan_branch: str | None = None
        self._baseline: tuple[Issue, ...] | None = None
        self._unparsed: frozenset[str] = frozenset()
        self._repo_properties: dict[str, str] | None = None
        self._links: dict[str, str] | None = None
        self._temp_attempt: str | None = None
        self._branch_attempt: str | None = None
        self._closed = False

    # --- SonarVerifier -----------------------------------------------------

    def prepare(self, *, timeout: float) -> None:
        if self._strategy is not None:
            # A second attempt could create a second key that close() would not know.
            if self._baseline is not None:
                return
            raise RemedyError("an earlier prepare() failed; this run cannot verify")
        deadline = time.monotonic() + timeout
        self._strategy = self._resolve_strategy()
        if self._strategy == "temp_project":
            self._create_temp_project()
        else:
            self._choose_branch()
        self._baseline, self._unparsed = self._scan(self._base_tree, deadline)
        log.info(
            "sonar baseline ready: strategy=%s issues=%d",
            self._strategy,
            len(self._baseline),
        )

    def provable(self, issues: Sequence[Issue]) -> Sequence[Issue]:
        return in_baseline(issues, self._baseline or ())

    def verify(
        self, group: IssueGroup, workspace: Workspace, *, timeout: float
    ) -> Verification:
        if self._baseline is None:
            raise RemedyError("prepare() must succeed before verify()")
        if workspace.base_sha != self._base_sha:
            raise RemedyError("workspace base differs from the verified base")
        started = time.monotonic()
        deadline = started + timeout
        try:
            after, unparsed = self._scan(workspace.root, deadline)
            unseen = self._unseen(group, workspace)
        except SandboxLostError:
            raise
        except RemedyError as exc:
            # The base was scanned with the same settings: this is the scanner or the
            # server, and another attempt by the model cannot help.
            raise VerifierUnavailableError(f"scan of the change failed: {exc}") from exc

        result = compare_detailed(group.issues, self._baseline, after)
        remaining_keys = tuple(i.key for i in result.remaining)
        introduced = tuple(_describe(i) for i in result.introduced)
        lines = [f"still open: {_describe(i)}" for i in result.remaining]
        lines += [
            f"not provable: {_describe(i)}: {why}" for i, why in result.unprovable
        ]
        lines += [f"introduced: {text}" for text in introduced]
        lost = [*unseen, *sorted(unparsed - self._unparsed)]
        lines += [f"not analysed: {text}" for text in lost[:MAX_LOST_LINES]]
        clean = not remaining_keys and not introduced and not lost
        return Verification(
            checks=(
                CheckResult(
                    name="sonar",
                    status=CheckStatus.PASSED if clean else CheckStatus.FAILED,
                    detail="\n".join(lines) if lines else "no issue left or added",
                    duration_seconds=time.monotonic() - started,
                ),
            ),
            resolved=() if lost else tuple(i.key for i in result.resolved),
            remaining=remaining_keys,
            introduced=introduced,
            sonar_verified=True,
            failure=None if clean else StopReason.SONAR,
        )

    def close(self) -> None:
        """Deletes what this verifier created. Idempotent and never raises."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._temp_attempt is not None:
                self._delete_project(self._temp_attempt)
            if self._branch_attempt is not None:
                self._delete_branch(self._branch_attempt)
        except Exception:
            log.warning("sonar cleanup failed; a later run will remove it")

    # --- strategy and keys -------------------------------------------------

    def _resolve_strategy(self) -> str:
        choice = self._verify.sonar
        if choice == "temp_project":
            return "temp_project"
        edition = self._edition()
        supports_branches = edition is not None and edition != "community"
        if choice == "branch":
            if not supports_branches:
                raise RemedyError(
                    "branch strategy needs a non-community SonarQube edition"
                )
            return "branch"
        if choice == "auto":
            return "branch" if supports_branches else "temp_project"
        raise RemedyError(f"unknown Sonar strategy {choice!r}")

    def _edition(self) -> str | None:
        data = self._client.get("/api/navigation/global")
        edition = data.get("edition") if isinstance(data, dict) else None
        return edition.lower() if isinstance(edition, str) and edition else None

    def _create_temp_project(self) -> None:
        key = self._verify.temp_project_prefix + self._run_id
        _guard_temp_key(key, self._verify.temp_project_prefix, self._sonar.project)
        self._temp_attempt = key
        self._scan_project = key
        self._scan_branch = None
        try:
            remove_leftovers(
                self._client, self._verify.temp_project_prefix, datetime.now(UTC)
            )
        except RemedyError as exc:
            log.warning("could not remove leftover projects: %s", exc)
        self._client.post(
            "/api/projects/create",
            {
                "project": key,
                "name": f"{TEMP_PROJECT_NAME} {self._run_id}",
                "visibility": "private",
            },
        )
        self._copy_quality_profiles(key)

    def _copy_quality_profiles(self, key: str) -> None:
        data = self._client.get(
            "/api/qualityprofiles/search", {"project": self._sonar.project}
        )
        profiles = data.get("profiles") if isinstance(data, dict) else None
        if not isinstance(profiles, list):
            raise RemedyError("quality profile list has an unexpected shape")
        copied: list[str] = []
        for profile in profiles:
            if not isinstance(profile, dict):
                raise RemedyError("quality profile has an unexpected shape")
            language = str(profile.get("language", ""))
            name = str(profile.get("name", ""))
            if not language or not name:
                raise RemedyError("quality profile lacks language or name")
            self._client.post(
                "/api/qualityprofiles/add_project",
                {"project": key, "language": language, "qualityProfile": name},
            )
            copied.append(language)
        log.info(
            "copied quality profiles to temporary project: %s; not copied: %s",
            ", ".join(sorted(copied)) or "none",
            ", ".join(NOT_COPIED),
        )

    def _choose_branch(self) -> None:
        branch = BRANCH_PREFIX + self._run_id
        if branch in {"main", "master"} or branch == self._sonar.branch:
            raise RemedyError("refusing to scan under a main or configured branch name")
        try:
            remove_leftover_branches(
                self._client, self._sonar.project, datetime.now(UTC)
            )
        except RemedyError as exc:
            log.warning("could not remove leftover branches: %s", exc)
        self._branch_attempt = branch
        self._scan_project = self._sonar.project
        self._scan_branch = branch

    # --- scans -------------------------------------------------------------

    def _scan(
        self, tree: Path, deadline: float
    ) -> tuple[tuple[Issue, ...], frozenset[str]]:
        base_dir = _project_dir(tree, self._sonar.path_prefix)
        if self._repo_properties is None:
            self._repo_properties = read_repo_properties(base_dir)
            ignored = ignored_repo_properties(self._repo_properties)
            if ignored:
                log.warning(
                    "settings of sonar-project.properties that this scan does not use: "
                    "%s; set what you need in verify.scanner_properties",
                    ", ".join(ignored)[:500],
                )
        links = _links_out(tree)
        if self._links is None:
            # The scanner ignores a link to a file outside, but follows one to a folder.
            folders = [name for name in links if (tree / name).is_dir()]
            if folders:
                raise RemedyError(
                    "the scanner would follow these links out of the workspace: "
                    + ", ".join(sorted(folders)[:10])
                )
            self._links = links
        for name, target in links.items():
            if self._links.get(name) == target:
                continue
            # The scanner would follow it, in the container that holds the secrets.
            log.warning("removed a new link that leaves the workspace")
            try:
                (tree / name).unlink()
            except OSError as exc:
                raise SandboxLostError(
                    f"cannot remove a link that leaves the workspace: {exc.strerror}"
                ) from None
        request = ScanRequest(
            repo_properties=self._repo_properties,
            project_key=self._scan_project,
            base_dir=base_dir,
            host_url=self._sonar.url,
            branch=self._scan_branch,
            mission_properties=self._verify.scanner_properties,
        )
        timeout = _remaining(deadline, self._verify.scan_timeout_seconds)
        scan = self._scanner.scan(request, timeout=timeout)
        self._scanner.await_task(
            self._client,
            scan.task_id,
            timeout=_remaining(deadline, self._verify.scan_timeout_seconds),
        )
        source = self._issues_for(self._scan_project, self._scan_branch)
        return tuple(source.search()), scan.unparsed

    def _unseen(self, group: IssueGroup, workspace: Workspace) -> list[str]:
        """Changed source files that the scan left out. Code moved to an excluded file
        has no issues any more, and is not fixed."""
        suffixes = {PurePosixPath(i.path).suffix for i in group.issues}
        if suffixes & _SCRIPTS:
            suffixes |= _SCRIPTS
        unseen: list[str] = []
        for change in workspace.changes():
            path = PurePosixPath(change.path)
            if change.path in group.paths:
                continue
            if not change.added or path.suffix not in suffixes:
                continue
            if not path.is_relative_to(self._sonar.path_prefix):
                unseen.append(change.path)
                continue
            relative = path.relative_to(self._sonar.path_prefix)
            query = {"component": f"{self._scan_project}:{relative}"}
            if self._scan_branch is not None:
                query["branch"] = self._scan_branch
            try:
                self._client.get("/api/components/show", query)
            except RemedyError as exc:
                if getattr(exc, "status", None) != 404:
                    raise
                unseen.append(change.path)
        return unseen

    # --- cleanup -----------------------------------------------------------

    def _delete_project(self, key: str) -> None:
        _guard_temp_key(key, self._verify.temp_project_prefix, self._sonar.project)
        try:
            self._client.post("/api/projects/delete", {"project": key})
            log.info("deleted temporary sonar project")
        except RemedyError as exc:
            log.warning(
                "could not delete temporary sonar project, which needs Administer "
                "on it: status=%s",
                getattr(exc, "status", None),
            )

    def _delete_branch(self, branch: str) -> None:
        try:
            self._client.post(
                "/api/project_branches/delete",
                {"project": self._sonar.project, "branch": branch},
            )
            log.info("deleted verification branch")
        except RemedyError as exc:
            log.warning(
                "could not delete verification branch: status=%s",
                getattr(exc, "status", None),
            )


def remove_leftovers(client: SonarApi, prefix: str, now: datetime) -> list[str]:
    """Deletes temporary projects that killed runs left behind. The key ends with the
    run id, which starts with its UTC time, so no administrator search is needed."""
    query: dict[str, str | int] = {
        "qualifiers": "TRK",
        "q": TEMP_PROJECT_NAME,
        "ps": 500,
    }
    deleted: list[str] = []
    for component in client.get("/api/components/search", query).get("components", []):
        key = str(component.get("key", ""))
        if not _is_leftover(key, prefix, now):
            continue
        try:
            client.post("/api/projects/delete", {"project": key})
            deleted.append(key)
        except RemedyError as exc:
            log.warning("could not remove leftover project %s: %s", key, exc)
    return deleted


def remove_leftover_branches(
    client: SonarApi, project: str, now: datetime
) -> list[str]:
    """The same for the verification branches of the real project."""
    listed = client.get("/api/project_branches/list", {"project": project})
    deleted: list[str] = []
    for item in listed.get("branches", []):
        name = str(item.get("name", ""))
        if item.get("isMain") or not _is_leftover(name, BRANCH_PREFIX, now):
            continue
        try:
            client.post(
                "/api/project_branches/delete", {"project": project, "branch": name}
            )
            deleted.append(name)
        except RemedyError as exc:
            log.warning("could not remove leftover branch %s: %s", name, exc)
    return deleted


def _is_leftover(name: str, prefix: str, now: datetime) -> bool:
    started = re.fullmatch(re.escape(prefix) + r"(\d{8}-\d{6})-[0-9a-f]+", name)
    if started is None:
        return False
    try:
        since = datetime.strptime(started[1] + "Z", "%Y%m%d-%H%M%S%z")
    except ValueError:
        return False
    return now - since > LEFTOVER_AGE


def _guard_temp_key(key: str, prefix: str, real_key: str) -> None:
    if not key.startswith(prefix) or key == real_key or not _KEY_RE.fullmatch(key):
        raise RemedyError("refusing a temporary Sonar key outside the safe prefix")


def _links_out(root: Path) -> dict[str, str]:
    """Links below `root` that lead out of it, and what they hold."""
    top = os.path.realpath(root)
    found: dict[str, str] = {}
    for folder, dirs, files in os.walk(top):
        for name in (*dirs, *files):
            path = os.path.join(folder, name)
            if os.path.islink(path):
                target = os.path.realpath(path)
                if os.path.commonpath((top, target)) != top:
                    found[os.path.relpath(path, top)] = os.readlink(path)
    return found


def _project_dir(tree: Path, path_prefix: str) -> Path:
    current = tree
    if tree.is_symlink() or not tree.is_dir():
        raise RemedyError("scan root is not a plain directory")
    for part in (p for p in Path(path_prefix).parts if p not in ("", ".")):
        current = current / part
        if current.is_symlink() or not current.is_dir():
            raise RemedyError("scan project directory is not a plain directory")
    return current


def _remaining(deadline: float, cap: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise RemedyError("verification timed out")
    return min(left, cap)


def _describe(issue: Issue) -> str:
    where = f"{issue.path}:{issue.line}" if issue.line is not None else issue.path
    return f"{issue.rule} {where} {issue.message}"
