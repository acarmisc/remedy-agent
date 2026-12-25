"""A small real world: git over HTTPS, a GitHub API that writes real commits, a Sonar
API fed by a scanner that really analyses the tree, and an OpenAI-compatible model."""

from __future__ import annotations

import base64
import json
import os
import re
import ssl
import subprocess
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

Json = Any
SLUG = "acme/demo"
BACKEND = (
    subprocess.check_output(["git", "--exec-path"], text=True).strip()
    + "/git-http-backend"
)

SCANNER = r"""#!{python}
import json, os, subprocess, sys, urllib.request
settings = sys.argv[1].split("=", 1)[1]
props = {{}}
for line in open(settings, encoding="ascii"):
    key, _, value = line.rstrip("\n").partition("=")
    props[key.replace("\\", "")] = value.encode().decode("unicode_escape")
base = props["sonar.projectBaseDir"]
rules = {{"F841": "python:S1481", "F401": "python:S1128"}}
out = subprocess.run(
    [{ruff!r}, "check", "--isolated", "--no-cache", "--select", ",".join(rules),
     "--output-format", "json", "--exit-zero", base],
    capture_output=True, text=True, check=True).stdout
issues = []
for item in json.loads(out):
    path = os.path.relpath(item["filename"], base)
    row = item["location"]["row"]
    text = open(item["filename"]).read().splitlines()[row - 1].strip()
    issues.append({{"rule": rules[item["code"]], "path": path, "line": row,
                    "hash": str(abs(hash(text)) % 10**8), "message": item["message"]}})
for folder, _, names in os.walk(base):
    for name in names:
        if not name.endswith(".ts"):
            continue
        full = os.path.join(folder, name)
        for row, text in enumerate(open(full), 1):
            if "map(parseInt)" in text:
                issues.append({{"rule": "typescript:S7727", "line": row, "hash": "x",
                    "path": os.path.relpath(full, base), "message": "Fix this."}})
body = json.dumps({{"project": props["sonar.projectKey"], "issues": issues}}).encode()
request = urllib.request.Request(props["sonar.host.url"] + "/_scan", data=body,
    headers={{"Authorization": "Bearer " + os.environ["SONAR_TOKEN"]}})
task = json.load(urllib.request.urlopen(request))["task"]
with open(props["sonar.scanner.metadataFilePath"], "w") as handle:
    handle.write("projectKey=%s\nserverUrl=https://public\nceTaskId=%s\n"
                 % (props["sonar.projectKey"], task))
"""


def git(*args: str, cwd: Path, data: bytes | None = None) -> str:
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        input=data,
        capture_output=True,
        check=True,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(cwd),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example",
        },
    )
    return done.stdout.decode().strip()


