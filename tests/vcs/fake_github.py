"""A stateful GitHub REST fake behind httpx.MockTransport. No network."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

SLUG = "acme/app"
TOKEN = "ghs_TEST_SECRET_TOKEN_1234"


@dataclass
class FakeGitHub:
    base_sha: str = "1" * 40
    refs: dict[str, str] = field(default_factory=dict)
    blobs: dict[str, bytes] = field(default_factory=dict)
    commits: list[dict[str, Any]] = field(default_factory=list)
    trees: list[dict[str, Any]] = field(default_factory=list)
    pulls: list[dict[str, Any]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    contents: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[tuple[str, str, Any]] = field(default_factory=list)
    fail_pull_once: Callable[[dict[str, Any]], httpx.Response | None] | None = None
    fail_labels: bool = False
    lose_answers: bool = False
    rate_limit_once: bool = False
    extra_link: str | None = None
    user_login: str = "remedy-bot"
    app_slug: str = "remedy-agent"
    mint_count: int = 0
    mint_bodies: list[dict[str, Any]] = field(default_factory=list)
    expires_in_seconds: int = 3600
    now: float = 1_700_000_000.0
    _seq: int = 100

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _json(
        self, status: int, data: Any, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        return httpx.Response(status, json=data, headers=headers)

    def _error(self, status: int, message: str) -> httpx.Response:
        return self._json(status, {"message": message})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body: Any = None
        if request.content and request.headers.get("content-type", "").startswith(
            "application/json"
        ):
            body = json.loads(request.content)
        self.requests.append((method, path, body))
        base = f"/repos/{SLUG}"

        if method == "POST" and path == "/app/installations/77/access_tokens":
            self.mint_count += 1
            self.mint_bodies.append(body)
            expires = self.now + self.expires_in_seconds
            from datetime import datetime

            iso = datetime.fromtimestamp(expires, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return self._json(
                201, {"token": f"ghs_minted_{self.mint_count}", "expires_at": iso}
            )
        if method == "GET" and path == "/app":
            return self._json(200, {"id": 9, "slug": self.app_slug})
        if method == "GET" and path == "/user":
            return self._json(200, {"login": self.user_login, "id": 5})

        if (
            self.rate_limit_once
            and method == "GET"
            and path == f"{base}/git/ref/heads/main"
        ):
            self.rate_limit_once = False
            return self._json(429, {"message": "slow down"}, {"retry-after": "1"})
        if method == "GET" and path == f"{base}/git/ref/heads/main":
            return self._json(200, {"object": {"sha": self.base_sha}})
        if method == "GET" and path.startswith(f"{base}/git/commits/"):
            return self._json(200, {"tree": {"sha": "2" * 40}})
        if method == "POST" and path == f"{base}/git/blobs":
            data = _b64(body["content"])
            sha = hashlib.sha1(data, usedforsecurity=False).hexdigest()
            self.blobs[sha] = data
            return self._json(201, {"sha": sha})
        if method == "POST" and path == f"{base}/git/trees":
            self.trees.append(body)
            return self._json(
                201,
                {
                    "sha": hashlib.sha1(
                        json.dumps(body).encode(), usedforsecurity=False
                    ).hexdigest()
                },
            )
        if method == "POST" and path == f"{base}/git/commits":
            self.commits.append(body)
            return self._json(201, {"sha": f"{self._next():040x}"})
        if method == "POST" and path == f"{base}/git/refs":
            ref = body["ref"]
            if ref in self.refs:
                return self._error(422, "Reference already exists")
            self.refs[ref] = body["sha"]
            if self.lose_answers:
                raise httpx.ReadTimeout("lost")
            return self._json(201, {"ref": ref})
        if method == "GET" and path.startswith(f"{base}/git/ref/"):
            ref_sha = self.refs.get("refs/" + path[len(f"{base}/git/ref/") :])
            if ref_sha is None:
                return self._error(404, "Not Found")
            return self._json(200, {"object": {"sha": ref_sha}})
        if method == "DELETE" and path.startswith(f"{base}/git/refs/"):
            self.refs.pop("refs/heads/" + path[len(f"{base}/git/refs/heads/") :], None)
            return httpx.Response(204)
        if method == "POST" and path == f"{base}/pulls":
            if self.fail_pull_once is not None:
                failure = self.fail_pull_once(body)
                if failure is not None:
                    return failure
            number = self._next()
            pull = {
                "number": number,
                "html_url": f"https://github.com/{SLUG}/pull/{number}",
                "state": "open",
                "merged_at": None,
                "closed_at": None,
                "body": body["body"],
                "draft": body["draft"],
                "user": {"login": self.user_login},
                "head": {"ref": body["head"], "repo": {"full_name": SLUG}},
            }
            self.pulls.append(pull)
            if self.lose_answers:
                raise httpx.ReadTimeout("lost")
            return self._json(201, pull)
        if method == "POST" and path.endswith("/labels"):
            if self.fail_labels:
                return self._error(500, "labels down")
            return self._json(200, [])
        if method == "GET" and path == f"{base}/pulls":
            headers = {}
            if self.extra_link:
                headers["link"] = f'<{self.extra_link}>; rel="next"'
            return self._json(200, self.pulls, headers)
        if method == "GET" and path == f"{base}/issues":
            creator = parse_qs(urlsplit(str(request.url)).query).get("creator", [""])[0]
            found = [i for i in self.issues if i["user"]["login"] == creator]
            return self._json(200, found)
        if method == "POST" and path == f"{base}/issues":
            issue = {
                "number": self._next(),
                "title": body["title"],
                "body": body["body"],
                "user": {"login": self.user_login},
            }
            self.issues.append(issue)
            return self._json(201, issue)
        if method == "PATCH" and path.startswith(f"{base}/issues/"):
            number = int(path.rsplit("/", 1)[1])
            for issue in self.issues:
                if issue["number"] == number:
                    issue["body"] = body["body"]
                    return self._json(200, issue)
            return self._error(404, "Not Found")
        if path.startswith(f"{base}/contents/"):
            name = path[len(f"{base}/contents/") :]
            entry = self.contents.get(name)
            if entry is None:
                return self._error(404, "Not Found")
            if request.headers.get("accept") == "application/vnd.github.raw":
                return httpx.Response(200, content=entry["raw"])
            return self._json(200, {k: v for k, v in entry.items() if k != "raw"})
        return self._error(404, f"no fake route for {method} {path}")


def _b64(text: str) -> bytes:
    import base64

    return base64.b64decode(text)
