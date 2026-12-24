"""Git access to a checkout whose metadata lives outside the work tree.

Layout of a private workspace directory (mode 0700):

    repo.git/      bare repository with the fetched commit; written only by us
    tree/          the work tree; hostile, holds no .git at all
    base.index     index of the base commit, never modified after clone
    scan.index     temporary index rebuilt for every scan

With a sidecar the tree lives in a shared directory instead, group-writable so that
another uid can build in it; everything else stays private.

The work tree is read with directory file descriptors and O_NOFOLLOW, so a symlink
swapped in by a build cannot make us read or write a host file. Blob ids are computed
here and loose objects written directly, so git never reads the work tree for content
and no clean filter, attribute or hook can run on it.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final
from urllib.parse import urlsplit

from remedy.vcs.errors import VcsError

log = logging.getLogger("remedy.vcs")

REGULAR: Final = "100644"
EXECUTABLE: Final = "100755"
LINK: Final = "120000"
GITLINK: Final = "160000"
TREE: Final = "040000"
ABSENT: Final = "000000"
MAX_FILE_BYTES: Final = 16 * 1024 * 1024
# Corporate proxies and certificate authorities.
_NETWORK_ENV: Final = (
    "https_proxy",
    "HTTPS_PROXY",
    "no_proxy",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "GIT_SSL_CAINFO",
)
_ZERO_SHA: Final = "0" * 40
_SHA: Final = re.compile(r"[0-9a-f]{40}")
_TIMEOUT_SECONDS: Final = 900.0
_BLOB_BATCH: Final = 500
_DIR_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LINK_OR_FILE: Final = frozenset({errno.ELOOP, errno.ENOTDIR})
_GIT_CONFIG: Final = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.untrackedCache=false",
    "core.symlinks=true",
    "core.autocrlf=false",
    "core.attributesFile=/dev/null",
    "core.sparseCheckout=false",
    "protocol.ext.allow=never",
    "submodule.recurse=false",
    "filter.lfs.process=",
    "filter.lfs.smudge=",
    "filter.lfs.clean=",
    "filter.lfs.required=false",
    "credential.helper=",
    "gc.auto=0",
    "maintenance.auto=false",
)


@dataclass(frozen=True)
class GitChange:
    path: str
    status: str
    added: int
    removed: int
    executable: bool


@dataclass(frozen=True)
class CommitFile:
    path: str
    mode: str
    data: bytes | None  # None for a deletion


@dataclass(frozen=True)
class CommitPlan:
    changes: tuple[GitChange, ...]
    files: tuple[CommitFile, ...]
    diff: str


@dataclass(frozen=True)
class _Live:
    mode: str
    sha: str
    data: bytes | None  # None when the file is over MAX_FILE_BYTES


@dataclass(frozen=True)
class _Update:
    mode: str  # ABSENT removes the path
    sha: str
    data: bytes | None


_REMOVED: Final = _Update(ABSENT, "", None)


@dataclass(frozen=True)
class _Scan:
    index: Path
    updates: dict[str, _Update]
    untracked: tuple[str, ...]


class _Git:
    def __init__(self, home: Path, git_dir: Path, tree: Path) -> None:
        self.home = home
        self.git_dir = git_dir
        self.tree = tree

    def run(
        self,
        *args: str,
        input: bytes | None = None,
        index: Path | None = None,
        env: Mapping[str, str] | None = None,
        config: Sequence[str] = (),
        secrets: Sequence[str] = (),
        bare: bool = False,
        accept: Sequence[int] = (0,),
    ) -> bytes:
        argv = ["git"]
        for item in (*_GIT_CONFIG, *config):
            argv += ["-c", item]
        argv.append("--no-pager")
        if not bare:
            argv += [f"--git-dir={self.git_dir}", f"--work-tree={self.tree}"]
        argv += list(args)
        try:
            done = subprocess.run(
                argv,
                input=input,
                capture_output=True,
                env=self._environment(index, env),
                cwd=self.home,
                check=False,
                timeout=_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise VcsError(f"git {args[0]} timed out") from None
        except OSError:
            raise VcsError("git is not available") from None
        if done.returncode not in accept:
            detail = done.stderr.decode("utf-8", errors="replace")[:400]
            raise VcsError(f"git {args[0]} failed: {_scrub(detail, secrets).strip()}")
        return done.stdout

    def cat_blobs(self, shas: Iterable[str]) -> dict[str, bytes]:
        unique = sorted(set(shas))
        found: dict[str, bytes] = {}
        for start in range(0, len(unique), _BLOB_BATCH):
            batch = unique[start : start + _BLOB_BATCH]
            raw = self.run(
                "cat-file", "--batch", input=("\n".join(batch) + "\n").encode()
            )
            pos = 0
            for sha in batch:
                eol = raw.find(b"\n", pos)
                if eol < 0:
                    raise VcsError("malformed output from git cat-file")
                header = raw[pos:eol].split(b" ")
                if (
                    len(header) != 3
                    or header[0] != sha.encode()
                    or header[1] != b"blob"
                ):
                    raise VcsError(f"git object {sha} is missing or not a blob")
                size = int(header[2])
                found[sha] = raw[eol + 1 : eol + 1 + size]
                pos = eol + 1 + size + 1
        return found

    def _environment(
        self, index: Path | None, extra: Mapping[str, str] | None
    ) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_PAGER": "cat",
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
        for name in _NETWORK_ENV:
            if name in os.environ:
                env[name] = os.environ[name]
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        if extra:
            env.update(extra)
        return env


def _scrub(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _blob_sha(data: bytes) -> str:
    header = b"blob %d\x00" % len(data)
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def _stream_sha(handle: BinaryIO, size: int) -> str:
    digest = hashlib.sha1(b"blob %d\x00" % size, usedforsecurity=False)
    while chunk := handle.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def _loose(objects: Path, live: _Live) -> None:
    if live.data is None:
        raise VcsError("a changed file is too large to commit")
    _write_loose(objects, live.sha, b"blob %d\x00" % len(live.data) + live.data)


def _check_repo_path(path: str) -> None:
    parts = path.split("/")
    if not path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise VcsError("unsafe path in repository")
    if any(p.casefold() == ".git" for p in parts):
        raise VcsError("paths inside a .git directory are never committed")


def _text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise VcsError("non-UTF-8 file name in repository") from None


def _check_sha(sha: str) -> None:
    if not _SHA.fullmatch(sha):
        raise VcsError("expected a full 40-character commit id")


def _write_loose(objects: Path, sha: str, payload: bytes) -> None:
    folder = objects / sha[:2]
    target = folder / sha[2:]
    if target.exists():
        return
    folder.mkdir(exist_ok=True)
    tmp = folder / f"tmp_{uuid.uuid4().hex}"
    with open(tmp, "xb") as handle:
        handle.write(zlib.compress(payload, 1))
    os.replace(tmp, target)


# Filesystem helpers. Every mutation goes through a directory descriptor opened with
# O_NOFOLLOW, so the path is checked one component at a time.


def _writable(fd: int) -> None:
    mode = os.fstat(fd).st_mode
    if not mode & stat.S_IWUSR:
        os.fchmod(fd, stat.S_IMODE(mode) | stat.S_IWUSR | stat.S_IXUSR)


def _open_child(fd: int, name: str, *, create: bool, shared: bool) -> int | None:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=fd)
    except FileNotFoundError:
        if not create:
            return None
    except OSError as exc:
        if exc.errno not in _LINK_OR_FILE:
            raise VcsError("cannot open a directory in the workspace") from None
        if not create:
            return None
        _writable(fd)
        _remove_leaf(fd, name)
    _writable(fd)
    os.mkdir(name, 0o755, dir_fd=fd)
    child = os.open(name, _DIR_FLAGS, dir_fd=fd)
    if shared:
        # Keep the inherited setgid bit: it gives new files the shared group.
        inherited = stat.S_IMODE(os.fstat(child).st_mode) & stat.S_ISGID
        os.fchmod(child, 0o775 | inherited)
    return child


def _open_dirs(
    root: Path, parts: Sequence[str], *, create: bool, shared: bool = False
) -> int | None:
    fd = os.open(root, _DIR_FLAGS)
    for name in parts:
        try:
            child = _open_child(fd, name, create=create, shared=shared)
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        if child is None:
            return None
        fd = child
    return fd


def _remove_leaf(fd: int, name: str) -> None:
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        try:
            os.rmdir(name, dir_fd=fd)
        except OSError:
            raise VcsError("cannot replace a non-empty directory") from None
    else:
        os.unlink(name, dir_fd=fd)


def _live(root: Path, rel: str) -> _Live | None:
    parts = rel.split("/")
    dfd = _open_dirs(root, parts[:-1], create=False)
    if dfd is None:
        return None
    try:
        leaf = parts[-1]
        try:
            st = os.stat(leaf, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode):
            target = os.fsencode(os.readlink(leaf, dir_fd=dfd))
            return _Live(LINK, _blob_sha(target), target)
        if stat.S_ISDIR(st.st_mode):
            return _Live(TREE, "", b"")
        if not stat.S_ISREG(st.st_mode):
            raise VcsError("special file in the workspace is not supported")
        try:
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except OSError:
            raise VcsError(
                "a file in the workspace changed while it was read"
            ) from None
        with os.fdopen(fd, "rb") as handle:
            now = os.fstat(handle.fileno())
            if not stat.S_ISREG(now.st_mode):
                raise VcsError("a file in the workspace changed while it was read")
            mode = EXECUTABLE if now.st_mode & 0o111 else REGULAR
            if now.st_size > MAX_FILE_BYTES:
                return _Live(mode, _stream_sha(handle, now.st_size), None)
            data = handle.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise VcsError("a file in the workspace changed while it was read")
        return _Live(mode, _blob_sha(data), data)
    finally:
        os.close(dfd)


def _write_entry(
    root: Path, rel: str, mode: str, data: bytes, *, shared: bool = False
) -> None:
    parts = rel.split("/")
    dfd = _open_dirs(root, parts[:-1], create=True, shared=shared)
    if dfd is None:  # pragma: no cover - create=True always returns a descriptor
        raise VcsError("cannot create a directory in the workspace")
    try:
        leaf = parts[-1]
        _writable(dfd)
        _remove_leaf(dfd, leaf)
        if mode == GITLINK:
            os.mkdir(leaf, 0o755, dir_fd=dfd)
        elif mode == LINK:
            os.symlink(data, leaf, dir_fd=dfd)
        else:
            fd = os.open(
                leaf,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dfd,
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                bits = 0o755 if mode == EXECUTABLE else 0o644
                os.fchmod(handle.fileno(), bits | (0o020 if shared else 0))
    finally:
        os.close(dfd)


def _remove_file(root: Path, rel: str) -> None:
    parts = rel.split("/")
    dfd = _open_dirs(root, parts[:-1], create=False)
    if dfd is None:
        return
    try:
        _writable(dfd)
        try:
            st = os.stat(parts[-1], dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISDIR(st.st_mode):
            return  # a directory's files are listed on their own
        os.unlink(parts[-1], dir_fd=dfd)
    finally:
        os.close(dfd)


def _prune_empty(root: Path, rel: str) -> None:
    current = (root / rel).parent
    while current != root and root in current.parents:
        try:
            if not stat.S_ISDIR(os.lstat(current).st_mode):
                return
            os.rmdir(current)
        except OSError:
            return
        current = current.parent


def _remove_tree(path: Path) -> None:
    def retry(func: object, target: str, exc: BaseException) -> None:
        try:
            os.chmod(os.path.dirname(target), 0o700)
            if callable(func):
                func(target)
        except OSError:
            log.warning("could not remove a file from a private workspace")

    shutil.rmtree(path, onexc=retry)


def _check_remote(url: str, allowed_host: str, *, allow_local: bool) -> None:
    parts = urlsplit(url)
    if allow_local and parts.scheme == "file":
        return
    if parts.scheme != "https" or parts.username or parts.password:
        raise VcsError("the remote must be an https URL without credentials")
    if parts.netloc.lower() != allowed_host.lower():
        raise VcsError("the remote host is not the configured host")


def _materialize(
    git: _Git,
    entries: Sequence[tuple[str, str, str]],
    dest: Path,
    *,
    shared: bool = False,
) -> None:
    blobs = git.cat_blobs(sha for _, mode, sha in entries if mode != GITLINK)
    for path, mode, sha in entries:
        data = b"" if mode == GITLINK else blobs[sha]
        _write_entry(dest, path, mode, data, shared=shared)


def _base_entries(git: _Git, index: Path) -> dict[str, tuple[str, str]]:
    raw = git.run("ls-files", "-s", "-z", index=index)
    entries: dict[str, tuple[str, str]] = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        mode, sha, _stage = meta.decode().split(" ")
        path = _text(name)
        _check_repo_path(path)
        entries[path] = (mode, sha)
    return entries


class GitWorkspace:
    """A checkout at ``base_sha`` that implements the Workspace protocol."""

    def __init__(
        self,
        *,
        private: Path,
        git: _Git,
        base_sha: str,
        base_index: Path,
        base: Mapping[str, tuple[str, str]],
        shared: bool = False,
    ) -> None:
        self._shared = shared
        self._private = private
        self._git = git
        self._tree = git.tree
        self._base_sha = base_sha
        self._base_index = base_index
        self._base = dict(base)

    @property
    def root(self) -> Path:
        return self._tree

    @property
    def base_sha(self) -> str:
        return self._base_sha

    def reset(self) -> None:
        scan = self._scan()
        for rel in scan.untracked:
            _remove_file(self._tree, rel)
        for rel in scan.untracked:
            _prune_empty(self._tree, rel)
        restores = {rel: self._base[rel] for rel in scan.updates if rel in self._base}
        blobs = self._git.cat_blobs(
            sha for mode, sha in restores.values() if mode != GITLINK
        )
        for rel, (mode, sha) in sorted(restores.items()):
            data = b"" if mode == GITLINK else blobs[sha]
            _write_entry(self._tree, rel, mode, data, shared=self._shared)
        check = self._scan()
        if check.untracked or check.updates:
            first = next(iter(sorted({*check.untracked, *check.updates})))
            raise VcsError(f"reset left the workspace changed at {first}")

    def diff(self) -> str:
        return self._diff(self._scan())

    def _diff(self, scan: _Scan) -> str:
        raw = self._git.run(
            "diff",
            "--cached",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
            self._base_sha,
            index=scan.index,
        )
        return raw.decode("utf-8", errors="replace")

    def changes(self) -> tuple[GitChange, ...]:
        return self._changes(self._scan())

    def plan(self) -> CommitPlan:
        scan = self._scan()
        files = []
        for path, update in sorted(scan.updates.items()):
            if update.mode == ABSENT:
                files.append(CommitFile(path, self._base[path][0], None))
            else:
                files.append(CommitFile(path, update.mode, update.data))
        return CommitPlan(self._changes(scan), tuple(files), self._diff(scan))

    def read_base(self, path: str) -> bytes | None:
        entry = self._base.get(path)
        if entry is None or entry[0] == GITLINK:
            return None
        return self._git.cat_blobs([entry[1]])[entry[1]]

    def is_ignored(self, path: str) -> bool:
        """True for an untracked path that git ignores. Checks would see such a file,
        but it can never be part of the commit."""
        found = self._git.run(
            "check-ignore",
            "-z",
            "--stdin",
            input=path.encode("utf-8", errors="surrogateescape") + b"\0",
            index=self._base_index,
            accept=(0, 1),
        )
        return found != b""

    @contextmanager
    def export_base(self) -> Iterator[Path]:
        """The base commit written to a fresh private directory, removed on exit."""
        dest = Path(tempfile.mkdtemp(prefix="base-", dir=self._private))
        try:
            entries = [(p, m, s) for p, (m, s) in sorted(self._base.items())]
            _materialize(self._git, entries, dest)
            yield dest
        finally:
            _remove_tree(dest)

    def _scan(self) -> _Scan:
        objects = self._git.git_dir / "objects"
        updates: dict[str, _Update] = {}
        for path, (bmode, bsha) in self._base.items():
            live = _live(self._tree, path)
            if bmode == GITLINK:
                if live is None or live.mode != TREE:
                    updates[path] = _REMOVED
                continue
            if live is None or live.mode == TREE:
                updates[path] = _REMOVED
                continue
            if live.mode == bmode and live.sha == bsha:
                continue
            _loose(objects, live)
            updates[path] = _Update(live.mode, live.sha, live.data)
        untracked: list[str] = []
        for name in self._list_untracked():
            for rel in _expand(self._tree, name):
                if rel in self._base or _has_git_part(rel):
                    continue
                live = _live(self._tree, rel)
                if live is None or live.mode == TREE:
                    continue
                _loose(objects, live)
                updates[rel] = _Update(live.mode, live.sha, live.data)
                untracked.append(rel)
        index = self._private / "scan.index"
        shutil.copyfile(self._base_index, index)
        self._apply(index, updates)
        return _Scan(index, updates, tuple(sorted(untracked)))

    def _list_untracked(self) -> list[str]:
        raw = self._git.run(
            "ls-files", "--others", "--exclude-standard", "-z", index=self._base_index
        )
        return [_text(item) for item in raw.split(b"\0") if item]

    def _apply(self, index: Path, updates: Mapping[str, _Update]) -> None:
        if not updates:
            return
        removals = [p for p, u in updates.items() if u.mode == ABSENT]
        additions = [(p, u) for p, u in updates.items() if u.mode != ABSENT]
        lines = [f"0 {_ZERO_SHA}\t{p}\0" for p in sorted(removals)]
        lines += [f"{u.mode} {u.sha}\t{p}\0" for p, u in sorted(additions)]
        self._git.run(
            "update-index",
            "-z",
            "--index-info",
            input="".join(lines).encode(),
            index=index,
        )

    def _changes(self, scan: _Scan) -> tuple[GitChange, ...]:
        raw = self._git.run(
            "diff",
            "--cached",
            "--raw",
            "-z",
            "--no-renames",
            "--no-abbrev",
            "--no-ext-diff",
            "--no-textconv",
            self._base_sha,
            index=scan.index,
        )
        numstat = self._git.run(
            "diff",
            "--cached",
            "--numstat",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            self._base_sha,
            index=scan.index,
        )
        counts: dict[str, tuple[int, int]] = {}
        for record in numstat.split(b"\0"):
            if not record:
                continue
            raw_added, raw_removed, name = record.split(b"\t", 2)
            counts[_text(name)] = (
                int(raw_added) if raw_added != b"-" else 0,
                int(raw_removed) if raw_removed != b"-" else 0,
            )
        tokens = raw.split(b"\0")
        changes: list[GitChange] = []
        i = 0
        while i + 1 < len(tokens):
            meta = tokens[i]
            path = _text(tokens[i + 1])
            i += 2
            if not meta:
                continue
            fields = meta[1:].split(b" ")
            old_mode = fields[0].decode()
            new_mode = fields[1].decode()
            letter = fields[4].decode()[:1]
            added, removed = counts.get(path, (0, 0))
            if old_mode in (LINK, GITLINK) or new_mode in (LINK, GITLINK):
                status = "symlink"
            elif letter == "A":
                status = "added"
            elif letter == "D":
                status = "deleted"
            else:
                status = "modified"
            changes.append(
                GitChange(
                    path=path,
                    status=status,
                    added=added,
                    removed=removed,
                    executable=new_mode == EXECUTABLE and old_mode != EXECUTABLE,
                )
            )
        return tuple(changes)


def _has_git_part(rel: str) -> bool:
    return any(part.casefold() == ".git" for part in rel.split("/"))


def _expand(root: Path, name: str) -> Iterator[str]:
    """Files under a directory the index reports as a nested repository."""
    if not name.endswith("/"):
        yield name
        return
    top = name.rstrip("/")
    for dirpath, dirnames, filenames in os.walk(root / top, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        kept = []
        for d in dirnames:
            child = f"{rel_dir}/{d}"
            if d.casefold() == ".git":
                continue
            if os.path.islink(root / child):
                yield child  # a symlink to a directory is an entry of its own
            else:
                kept.append(d)
        dirnames[:] = kept
        for f in filenames:
            if f.casefold() != ".git":
                yield f"{rel_dir}/{f}"


@contextmanager
def clone(
    *,
    url: str,
    allowed_host: str,
    sha: str,
    token: str | None,
    parent: Path,
    shared: Path | None = None,
    allow_local: bool = False,
) -> Iterator[GitWorkspace]:
    """Fetch exactly ``sha`` at depth 1 into a private workspace and materialise it.

    The token reaches only the environment of the fetch process, through an askpass
    script that holds no secret. ``allow_local`` exists for tests with file:// remotes.
    """
    _check_sha(sha)
    if token is not None and allow_local:
        raise VcsError("a token is never sent to a local remote")
    _check_remote(url, allowed_host, allow_local=allow_local)
    parent.mkdir(parents=True, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix="remedy-ws-", dir=parent))
    os.chmod(private, 0o700)
    tree = private / "tree"
    try:
        if shared is None:
            tree.mkdir(mode=0o755)
        else:
            tree = Path(tempfile.mkdtemp(prefix="tree-", dir=shared))
            inherited = stat.S_IMODE(tree.stat().st_mode) & stat.S_ISGID
            os.chmod(tree, 0o775 | inherited)  # noqa: S103 - shared with the sidecar
        yield _open_clone(
            private, tree, url=url, sha=sha, token=token, shared=shared is not None
        )
    finally:
        if shared is not None:
            _remove_tree(tree)
        _remove_tree(private)


def _open_clone(
    private: Path, tree: Path, *, url: str, sha: str, token: str | None, shared: bool
) -> GitWorkspace:
    git = _Git(home=private, git_dir=private / "repo.git", tree=tree)
    git.run("init", "--bare", "--quiet", "--template=", str(git.git_dir), bare=True)
    env: dict[str, str] = {}
    secrets: list[str] = []
    if token is not None:
        askpass = private / "askpass.sh"
        askpass.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  *sername*) printf "%s" "$REMEDY_GIT_USER" ;;\n'
            '  *) printf "%s" "$REMEDY_GIT_TOKEN" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        askpass.chmod(0o700)
        env = {
            "GIT_ASKPASS": str(askpass),
            "REMEDY_GIT_USER": "x-access-token",
            "REMEDY_GIT_TOKEN": token,
        }
        secrets.append(token)
    git.run(
        "fetch",
        "--depth=1",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        url,
        sha,
        env=env,
        config=("http.followRedirects=false",),
        secrets=secrets,
    )
    kind = git.run("cat-file", "-t", sha).strip()
    if kind != b"commit":
        raise VcsError("the fetched object is not a commit")
    base_index = private / "base.index"
    git.run("read-tree", sha, index=base_index)
    base = _base_entries(git, base_index)
    ws = GitWorkspace(
        private=private,
        git=git,
        base_sha=sha,
        base_index=base_index,
        base=base,
        shared=shared,
    )
    entries = [(p, m, s) for p, (m, s) in sorted(base.items())]
    _materialize(git, entries, tree, shared=shared)
    return ws
