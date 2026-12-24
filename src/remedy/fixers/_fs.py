"""Workspace-confined file access.

Each path component is opened relative to its parent directory descriptor with
O_NOFOLLOW. A symlink that appears between a check and an open therefore makes the
open fail instead of redirecting it. Writes go to a temporary file in the same
directory and are renamed into place with renameat, which replaces a link rather
than following it. Nothing here reads or writes outside the root.
"""

from __future__ import annotations

import codecs
import contextlib
import errno
import os
import re
import secrets
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

MAX_PATH_CHARS: Final = 512
MAX_FILE_BYTES: Final = 1 << 20
MAX_DEPTH: Final = 40
MAX_GLOB_CHARS: Final = 200
TMP_PREFIX: Final = ".remedy-"
_BINARY_PROBE: Final = 8192

_NOFOLLOW: Final = os.O_NOFOLLOW | os.O_CLOEXEC
_DIR_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW
_READ_FLAGS: Final = os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW


class FsError(Exception):
    """A refusal or failure. Its message is shown to the model."""


@dataclass(frozen=True)
class TextFile:
    """A text file with its line-ending convention and encoding details.

    ``text`` uses LF newlines when the file is pure CRLF or pure LF. A mixed file is
    kept byte-exact so that no line ending changes unintentionally.
    """

    text: str
    crlf: bool
    mixed: bool
    bom: bool
    mode: int


def validate_relpath(path: str) -> tuple[str, ...]:
    """Split a model-supplied relative path into components, or refuse it."""
    if not isinstance(path, str) or not 0 < len(path) <= MAX_PATH_CHARS:
        raise FsError(f"path must be 1 to {MAX_PATH_CHARS} characters")
    if "\x00" in path:
        raise FsError("path contains a NUL character")
    if "\\" in path:
        raise FsError("use '/' as the separator")
    if path.startswith("/"):
        raise FsError("absolute paths are not allowed")
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise FsError("'..' is not allowed")
        if _hidden(part):
            raise FsError("'.git' and remedy temporary files are not accessible")
        parts.append(part)
    if not parts:
        raise FsError("path names no file")
    return tuple(parts)


def glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob with `**` into a regex. Only literals and bounded wildcards
    are emitted, so matching cannot backtrack catastrophically."""
    if not 0 < len(pattern) <= MAX_GLOB_CHARS or "\x00" in pattern:
        raise FsError(f"glob must be 1 to {MAX_GLOB_CHARS} characters")
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _hidden(name: str) -> bool:
    return name.casefold() == ".git" or name.startswith(TMP_PREFIX)


def _translate(exc: OSError, name: str) -> FsError:
    if exc.errno == errno.ELOOP:
        return FsError(f"symbolic links are not followed: {name}")
    if exc.errno == errno.ENOTDIR:
        return FsError(f"not a directory: {name}")
    if exc.errno == errno.ENOENT:
        return FsError(f"no such file: {name}")
    if exc.errno == errno.EEXIST:
        return FsError(f"already exists: {name}")
    return FsError(
        f"cannot access {name}: {errno.errorcode.get(exc.errno or 0, 'error')}"
    )


def _descend(parent: int, name: str, *, create: bool) -> int:
    """Open one directory component under `parent`. The caller keeps owning `parent`."""
    try:
        try:
            return os.open(name, _DIR_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            if not create:
                raise
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o777, dir_fd=parent)  # the umask decides
            return os.open(name, _DIR_FLAGS, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP) and _is_link(parent, name):
            raise FsError(f"symbolic links are not followed: {name}") from None
        raise _translate(exc, name) from None


def _is_link(parent: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
    except OSError:
        return False


class Root:
    """A workspace directory. The root itself comes from trusted code; everything
    below it comes from the model or the repository and is checked."""

    def __init__(self, root: Path) -> None:
        self._root = Path(os.path.realpath(root))
        if not self._root.is_dir():
            raise FsError("workspace root is not a directory")

    @property
    def path(self) -> Path:
        return self._root

    def _open_parent(self, parts: tuple[str, ...], *, create: bool) -> tuple[int, str]:
        fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for name in parts[:-1]:
                child = _descend(fd, name, create=create)
                os.close(fd)
                fd = child
            return fd, parts[-1]
        except BaseException:
            os.close(fd)
            raise

    def read_text(self, path: str) -> TextFile:
        parts = validate_relpath(path)
        dfd, name = self._open_parent(parts, create=False)
        try:
            try:
                fd = os.open(name, _READ_FLAGS, dir_fd=dfd)
            except OSError as exc:
                raise _translate(exc, name) from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise FsError(f"not a regular file: {name}")
                if st.st_size > MAX_FILE_BYTES:
                    raise FsError(
                        f"file is {st.st_size} bytes; the limit is {MAX_FILE_BYTES}"
                    )
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    data = handle.read(MAX_FILE_BYTES + 1)
            finally:
                os.close(fd)
        finally:
            os.close(dfd)
        if len(data) > MAX_FILE_BYTES:
            raise FsError("file grew past the size limit while it was read")
        return _decode(data, st.st_mode & 0o7777)

    def write_text(self, path: str, file: TextFile, text: str) -> None:
        """Replace the file atomically, keeping its line endings, BOM and mode."""
        parts = validate_relpath(path)
        data = _encode(text, file)
        if len(data) > MAX_FILE_BYTES:
            raise FsError(
                f"result would be {len(data)} bytes; the limit is {MAX_FILE_BYTES}"
            )
        dfd, name = self._open_parent(parts, create=False)
        tmp = f"{TMP_PREFIX}{secrets.token_hex(8)}.tmp"
        try:
            try:
                tfd = os.open(
                    tmp,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                    0o600,
                    dir_fd=dfd,
                )
            except OSError as exc:
                raise _translate(exc, name) from None
            try:
                _write_all(tfd, data)
                os.fchmod(tfd, file.mode)
            finally:
                os.close(tfd)
            _require_regular(dfd, name)
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            _unlink_quietly(dfd, tmp)
            raise
        finally:
            os.close(dfd)

    def create_text(self, path: str, content: str) -> None:
        parts = validate_relpath(path)
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise FsError(
                f"content is {len(data)} bytes; the limit is {MAX_FILE_BYTES}"
            )
        dfd, name = self._open_parent(parts, create=True)
        try:
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                    0o666,
                    dir_fd=dfd,
                )
            except FileExistsError:
                raise FsError(f"file already exists; use edit_file: {name}") from None
            except OSError as exc:
                raise _translate(exc, name) from None
            try:
                _write_all(fd, data)
            except BaseException:
                os.close(fd)
                _unlink_quietly(dfd, name)
                raise
            os.close(fd)
        finally:
            os.close(dfd)

    def iter_files(self) -> Iterator[str]:
        """Regular files as POSIX paths, sorted per directory. Links, `.git` and
        temporary files are skipped, and nothing is followed."""
        fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        yield from _walk(fd, "", 0)


def _walk(fd: int, prefix: str, depth: int) -> Iterator[str]:
    try:
        if depth > MAX_DEPTH:
            return
        with os.scandir(fd) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
        for entry in entries:
            if _hidden(entry.name) or entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                try:
                    child = os.open(entry.name, _DIR_FLAGS, dir_fd=fd)
                except OSError:
                    continue
                yield from _walk(child, f"{prefix}{entry.name}/", depth + 1)
            elif entry.is_file(follow_symlinks=False):
                yield f"{prefix}{entry.name}"
    finally:
        os.close(fd)


def _decode(data: bytes, mode: int) -> TextFile:
    if b"\x00" in data[:_BINARY_PROBE]:
        raise FsError("binary files are not supported")
    bom = data.startswith(codecs.BOM_UTF8)
    body = data[len(codecs.BOM_UTF8) :] if bom else data
    try:
        raw = body.decode("utf-8")
    except UnicodeDecodeError:
        raise FsError("file is not UTF-8 text") from None
    newlines = raw.count("\n")
    crlf_pairs = raw.count("\r\n")
    if newlines and crlf_pairs == newlines:
        return TextFile(
            raw.replace("\r\n", "\n"), crlf=True, mixed=False, bom=bom, mode=mode
        )
    if crlf_pairs:
        return TextFile(raw, crlf=False, mixed=True, bom=bom, mode=mode)
    return TextFile(raw, crlf=False, mixed=False, bom=bom, mode=mode)


def _encode(text: str, file: TextFile) -> bytes:
    if file.mixed:
        body = text
    elif file.crlf:
        body = text.replace("\r\n", "\n").replace("\n", "\r\n")
    else:
        body = text.replace("\r\n", "\n")
    prefix = codecs.BOM_UTF8 if file.bom else b""
    return prefix + body.encode("utf-8")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _require_regular(dfd: int, name: str) -> None:
    """Refuse to replace a link or other non-file.

    The rename itself never follows a link. This check is about the result the model
    asked for, not about containment."""
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except OSError as exc:
        raise _translate(exc, name) from None
    if not stat.S_ISREG(st.st_mode):
        raise FsError(f"symbolic links are not followed: {name}")


def _unlink_quietly(dfd: int, name: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(name, dir_fd=dfd)
