"""Verifies a fix by comparing SonarQube scans of the base and of the change.

Each scan goes under a key that the verifier owns: a temporary project, or a branch
of the real project on editions that support branches. Community Build analyses only
the main branch, so there the temporary project is the only safe key. The real
project key is never a scan target on that edition, and every key is checked before
any request is sent.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
    VerifierUnavailableError,
    Workspace,
)
from remedy.verify.scanner import ScanRequest, SonarApi, SonarScanner
from remedy.verify.tracking import compare_detailed

log = logging.getLogger(__name__)

BRANCH_PREFIX = "remedy-verify-"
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
ScanBase = Callable[[], AbstractContextManager[Path]]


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
        scan_base: ScanBase,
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
        self._scan_base = scan_base
        self._base_sha = base_sha
        self._run_id = run_id

        self._strategy: str | None = None
        self._scan_project = sonar.project
        self._scan_branch: str | None = None
        self._baseline: tuple[Issue, ...] | None = None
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
        with self._scan_base() as base:
            self._baseline = self._scan(base, deadline)
        log.info(
            "sonar baseline ready: strategy=%s issues=%d",
            self._strategy,
            len(self._baseline),
        )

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
            after = self._scan(workspace.root, deadline)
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
        clean = not remaining_keys and not introduced
        return Verification(
            checks=(
                CheckResult(
                    name="sonar",
                    status=CheckStatus.PASSED if clean else CheckStatus.FAILED,
                    detail="\n".join(lines) if lines else "no issue left or added",
                    duration_seconds=time.monotonic() - started,
                ),
            ),
            resolved=tuple(i.key for i in result.resolved),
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
            log.warning("sonar cleanup failed; a janitor run will remove it")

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
        self._client.post(
            "/api/projects/create",
            {
                "project": key,
                "name": f"remedy verify {self._run_id}",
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
        self._branch_attempt = branch
        self._scan_project = self._sonar.project
        self._scan_branch = branch

    # --- scans -------------------------------------------------------------

    def _scan(self, tree: Path, deadline: float) -> tuple[Issue, ...]:
        base_dir = _project_dir(tree, self._sonar.path_prefix)
        request = ScanRequest(
            project_key=self._scan_project,
            base_dir=base_dir,
            host_url=self._sonar.url,
            branch=self._scan_branch,
            mission_properties=self._verify.scanner_properties,
        )
        timeout = _remaining(deadline, self._verify.scan_timeout_seconds)
        task = self._scanner.scan(request, timeout=timeout)
        self._scanner.await_task(
            self._client,
            task,
            timeout=_remaining(deadline, self._verify.scan_timeout_seconds),
        )
        source = self._issues_for(self._scan_project, self._scan_branch)
        return tuple(source.search())

    # --- cleanup -----------------------------------------------------------

    def _delete_project(self, key: str) -> None:
        _guard_temp_key(key, self._verify.temp_project_prefix, self._sonar.project)
        try:
            self._client.post("/api/projects/delete", {"project": key})
            log.info("deleted temporary sonar project")
        except RemedyError as exc:
            log.warning(
                "could not delete temporary sonar project: status=%s",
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


def janitor(
    client: SonarApi,
    prefix: str,
    older_than_hours: float,
    *,
    protected_key: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Deletes temporary projects with the prefix whose last analysis is older than
    the limit. A project with no analysis has no age, so it is kept and logged."""
    if not _PREFIX_RE.fullmatch(prefix):
        raise ValueError("janitor prefix is invalid")
    if older_than_hours <= 0:
        raise ValueError("older_than_hours must be positive")
    current = now or datetime.now(UTC)
    deleted: list[str] = []
    for component in _search_projects(client, prefix):
        key = str(component.get("key", ""))
        if not key.startswith(prefix) or key == protected_key:
            log.info("janitor skipped a project outside the prefix")
            continue
        when = _analysis_date(component)
        if when is None:
            log.info("janitor kept a project without an analysis date")
            continue
        if current - when < timedelta(hours=older_than_hours):
            continue
        try:
            client.post("/api/projects/delete", {"project": key})
            deleted.append(key)
        except RemedyError as exc:
            log.warning(
                "janitor could not delete a project: status=%s",
                getattr(exc, "status", None),
            )
    return deleted


def _search_projects(client: SonarApi, prefix: str) -> Iterator[dict[str, Any]]:
    page = 1
    while True:
        data = client.get("/api/projects/search", {"q": prefix, "ps": 500, "p": page})
        if not isinstance(data, dict):
            raise RemedyError("project search has an unexpected shape")
        components = data.get("components")
        paging = data.get("paging")
        if not isinstance(components, list) or not isinstance(paging, dict):
            raise RemedyError("project search has an unexpected shape")
        for component in components:
            if isinstance(component, dict):
                yield component
        total = paging.get("total")
        if not isinstance(total, int) or page * 500 >= total or not components:
            return
        page += 1


def _analysis_date(component: dict[str, Any]) -> datetime | None:
    value = component.get("lastAnalysisDate")
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def _guard_temp_key(key: str, prefix: str, real_key: str) -> None:
    if not key.startswith(prefix) or key == real_key or not _KEY_RE.fullmatch(key):
        raise RemedyError("refusing a temporary Sonar key outside the safe prefix")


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
