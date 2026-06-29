"""Async client for Qualia's GraphQL API.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.
- **GraphQL error mapping** -- Qualia returns 200 OK with an ``errors`` array
  in the response body; we promote those to typed exceptions so agents can
  branch on the failure cause instead of message text.

Auth: basic HTTP (username + API key) per Qualia's API spec. See
https://www.qualia.com/qualia-api/ for capability-gate requirements.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import random
import time
from typing import Any

import httpx
import structlog

from . import __version__
from .exceptions import (
    QualiaAPIError,
    QualiaAuthError,
    QualiaConnectionError,
    QualiaError,
    QualiaGraphQLError,
    QualiaNotFoundError,
    QualiaRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://api.qualia.com"
DEFAULT_TIMEOUT = 30.0
GRAPHQL_PATH = "/graphql"

# Connection pool sizing -- httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status -> exception dispatch --------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.


from collections.abc import Callable  # noqa: E402  (placed here for top-down readability)


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"Qualia resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"Qualia rejected the request (HTTP {r.status_code}). "
        "Check QUALIA_USERNAME and QUALIA_API_KEY. "
        "Verify the capability gates are enabled for your organization."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "Qualia rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"Qualia server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[QualiaError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, QualiaNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), QualiaAuthError, _msg_auth),
    (lambda c: c == 429, QualiaRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, QualiaAPIError, _msg_server_error),
]


# --- GraphQL error helpers -------------------------------------------------


def _extract_graphql_errors(body: Any) -> list[dict[str, Any]]:
    """Pull the GraphQL ``errors`` array from a response body.

    Per the GraphQL spec, errors come back as ``[{"message": ..., "extensions": ...}]``
    even on 200 OK. We map each entry to a typed exception so the agent can
    distinguish authentication failures, validation errors, etc.
    """
    if isinstance(body, dict):
        errs = body.get("errors")
        if isinstance(errs, list):
            return [e for e in errs if isinstance(e, dict)]
    return []


def _classify_graphql_error(err: dict[str, Any]) -> QualiaError:
    """Map a single GraphQL error entry to the closest typed exception."""
    msg = str(err.get("message", "unknown GraphQL error"))
    ext = err.get("extensions")
    code = ""
    if isinstance(ext, dict):
        code = str(ext.get("code", "")).upper()
    # Map common GraphQL extension codes to typed exceptions.
    if code in {"UNAUTHENTICATED", "UNAUTHORIZED"}:
        return QualiaAuthError(
            f"Qualia GraphQL auth error: {msg}",
            error_code=code or None,
        )
    if code in {"NOT_FOUND", "RESOURCE_NOT_FOUND"}:
        return QualiaNotFoundError(
            f"Qualia GraphQL not found: {msg}",
            error_code=code or None,
        )
    if code in {"RATE_LIMITED", "TOO_MANY_REQUESTS"}:
        return QualiaRateLimitError(
            f"Qualia GraphQL rate limit: {msg}",
            error_code=code or None,
        )
    if code in {"FORBIDDEN", "PERMISSION_DENIED", "CAPABILITY_GATE_MISSING"}:
        return QualiaAuthError(
            f"Qualia capability gate missing or forbidden: {msg}",
            error_code=code or None,
        )
    return QualiaGraphQLError(
        f"Qualia GraphQL error: {msg}",
        error_code=code or None,
        body=err,
    )


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


def _basic_auth_header(username: str, api_key: str) -> str:
    """Build the ``Authorization: Basic ...`` header for Qualia API auth."""
    token = base64.b64encode(f"{username}:{api_key}".encode()).decode("ascii")
    return f"Basic {token}"


class QualiaClient:
    """Async client for Qualia's GraphQL API.

    Auth scheme: basic HTTP, where the username is the organization identifier
    and the API key is the secret key issued by Qualia. Reach out to
    ``partners@qualia.com`` to enable capability gates for the actions you
    need (order placement, messaging, document exchange, analytics).
    """

    def __init__(
        self,
        username: str | None = None,
        api_key: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        username = username or os.environ.get("QUALIA_USERNAME")
        api_key = api_key or os.environ.get("QUALIA_API_KEY")

        if not username:
            raise QualiaAuthError("Qualia credentials missing. Set QUALIA_USERNAME.")
        if not api_key:
            raise QualiaAuthError("Qualia credentials missing. Set QUALIA_API_KEY.")

        assert username is not None
        assert api_key is not None
        self._username: str = username
        self._api_key: str = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries
        self._auth_header = _basic_auth_header(username, api_key)

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"qualia-mcp/{__version__}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": self._auth_header,
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> QualiaClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- GraphQL execution ---------------------------------------------------

    async def execute(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        operation_name: str | None = None,
    ) -> dict[str, Any]:
        """Issue a GraphQL request and return the parsed ``data`` envelope.

        Raises the most-specific typed exception on failure:

        - 401/403 -> ``QualiaAuthError``
        - 404 -> ``QualiaNotFoundError``
        - 429 -> ``QualiaRateLimitError`` (honors ``Retry-After``)
        - 5xx -> ``QualiaAPIError``
        - GraphQL ``errors[]`` array -> ``QualiaGraphQLError`` (or a more
          specific subclass if the extension code matches)
        - Network failure -> ``QualiaConnectionError``
        """
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables
        if operation_name:
            payload["operationName"] = operation_name

        last_exc: QualiaError | None = None
        for attempt in range(self._max_retries + 1):
            log.info(
                "request.start",
                path=GRAPHQL_PATH,
                operation=operation_name,
                attempt=attempt,
            )
            t0 = time.monotonic()
            try:
                response = await self._client.post(GRAPHQL_PATH, json=payload)
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    path=GRAPHQL_PATH,
                    operation=operation_name,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise QualiaConnectionError(
                    f"Network failure calling Qualia: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                path=GRAPHQL_PATH,
                operation=operation_name,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    path=GRAPHQL_PATH,
                    operation=operation_name,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            # 2xx -- parse and check for GraphQL errors[] in the body.
            if 200 <= response.status_code < 300:
                body = _safe_json_or_text(response)
                if isinstance(body, dict):
                    gql_errs = _extract_graphql_errors(body)
                    if gql_errs:
                        # Promote first GraphQL error to typed exception.
                        raise _classify_graphql_error(gql_errs[0])
                    data = body.get("data")
                    if isinstance(data, dict):
                        return data
                    # 200 OK but no data envelope -- treat as API error.
                    raise QualiaGraphQLError(
                        "Qualia returned 200 OK with no `data` envelope",
                        body=body,
                    )
                raise QualiaGraphQLError(
                    "Qualia returned 200 OK with non-JSON body",
                    body=body,
                )

            try:
                self._raise_for_status(response)
            except QualiaRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (QualiaAPIError, QualiaAuthError, QualiaNotFoundError):
                raise
            except QualiaError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None  # pragma: no cover
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception."""
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        # Promote GraphQL errors[] on non-2xx as well (some providers return 4xx/5xx with errors[]).
        if isinstance(body, dict):
            gql_errs = _extract_graphql_errors(body)
            if gql_errs:
                exc = _classify_graphql_error(gql_errs[0])
                # Attach request_id so the user can quote it in support tickets.
                if hasattr(exc, "request_id"):
                    exc.request_id = request_id
                raise exc

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is QualiaRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise QualiaAPIError(
            f"Qualia returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Resource methods ---------------------------------------------------
    #
    # High-level GraphQL operations grouped by Qualia resource:
    #   - orders:        list, get, create
    #   - messages:      list, send
    #   - documents:     list, fetch
    #   - organization:  get_self, list_authorized_organizations
    #
    # Each method wraps an `execute()` call with a typed query and returns
    # the parsed `data` dict (callers JSON-serialize as needed).

    async def health_check(self) -> dict[str, Any]:
        """Sanity-check credentials + connectivity via a minimal introspection query.

        Hits the GraphQL endpoint with a query that requires only base
        authentication (no capability gates). Returns a small dict so callers
        can branch on the result.
        """
        return await self.execute(
            query="{ __typename }",
            operation_name="HealthCheck",
        )

    async def get_organization(self) -> dict[str, Any]:
        """Return the authenticated organization.

        Requires the ``organization:read`` capability gate.
        """
        return await self.execute(
            query=("{ organization { id name displayName } }"),
            operation_name="GetOrganization",
        )

    async def list_orders(
        self,
        limit: int = 25,
        offset: int = 0,
        status: str | None = None,
    ) -> dict[str, Any]:
        """List title orders for the authenticated organization.

        Requires the ``orders:read`` capability gate.
        """
        variables: dict[str, Any] = {"limit": limit, "offset": offset}
        query_fields = " ".join(["id", "status", "createdAt", "updatedAt"])
        var_decls = ["$limit: Int", "$offset: Int"]
        call_args = ["limit: $limit", "offset: $offset"]
        if status is not None:
            variables["status"] = status
            var_decls.append("$status: OrderStatus")
            call_args.append("status: $status")
        query = (
            "query ListOrders("
            + ", ".join(var_decls)
            + ") { orders("
            + ", ".join(call_args)
            + ") { "
            + query_fields
            + " } }"
        )
        return await self.execute(query, variables=variables, operation_name="ListOrders")

    async def get_order(self, order_id: str) -> dict[str, Any]:
        """Return a single title order by id.

        Requires the ``orders:read`` capability gate.
        """
        return await self.execute(
            query=(
                "query GetOrder($id: ID!) { "
                "order(id: $id) { id status propertyAddress createdAt updatedAt } }"
            ),
            variables={"id": order_id},
            operation_name="GetOrder",
        )

    async def list_messages(self, order_id: str, limit: int = 25) -> dict[str, Any]:
        """List messages on a title order.

        Requires the ``messages:read`` capability gate.
        """
        return await self.execute(
            query=(
                "query ListMessages($orderId: ID!, $limit: Int) { "
                "messages(orderId: $orderId, limit: $limit) { "
                "id subject body createdAt author { id name } } }"
            ),
            variables={"orderId": order_id, "limit": limit},
            operation_name="ListMessages",
        )

    async def send_message(self, order_id: str, subject: str, body: str) -> dict[str, Any]:
        """Post a message on a title order.

        Requires the ``messages:write`` capability gate.
        """
        return await self.execute(
            query=(
                "mutation SendMessage($orderId: ID!, $subject: String!, $body: String!) { "
                "sendMessage(orderId: $orderId, subject: $subject, body: $body) { id } }"
            ),
            variables={"orderId": order_id, "subject": subject, "body": body},
            operation_name="SendMessage",
        )

    async def list_documents(self, order_id: str, limit: int = 25) -> dict[str, Any]:
        """List documents attached to a title order.

        Requires the ``documents:read`` capability gate.
        """
        return await self.execute(
            query=(
                "query ListDocuments($orderId: ID!, $limit: Int) { "
                "documents(orderId: $orderId, limit: $limit) { "
                "id name mimeType sizeBytes createdAt } }"
            ),
            variables={"orderId": order_id, "limit": limit},
            operation_name="ListDocuments",
        )


__all__ = ["QualiaClient"]
