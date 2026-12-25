"""Errors raised by the VCS adapters. Messages never carry credentials."""

from __future__ import annotations

from remedy.core.ports import RemedyError


class VcsError(RemedyError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code

    @property
    def refused(self) -> bool:
        return self.status_code in (400, 409, 413, 422)

    @property
    def outcome_unknown(self) -> bool:
        """No answer, or none that says whether the host did what was asked."""
        return self.status_code is None or self.status_code >= 500


class StoredDifferentlyError(VcsError):
    """The host changed the content of the commit, and will change it again."""

    refused = True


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
