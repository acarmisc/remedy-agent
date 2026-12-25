"""Where credentials come from. The first that is set wins:

1. `REMEDY_<NAME>_FILE`: a file, for Kubernetes and Key Vault mounts.
2. `REMEDY_<NAME>_SECRET_ID`: an AWS Secrets Manager id or ARN, for AgentCore, which
   cannot mount secrets.
3. `REMEDY_<NAME>`: the value itself, for local use.

Nothing is cached, so rotation needs no restart.
"""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path

from remedy.core.ports import RemedyError


class Secret(StrEnum):
    SONAR_READ = "SONAR_TOKEN"
    SONAR_SCAN = "SONAR_SCAN_TOKEN"
    GITHUB_TOKEN = "GITHUB_TOKEN"  # noqa: S105
    GITHUB_APP_ID = "GITHUB_APP_ID"
    GITHUB_APP_INSTALLATION_ID = "GITHUB_APP_INSTALLATION_ID"
    GITHUB_APP_KEY = "GITHUB_APP_KEY"
    GITLAB_TOKEN = "GITLAB_TOKEN"  # noqa: S105
    LLM_API_KEY = "LLM_API_KEY"
    API_TOKEN = "API_TOKEN"  # noqa: S105


def read_secret(name: Secret) -> str | None:
    file = os.environ.get(f"REMEDY_{name.value}_FILE")
    if file:
        try:
            value = Path(file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RemedyError(f"cannot read REMEDY_{name.value}_FILE") from exc
        except UnicodeDecodeError:
            # Not chained: this exception holds the bytes of the secret.
            raise RemedyError(f"REMEDY_{name.value}_FILE is not UTF-8 text") from None
        if not value:
            raise RemedyError(f"REMEDY_{name.value}_FILE is empty")
        return value
    secret_id = os.environ.get(f"REMEDY_{name.value}_SECRET_ID")
    if secret_id:
        return _from_secrets_manager(name, secret_id)
    return os.environ.get(f"REMEDY_{name.value}", "").strip() or None


def _from_secrets_manager(name: Secret, secret_id: str) -> str:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        response = boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)
    except (BotoCoreError, ClientError) as exc:
        raise RemedyError(
            f"cannot read REMEDY_{name.value}_SECRET_ID: {type(exc).__name__}"
        ) from exc
    value = str(response.get("SecretString", "")).strip()
    if not value:
        raise RemedyError(f"REMEDY_{name.value}_SECRET_ID holds no string value")
    return value


def require_secret(name: Secret) -> str:
    value = read_secret(name)
    if value is None:
        raise RemedyError(
            f"set REMEDY_{name.value}_FILE, REMEDY_{name.value}_SECRET_ID or "
            f"REMEDY_{name.value}"
        )
    return value
