"""Credentials for GitHub: a static token, or a GitHub App installation token.

An installation token is narrowed to one repository and to the permissions the
agent needs. Tokens are cached per (repository, issues) and renewed five minutes
before they expire. Nothing here logs or returns a credential except to its caller.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

import httpx
import jwt

from remedy.config.secrets import Secret, read_secret, require_secret
from remedy.core.ports import RemedyError
from remedy.vcs.errors import VcsError
from remedy.vcs.http import API_VERSION, Api, as_dict

RENEW_MARGIN_SECONDS: Final = 300.0
JWT_LIFETIME_SECONDS: Final = 540  # GitHub accepts at most ten minutes
_JSON: Final = "application/vnd.github+json"


@dataclass(frozen=True, repr=False)
class AppCredentials:
    app_id: str
    installation_id: int
    private_key: str

    def __repr__(self) -> str:
        return (
            f"AppCredentials(app_id={self.app_id!r}, "
            f"installation_id={self.installation_id}, private_key='***')"
        )

    __str__ = __repr__


class TokenProvider:
    def __init__(
        self,
        *,
        token: str | None = None,
        app: AppCredentials | None = None,
        api_url: str = "https://api.github.com",
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if (token is None) == (app is None):
            raise VcsError(
                "give exactly one of a static token or GitHub App credentials"
            )
        self._static = token
        self._app = app
        self._api = Api(api_url, transport=transport, clock=clock)
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, bool], tuple[str, float]] = {}

    @classmethod
    def from_secrets(
        cls,
        *,
        api_url: str = "https://api.github.com",
        transport: httpx.BaseTransport | None = None,
    ) -> TokenProvider:
        """App wins when all three app secrets are set. A partial set is an error."""
        app_values = {
            name: read_secret(name)
            for name in (
                Secret.GITHUB_APP_ID,
                Secret.GITHUB_APP_INSTALLATION_ID,
                Secret.GITHUB_APP_KEY,
            )
        }
        present = [name for name, value in app_values.items() if value]
        if present and len(present) != len(app_values):
            raise RemedyError(
                "GitHub App needs GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID and "
                "GITHUB_APP_KEY together"
            )
        if len(present) == len(app_values):
            try:
                installation = int(str(app_values[Secret.GITHUB_APP_INSTALLATION_ID]))
            except ValueError:
                raise RemedyError(
                    "GITHUB_APP_INSTALLATION_ID must be an integer"
                ) from None
            app = AppCredentials(
                app_id=str(app_values[Secret.GITHUB_APP_ID]),
                installation_id=installation,
                private_key=str(app_values[Secret.GITHUB_APP_KEY]),
            )
            return cls(app=app, api_url=api_url, transport=transport)
        return cls(
            token=require_secret(Secret.GITHUB_TOKEN),
            api_url=api_url,
            transport=transport,
        )

    @property
    def kind(self) -> Literal["app", "token"]:
        return "app" if self._app is not None else "token"

    def identity_headers(self) -> dict[str, str]:
        """Headers that identify the bot itself: the App JWT, or the static token."""
        return {
            "Authorization": f"Bearer {self._identity_credential()}",
            "Accept": _JSON,
            "X-GitHub-Api-Version": API_VERSION,
        }

    def token_for(self, repo: str, *, issues: bool = False) -> str:
        """A credential for one repository. ``issues`` adds issues:write (App only)."""
        if self._static is not None:
            return self._static
        if self._app is None:  # pragma: no cover - guarded by __init__
            raise VcsError("no credentials configured")
        key = (repo, issues)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and self._clock() < cached[1] - RENEW_MARGIN_SECONDS:
                return cached[0]
            token, expires_at = self._mint(repo, issues)
            self._cache[key] = (token, expires_at)
            return token

    def _identity_credential(self) -> str:
        if self._static is not None:
            return self._static
        return self._app_jwt()

    def _app_jwt(self) -> str:
        if self._app is None:  # pragma: no cover
            raise VcsError("no App credentials configured")
        now = int(self._clock())
        claims = {
            "iat": now - 60,
            "exp": now + JWT_LIFETIME_SECONDS,
            "iss": self._app.app_id,
        }
        return str(jwt.encode(claims, self._app.private_key, algorithm="RS256"))

    def _mint(self, repo: str, issues: bool) -> tuple[str, float]:
        if self._app is None:  # pragma: no cover
            raise VcsError("no App credentials configured")
        permissions: dict[str, str] = {"contents": "write", "pull_requests": "write"}
        if issues:
            permissions["issues"] = "write"
        body = {
            "repositories": [repo.split("/", 1)[-1]],
            "permissions": permissions,
        }
        response = self._api.request(
            "POST",
            f"/app/installations/{self._app.installation_id}/access_tokens",
            headers=self.identity_headers(),
            body=body,
        )
        data = as_dict(self._api.json_of(response))
        expires = datetime.fromisoformat(str(data["expires_at"]).replace("Z", "+00:00"))
        return str(data["token"]), expires.timestamp()
