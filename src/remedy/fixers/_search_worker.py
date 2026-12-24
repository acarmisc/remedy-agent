"""One regex search, run in a child process so a pathological pattern can be killed.

Started as `python -I -m remedy.fixers._search_worker` with the workspace root, a
pattern and a glob as JSON on stdin. Replies with JSON on stdout. Imports stay within
the standard library and `_fs`, so the child starts quickly and reads no configuration.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Final

from remedy.core.globs import matches as glob_matches
from remedy.fixers._fs import FsError, Root, check_glob

MAX_MATCHES: Final = 100
MAX_LINE_CHARS: Final = 300
MAX_FILES: Final = 5000
MAX_REQUEST_BYTES: Final = 1 << 24


def search(request: dict[str, Any]) -> dict[str, Any]:
    pattern = re.compile(str(request["regex"]))
    glob = check_glob(str(request["glob"]))
    root = Root(Path(str(request["root"])))
    matches: list[list[Any]] = []
    scanned = 0
    truncated = False
    for rel in request["files"]:
        if not glob_matches(rel, glob):
            continue
        scanned += 1
        if scanned > MAX_FILES:
            truncated = True
            break
        try:
            text = root.read_text(rel).text
        except FsError:
            continue
        for number, line in enumerate(text.split("\n"), start=1):
            if pattern.search(line):
                matches.append([rel, number, line[:MAX_LINE_CHARS]])
                if len(matches) >= MAX_MATCHES:
                    truncated = True
                    break
        if truncated:
            break
    return {"ok": True, "matches": matches, "truncated": truncated, "scanned": scanned}


def main() -> int:
    try:
        request = json.loads(sys.stdin.buffer.read(MAX_REQUEST_BYTES).decode("utf-8"))
        reply = search(request)
    except (FsError, re.error, ValueError, KeyError, TypeError, OSError) as exc:
        reply = {"ok": False, "error": str(exc)[:200]}
    sys.stdout.write(json.dumps(reply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
