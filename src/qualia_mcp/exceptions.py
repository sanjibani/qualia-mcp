"""Qualia exceptions -- typed hierarchy with structured context.

Pattern: stripe-python / boto3 -- every error carries structured fields
(http_status, error_code, request_id) so callers can branch on cause, not
just message text. The base class is never raised directly.

Two distinct error shapes from Qualia:

- **HTTP errors** (401, 403, 404, 429, 5xx) -- standard response codes, raised
  from the client when the transport fails.
- **GraphQL errors[]** (returned as 200 OK with an ``errors`` array) -- these
  are application-level validation / capability-gate / authentication
  failures. We promote them to typed exceptions so callers can branch on
  the same hierarchy.
"""

from __future__ import annotations

from typing import Any


class QualiaError(Exception):
    """Base exception for all Qualia client errors.

    Subclasses set a default ``http_status`` and may add their own structured
    fields. Never raise this directly -- raise the most specific subclass.
    """

    http_status: int | None = None

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        error_code: str | None = None,
        request_id: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status if http_status is not None else self.http_status
        self.error_code = error_code
        self.request_id = request_id
        self.body = body

    def __repr__(self) -> str:
        parts = [f"http_status={self.http_status!r}"]
        if self.error_code:
            parts.append(f"error_code={self.error_code!r}")
        if self.request_id:
            parts.append(f"request_id={self.request_id!r}")
        return f"{type(self).__name__}({', '.join(parts)})"


class QualiaAuthError(QualiaError):
    """401 (bad/expired credentials) or 403 (insufficient scope / capability gate).

    For GraphQL errors with extension code ``UNAUTHENTICATED``,
    ``UNAUTHORIZED``, ``FORBIDDEN``, ``PERMISSION_DENIED``, or
    ``CAPABILITY_GATE_MISSING``, this is the matching typed exception.
    """

    http_status = 401


class QualiaNotFoundError(QualiaError):
    """404 -- resource doesn't exist or you don't have access."""

    http_status = 404


class QualiaRateLimitError(QualiaError):
    """429 -- rate limit hit. Includes ``retry_after`` if the server sent one."""

    http_status = 429

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class QualiaGraphQLError(QualiaError):
    """200 OK with a non-empty GraphQL ``errors`` array that didn't match a
    more specific exception type (no recognized extension code).

    The full error entry is preserved in ``body`` for debugging.
    """

    http_status = 200


class QualiaAPIError(QualiaError):
    """5xx or other non-2xx response that wasn't caught by a more specific
    exception. Caller may retry after a backoff."""

    http_status = 500


class QualiaConnectionError(QualiaError):
    """Network-level failure (DNS, TCP, TLS). Distinct from HTTP errors so
    callers can retry transient connectivity issues."""

    http_status = None
