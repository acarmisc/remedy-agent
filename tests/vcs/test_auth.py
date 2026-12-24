from __future__ import annotations

import threading

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from remedy.core.ports import RemedyError
from remedy.vcs.auth import AppCredentials, TokenProvider
from remedy.vcs.errors import VcsError
from tests.vcs.fake_github import FakeGitHub

REPO = "acme/app"


def _key() -> tuple[str, str]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        private.public_key()
        .public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        .decode()
    )
    return pem, public


def make_app_provider(fake: FakeGitHub, pem: str | None = None) -> TokenProvider:
    key = pem or _key()[0]
    return TokenProvider(
        app=AppCredentials(app_id="42", installation_id=77, private_key=key),
        transport=fake.transport(),
        clock=lambda: fake.now,
    )


def test_app_jwt_is_rs256_and_short_lived() -> None:
    pem, public = _key()
    fake = FakeGitHub()
    provider = make_app_provider(fake, pem)
    claims = jwt.decode(
        provider.identity_headers()["Authorization"].removeprefix("Bearer "),
        public,
        algorithms=["RS256"],
        options={"verify_exp": False},  # the fake clock is not wall-clock time
    )
    assert claims["iss"] == "42"
    assert claims["iat"] == int(fake.now) - 60
    assert claims["exp"] - claims["iat"] <= 600


def test_installation_token_is_narrowed_to_repo_and_permissions() -> None:
    fake = FakeGitHub()
    provider = make_app_provider(fake)
    assert provider.token_for(REPO) == "ghs_minted_1"
    body = fake.mint_bodies[0]
    assert body["repositories"] == ["app"]
    assert body["permissions"] == {"contents": "write", "pull_requests": "write"}


def test_issues_permission_only_when_asked() -> None:
    fake = FakeGitHub()
    provider = make_app_provider(fake)
    provider.token_for(REPO, issues=True)
    assert fake.mint_bodies[0]["permissions"]["issues"] == "write"


def test_token_is_cached_and_renewed_five_minutes_before_expiry() -> None:
    fake = FakeGitHub(expires_in_seconds=3600)
    provider = make_app_provider(fake)
    assert provider.token_for(REPO) == "ghs_minted_1"
    fake.now += 3000
    assert provider.token_for(REPO) == "ghs_minted_1"
    fake.now += 300  # now within five minutes of expiry
    assert provider.token_for(REPO) == "ghs_minted_2"
    assert fake.mint_count == 2


def test_concurrent_callers_mint_once() -> None:
    fake = FakeGitHub()
    provider = make_app_provider(fake)
    results: list[str] = []
    threads = [
        threading.Thread(target=lambda: results.append(provider.token_for(REPO)))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert fake.mint_count == 1
    assert set(results) == {"ghs_minted_1"}


def test_static_token_and_exactly_one_mode() -> None:
    assert TokenProvider(token="t").token_for(REPO) == "t"
    assert TokenProvider(token="t").kind == "token"
    with pytest.raises(VcsError):
        TokenProvider()
    with pytest.raises(VcsError):
        TokenProvider(token="t", app=AppCredentials("1", 2, "k"))


def test_app_credentials_repr_hides_the_key() -> None:
    creds = AppCredentials("42", 77, "-----BEGIN PRIVATE KEY-----secret")
    assert "secret" not in repr(creds)
    assert "secret" not in str(creds)


def test_from_secrets_app_wins_and_partial_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "REMEDY_GITHUB_APP_ID",
        "REMEDY_GITHUB_APP_INSTALLATION_ID",
        "REMEDY_GITHUB_APP_KEY",
        "REMEDY_GITHUB_TOKEN",
        "REMEDY_GITHUB_APP_ID_FILE",
        "REMEDY_GITHUB_APP_KEY_FILE",
        "REMEDY_GITHUB_APP_INSTALLATION_ID_FILE",
        "REMEDY_GITHUB_TOKEN_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REMEDY_GITHUB_TOKEN", "static")
    assert TokenProvider.from_secrets().kind == "token"
    monkeypatch.setenv("REMEDY_GITHUB_APP_ID", "42")
    with pytest.raises(RemedyError):
        TokenProvider.from_secrets()
    monkeypatch.setenv("REMEDY_GITHUB_APP_INSTALLATION_ID", "77")
    monkeypatch.setenv("REMEDY_GITHUB_APP_KEY", _key()[0])
    assert TokenProvider.from_secrets().kind == "app"
