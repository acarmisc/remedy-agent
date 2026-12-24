"""Errors raised by the VCS adapters. Messages never carry credentials."""

from __future__ import annotations

from remedy.core.ports import RemedyError


class VcsError(RemedyError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class NotFoundError(VcsError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


class RateLimitedError(VcsError):
    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after = retry_after