class World:
    def __init__(self, tmp: Path, files: dict[str, str], ruff: str) -> None:
        self.tmp = tmp
        self.bare = tmp / "remote" / "acme" / "demo.git"
        self._init_repo(files)
        self.requests: list[str] = []
        self.unauthorized: list[str] = []
        self.pulls: list[dict[str, Json]] = []
        self.projects: dict[str, list[dict[str, Json]]] = {"demo": []}
        self.deleted: list[str] = []
        self.issues: list[dict[str, Json]] = []
        self.refuse_pulls = False
        self.llm_requests: list[dict[str, Json]] = []
        self.reply: Callable[[dict[str, Json], int], dict[str, Json]] = _no_reply
        self.scanner = tmp / "sonar-scanner"
        import sys

        self.scanner.write_text(SCANNER.format(python=sys.executable, ruff=ruff))
        self.scanner.chmod(0o755)
        self.http = self._serve(None)
        self.https = self._serve(self._certificate())

    def _init_repo(self, files: dict[str, str]) -> None:
        source = self.tmp / "source"
        source.mkdir()
        for name, text in files.items():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text(text)
        git("init", "-q", "-b", "main", cwd=source)
        git("add", "-A", cwd=source)
        git("commit", "-qm", "base", cwd=source)
        self.bare.parent.mkdir(parents=True)
        git("clone", "-q", "--bare", str(source), str(self.bare), cwd=self.tmp)
        git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=self.bare)

    def _certificate(self) -> ssl.SSLContext:
        self.ca = self.tmp / "ca.pem"
        key = self.tmp / "key.pem"
        subprocess.run(
            [
                *("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes"),
                *("-days", "2", "-subj", "/CN=localhost"),
                *("-addext", "subjectAltName=DNS:localhost"),
                *("-keyout", str(key), "-out", str(self.ca)),
            ],
            check=True,
            capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.ca, key)
        return context

    def _serve(self, tls: ssl.SSLContext | None) -> int:
        world = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args: object) -> None: ...

            def do_GET(self) -> None:
                world._dispatch(self, b"")

            def do_PATCH(self) -> None:
                self.do_POST()

            do_PUT = do_PATCH

            def do_POST(self) -> None:
                size = int(self.headers.get("content-length", 0))
                world._dispatch(self, self.rfile.read(size))

            do_DELETE = do_GET
            do_HEAD = do_GET

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return int(server.server_port)

    # --- dispatch ----------------------------------------------------------

    def _dispatch(self, handler: BaseHTTPRequestHandler, body: bytes) -> None:
        url = urlsplit(handler.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.requests.append(f"{handler.command} {url.path}")
        if url.path.startswith("/acme/demo.git"):
            return self._git(handler, url.path, url.query, body)
        wanted = {
            "/sonar": ("read-token", "scan-token"),
            "/gh": ("gh-token",),
            "/gl": ("gl-token",),
            "/llm": ("llm-key",),
        }
        area = "/" + url.path.split("/")[1]
        given = handler.headers.get("authorization", "")
        if area == "/gl":
            given = f"Bearer {handler.headers.get('private-token')}"
        if given not in {f"Bearer {t}" for t in wanted.get(area, ())}:
            self.unauthorized.append(url.path)
            return _send(handler, 401, {"message": "bad credentials"})
        path = url.path[len(area) :]
        if area == "/sonar":
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            status, reply = self._sonar(path, query, form, body, given)
        elif area == "/gh":
            status, reply = self._github(handler.command, path, body)
        elif area == "/gl":
            return self._gitlab(handler, unquote(path), query, body)
        else:
            return self._llm(handler, json.loads(body))
        _send(handler, status, reply)

    def _git(
        self, handler: BaseHTTPRequestHandler, path: str, query: str, body: bytes
    ) -> None:
        pairs = (b"x-access-token:gh-token", b"x-access-token:gl-token")
        expected = {f"Basic {base64.b64encode(p).decode()}" for p in pairs}
        if handler.headers.get("authorization") not in expected:
            handler.send_response(401)
            handler.send_header("WWW-Authenticate", 'Basic realm="git"')
            handler.send_header("content-length", "0")
            handler.end_headers()
            return
        env = {
            "PATH": os.environ["PATH"],
            "GIT_PROJECT_ROOT": str(self.tmp / "remote"),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": handler.command,
            "CONTENT_TYPE": handler.headers.get("content-type", ""),
            "HTTP_CONTENT_ENCODING": handler.headers.get("content-encoding", ""),
            "GIT_PROTOCOL": handler.headers.get("git-protocol", ""),
            "REMOTE_USER": "x",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
        }
        done = subprocess.run([BACKEND], env=env, input=body, capture_output=True)
        head, _, content = done.stdout.partition(b"\r\n\r\n")
        handler.send_response(200)
        for line in head.decode().split("\r\n"):
            name, _, value = line.partition(": ")
            handler.send_header(name, value)
        handler.send_header("content-length", str(len(content)))
        handler.end_headers()
        handler.wfile.write(content)

    # --- Sonar -------------------------------------------------------------

    def _sonar(
        self,
        path: str,
        query: dict[str, str],
        form: dict[str, str],
        body: bytes,
        token: str,
    ) -> tuple[int, Json]:
        if path == "/_scan":
            data = json.loads(body)
            key = data["project"]
            if key not in self.projects or key == "demo":
                return 403, {}
            self._store(key, data["issues"])
            return 200, {"task": "T1"}
        if path == "/api/ce/task":
            return 200, {"task": {"status": "SUCCESS"}}
        if path == "/api/navigation/global":
            return 200, {"edition": "community"}
        if path == "/api/projects/create":
            assert form["visibility"] == "private"
            self.projects[form["project"]] = []
            return 200, {}
        if path == "/api/components/search":
            found = [{"key": k} for k in self.projects if k != "demo"]
            return 200, {"components": found}
        if path == "/api/projects/delete":
            del self.projects[form["project"]]
            self.deleted.append(form["project"])
            return 204, None
        if path == "/api/qualityprofiles/search":
            return 200, {"profiles": [{"language": "py", "name": "Sonar way"}]}
        if path == "/api/qualityprofiles/add_project":
            return 204, None
        if path == "/api/rules/show":
            section = {"key": "root_cause", "content": "<p>Remove it.</p>"}
            rule = {"key": query["key"], "name": "Unused code", "lang": "py"}
            return 200, {"rule": {**rule, "descriptionSections": [section]}}
        if path == "/api/issues/search":
            key = query["components"]
            if key != "demo" and "scan" not in token:
                return 403, {}
            found = self.projects[key]
            if "rules" in query:
                found = [i for i in found if i["rule"] in query["rules"].split(",")]
            size, page = int(query["ps"]), int(query.get("p", 1))
            part = found[(page - 1) * size : page * size]
            return 200, {"paging": {"total": len(found)}, "issues": part}
        return 404, {}

    def _store(self, key: str, issues: list[dict[str, Json]]) -> None:
        self.projects[key] = [
            self.issue(i["rule"], i["path"], i["line"], i["hash"], i["message"], key, n)
            for n, i in enumerate(issues)
        ]

    @staticmethod
    def issue(
        rule: str,
        path: str,
        line: int,
        line_hash: str,
        message: str = "Fix this.",
        project: str = "demo",
        number: int = 0,
    ) -> dict[str, Json]:
        return {
            "key": f"{project}-{number}-{line_hash}",
            "rule": rule,
            "component": f"{project}:{path}",
            "hash": line_hash,
            "textRange": {"startLine": line, "endLine": line},
            "message": message,
            "impacts": [{"softwareQuality": "MAINTAINABILITY", "severity": "HIGH"}],
        }

    def analyse_main(self) -> None:
        """What the customer's CI would have done before the agent runs."""
        env = {**os.environ, "SONAR_TOKEN": "scan-token", "PYTHONHASHSEED": "0"}
        checkout = self.tmp / "ci"
        git("clone", "-q", str(self.bare), str(checkout), cwd=self.tmp)
        self.projects["ci"] = []
        settings = self.tmp / "ci.properties"
        settings.write_text(
            f"sonar.projectBaseDir={checkout}\nsonar.projectKey=ci\n"
            f"sonar.host.url=http://127.0.0.1:{self.http}/sonar\n"
            f"sonar.scanner.metadataFilePath={self.tmp / 'ci.txt'}\n"
        )
        subprocess.run(
            [str(self.scanner), f"-Dproject.settings={settings}"], env=env, check=True
        )
        text = json.dumps(self.projects.pop("ci")).replace('"ci', '"demo')
        self.projects["demo"] = json.loads(text)

    # --- GitHub ------------------------------------------------------------

    def _github(self, method: str, path: str, body: bytes) -> tuple[int, Json]:
        data = json.loads(body) if body else {}
        repo = f"/repos/{SLUG}"
        if path == "/user":
            return 200, {"login": "remedy-bot"}
        if path == f"{repo}/git/ref/heads/main":
            return 200, {"object": {"sha": self.head("main")}}
        if path.startswith(f"{repo}/contents/"):
            return 404, {"message": "Not Found"}
        if path == f"{repo}/pulls" and method == "GET":
            return 200, self.pulls
        if path.startswith(f"{repo}/git/commits/"):
            tree = git("rev-parse", path.rsplit("/", 1)[1] + "^{tree}", cwd=self.bare)
            return 200, {"tree": {"sha": tree}}
        if path == f"{repo}/git/blobs":
            raw = base64.b64decode(data["content"])
            sha = git("hash-object", "-w", "--stdin", cwd=self.bare, data=raw)
            return 201, {"sha": sha}
        if path == f"{repo}/git/trees":
            return 201, {"sha": self._tree(data)}
        if path == f"{repo}/git/commits":
            parent = data["parents"][0]
            args = ["commit-tree", data["tree"], "-p", parent, "-m", data["message"]]
            return 201, {"sha": git(*args, cwd=self.bare)}
        if path == f"{repo}/git/refs":
            if self.head(data["ref"]):
                return 422, {"message": "Reference already exists"}
            git("update-ref", data["ref"], data["sha"], cwd=self.bare)
            return 201, {}
        if path == f"{repo}/pulls" and self.refuse_pulls:
            return 422, {"message": "Validation Failed"}
        if path == f"{repo}/pulls":
            number = len(self.pulls) + 1
            pull = {
                "number": number,
                "html_url": f"https://gh/{number}",
                "state": "open",
                "merged_at": None,
                "body": data["body"],
                "title": data["title"],
                "draft": data["draft"],
                "user": {"login": "remedy-bot"},
                "head": {"ref": data["head"], "repo": {"full_name": SLUG}},
            }
            self.pulls.append(pull)
            return 201, pull
        if path == f"{repo}/issues":
            if method == "GET":
                return 200, self.issues
            author = {"login": "remedy-bot"}
            self.issues.append({"number": 900, "state": "open", "user": author, **data})
            return 201, {}
        if path == f"{repo}/issues/900":
            self.issues[0].update(data)
            return 200, {}
        if re.fullmatch(rf"{repo}/issues/\d+/labels", path):
            return 200, []
        return 404, {"message": f"no route {method} {path}"}

    # --- GitLab ------------------------------------------------------------

    def _gitlab(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        query: dict[str, str],
        body: bytes,
    ) -> None:
        method, data = handler.command, json.loads(body) if body else {}
        path = path.removeprefix("/api/v4")
        author = {"username": "project_7_bot_x"}
        if path == "/user":
            return _send(handler, 200, author)
        path = path.removeprefix(f"/projects/{SLUG}")
        if path == "/repository/branches/main":
            return _send(handler, 200, {"commit": {"id": self.head("main")}})
        if path.startswith("/repository/branches/") and method == "DELETE":
            branch = path.removeprefix("/repository/branches/")
            git("update-ref", "-d", f"refs/heads/{branch}", cwd=self.bare)
            return _send(handler, 204, None)
        if path.startswith("/repository/files/") and method == "HEAD":
            name = path.removeprefix("/repository/files/")
            entry = git("ls-tree", query["ref"], "--", name, cwd=self.bare).split()
            handler.send_response(200 if entry else 404)
            if entry:
                executable = str(entry[0] == "100755").lower()
                handler.send_header("X-Gitlab-Blob-Id", entry[2])
                handler.send_header("X-Gitlab-Execute-Filemode", executable)
            return handler.end_headers()
        if path == "/repository/commits":
            ref = f"refs/heads/{data['branch']}"
            if self.head(ref):
                text = f"A branch called '{data['branch']}' already exists."
                return _send(handler, 400, {"message": text})
            commit = self._gitlab_commit(data)
            git("update-ref", ref, commit, cwd=self.bare)
            reply = {"id": commit, "parent_ids": [data["start_sha"]]}
            return _send(handler, 201, reply)
        if path == "/merge_requests" and method == "POST":
            if self.refuse_pulls:
                return _send(handler, 409, {"message": ["refused"]})
            common = {"iid": len(self.pulls) + 1, "state": "opened", "author": author}
            project = {"source_project_id": 7, "target_project_id": 7}
            self.pulls.append({**common, **project, "web_url": "https://gl/1", **data})
            return _send(handler, 201, self.pulls[-1])
        if path == "/issues" and method == "POST":
            self.issues.append({"iid": 1, "author": author, **data})
            return _send(handler, 201, self.issues[-1])
        if path == "/issues/1" and method == "PUT":
            self.issues[0].update(data)
            return _send(handler, 200, self.issues[0])
        if path in ("/merge_requests", "/issues"):
            assert query["author_username"] == author["username"]
            return _send(handler, 200, self.pulls if "merge" in path else self.issues)
        return _send(handler, 404, {"message": f"404 {method} {path}"})

    def _gitlab_commit(self, data: dict[str, Json]) -> str:
        entries = []
        for action in data["actions"]:
            entry = {"path": action["file_path"], "mode": "0", "sha": "0" * 40}
            if action["action"] != "delete":
                raw = base64.b64decode(action["content"])
                entry["sha"] = git(
                    "hash-object", "-w", "--stdin", cwd=self.bare, data=raw
                )
                entry["mode"] = "100644"
            entries.append(entry)
        base = data["start_sha"]
        tree = self._tree({"base_tree": base, "tree": entries})
        args = ["commit-tree", tree, "-p", base, "-m", data["commit_message"]]
        return git(*args, cwd=self.bare)

    def _tree(self, data: dict[str, Json]) -> str:
        index = self.bare / "e2e.index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index), "HOME": str(self.tmp)}
        run = ["git", "--git-dir", str(self.bare)]
        subprocess.run([*run, "read-tree", data["base_tree"]], env=env, check=True)
        lines = "".join(f"{e['mode']} {e['sha']}\t{e['path']}\n" for e in data["tree"])
        update = [*run, "update-index", "--index-info"]
        subprocess.run(update, env=env, input=lines.encode(), check=True)
        out = subprocess.run([*run, "write-tree"], env=env, check=True, stdout=-1)
        return out.stdout.decode().strip()

    def head(self, ref: str) -> str:
        done = subprocess.run(
            ["git", "--git-dir", str(self.bare), "rev-parse", "--verify", "-q", ref],
            capture_output=True,
        )
        return done.stdout.decode().strip()

    def show(self, branch: str, path: str) -> str:
        return git("show", f"{branch}:{path}", cwd=self.bare)

    def changed_files(self, branch: str) -> list[str]:
        args = ("diff", "--name-only", "main", branch)
        return git(*args, cwd=self.bare).split()

    # --- model -------------------------------------------------------------

    def _llm(self, handler: BaseHTTPRequestHandler, data: dict[str, Json]) -> None:
        self.llm_requests.append(data)
        turn = sum(m["role"] == "assistant" for m in data["messages"])
        delta = self.reply(data, turn)
        reason = "tool_calls" if "tool_calls" in delta else "stop"
        usage = {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}
        chunks: list[dict[str, Json]] = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", **delta}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]},
            {"choices": [], "usage": usage},
        ]
        handler.send_response(200)
        handler.send_header("content-type", "text/event-stream")
        handler.end_headers()
        for chunk in chunks:
            event = {"id": "c", "object": "chat.completion.chunk", "model": "m"}
            text = json.dumps({**event, "created": 1, **chunk})
            handler.wfile.write(f"data: {text}\n\n".encode())
        handler.wfile.write(b"data: [DONE]\n\n")


def _no_reply(_data: dict[str, Json], _turn: int) -> dict[str, Json]:
    raise AssertionError("the model must not be called")


def call(tool: str, /, **arguments: Json) -> dict[str, Json]:
    function = {"name": tool, "arguments": json.dumps(arguments)}
    one = {"index": 0, "id": f"call_{tool}", "type": "function", "function": function}
    return {"content": None, "tool_calls": [one]}


def _send(handler: BaseHTTPRequestHandler, status: int, reply: Json) -> None:
    payload = b"" if reply is None else json.dumps(reply).encode()
    handler.send_response(status)
    handler.send_header("content-type", "application/json")
    handler.send_header("content-length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)
