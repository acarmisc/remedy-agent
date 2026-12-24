"""Credentials come from files, or from the environment for local use.

`REMEDY_<NAME>_FILE` wins over `REMEDY_<NAME>`. Files are read on every call, so a
rotated Kubernetes or Key Vault mount is picked up without a restart.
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
    LLM_API_KEY = "LLM_API_KEY"
    API_TOKEN = "API_TOKEN"  # noqa: S105


def read_secret(name: Secret) -> str | None:
    file = os.environ.get(f"REMEDY_{name.value}_FILE")
    if file:
        try:
            value = Path(file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RemedyError(f"cannot read REMEDY_{name.value}_FILE") from exc
        if not value:
            raise RemedyError(f"REMEDY_{name.value}_FILE is empty")
        return value
    return os.environ.get(f"REMEDY_{name.value}", "").strip() or None


def require_secret(name: Secret) -> str:
    value = read_secret(name)
    if value is None:
        raise RemedyError(f"set REMEDY_{name.value}_FILE or REMEDY_{name.value}")
    return value
