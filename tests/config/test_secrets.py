from __future__ import annotations

from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from remedy.config.secrets import Secret, read_secret, require_secret
from remedy.core.ports import RemedyError

NAME = "REMEDY_SONAR_TOKEN"


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for suffix in ("", "_FILE", "_SECRET_ID"):
        monkeypatch.delenv(NAME + suffix, raising=False)


class FakeManager:
    def __init__(self, answer: dict[str, Any] | Exception) -> None:
        self.answer = answer

    def get_secret_value(self, **_kwargs: str) -> dict[str, Any]:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _manager(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | Exception
) -> None:
    monkeypatch.setenv(f"{NAME}_SECRET_ID", "arn:secret")
    monkeypatch.setattr(boto3, "client", lambda _name: FakeManager(answer))


def test_the_file_wins_and_is_read_again_after_a_rotation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = tmp_path / "token"
    file.write_text("first\n")
    monkeypatch.setenv(NAME, "plain")
    _manager(monkeypatch, {"SecretString": "managed"})
    monkeypatch.setenv(f"{NAME}_FILE", str(file))
    assert read_secret(Secret.SONAR_READ) == "first"
    file.write_text("second")
    assert read_secret(Secret.SONAR_READ) == "second"


@pytest.mark.parametrize("content", [None, b"", b" \n"])
def test_a_broken_file_never_falls_back_to_another_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: bytes | None
) -> None:
    file = tmp_path / "token"
    if content is not None:
        file.write_bytes(content)
    monkeypatch.setenv(NAME, "plain")
    monkeypatch.setenv(f"{NAME}_FILE", str(file))
    with pytest.raises(RemedyError, match="FILE"):
        read_secret(Secret.SONAR_READ)


def test_a_file_that_is_not_text_does_not_leak_through_the_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = tmp_path / "token"
    file.write_bytes(b"s3cret\xff")
    monkeypatch.setenv(f"{NAME}_FILE", str(file))
    with pytest.raises(RemedyError, match="not UTF-8") as info:
        read_secret(Secret.SONAR_READ)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_secrets_manager_comes_before_the_plain_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(NAME, "plain")
    _manager(monkeypatch, {"SecretString": " managed\n"})
    assert read_secret(Secret.SONAR_READ) == "managed"


@pytest.mark.parametrize(
    "answer",
    [
        {"SecretString": ""},
        {"SecretBinary": b"x"},
        ClientError({"Error": {"Code": "AccessDenied"}}, "GetSecretValue"),
    ],
)
def test_secrets_manager_failures_are_errors(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | Exception
) -> None:
    monkeypatch.setenv(NAME, "plain")
    _manager(monkeypatch, answer)
    with pytest.raises(RemedyError, match="SECRET_ID"):
        read_secret(Secret.SONAR_READ)


def test_a_missing_secret_is_an_error_only_when_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(NAME, "  ")
    assert read_secret(Secret.SONAR_READ) is None
    with pytest.raises(RemedyError, match=NAME):
        require_secret(Secret.SONAR_READ)
