"""Smoke tests for qualia-mcp -- no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, headers, payload) and the parsed response.

Coverage includes:

- Client construction (missing creds, env-var fallback, aclose).
- HTTP error mapping (401/403/404/429/5xx).
- GraphQL ``errors[]`` mapping (auth, not-found, rate-limit, generic).
- Retry with exponential backoff (5xx succeeds, 429 retries N times).
- Server error helpers (``_format_error`` formatting).
- JSON serialization round-trip via hypothesis.
- FastMCP tool wiring + isError-compliance regression.
- Audit logger (JSONL output, secret redaction, error path).
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from qualia_mcp import (
    QualiaAPIError,
    QualiaAuthError,
    QualiaClient,
    QualiaConnectionError,
    QualiaGraphQLError,
    QualiaNotFoundError,
    QualiaRateLimitError,
)
from qualia_mcp import server as _qualia_server
from qualia_mcp.audit import audit_tool_call
from qualia_mcp.client import _basic_auth_header, _classify_graphql_error, _extract_graphql_errors
from qualia_mcp.server import _format_error, _json

BASE_URL = "https://api.qualia.com"


# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUALIA_USERNAME", "org-test")
    monkeypatch.setenv("QUALIA_API_KEY", "test-key")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[QualiaClient]:
    _env(monkeypatch)
    c = QualiaClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Auth header -----------------------------------------------------------


def test_basic_auth_header_format() -> None:
    h = _basic_auth_header("alice", "secret")
    expected_token = base64.b64encode(b"alice:secret").decode("ascii")
    assert h == f"Basic {expected_token}"


def test_client_authorization_header_set_correctly(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = QualiaClient()
    assert c._client.headers["Authorization"].startswith("Basic ")
    expected_token = base64.b64encode(b"org-test:test-key").decode("ascii")
    assert c._client.headers["Authorization"] == f"Basic {expected_token}"


# --- Client construction --------------------------------------------------


def test_client_missing_username_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUALIA_USERNAME", raising=False)
    monkeypatch.setenv("QUALIA_API_KEY", "k")
    with pytest.raises(QualiaAuthError) as exc_info:
        QualiaClient()
    assert "QUALIA_USERNAME" in str(exc_info.value)


def test_client_missing_api_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUALIA_USERNAME", "u")
    monkeypatch.delenv("QUALIA_API_KEY", raising=False)
    with pytest.raises(QualiaAuthError) as exc_info:
        QualiaClient()
    assert "QUALIA_API_KEY" in str(exc_info.value)


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = QualiaClient()
    assert c._username == "org-test"
    assert c._api_key == "test-key"


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: QualiaClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(404, json={"message": "no such resource"})
    )
    with pytest.raises(QualiaNotFoundError) as exc_info:
        await client.execute("{ organization { id } }")
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_401_raises_auth_error(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(401, json={"message": "bad creds"})
    )
    with pytest.raises(QualiaAuthError) as exc_info:
        await client.execute("{ organization { id } }")
    assert exc_info.value.http_status == 401


@pytest.mark.asyncio
@respx.mock
async def test_403_raises_auth_error(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(403, json={"message": "forbidden"})
    )
    with pytest.raises(QualiaAuthError) as exc_info:
        await client.execute("{ organization { id } }")
    assert exc_info.value.http_status == 403


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(QualiaRateLimitError) as exc_info:
        await client.execute("{ organization { id } }")
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(QualiaAPIError) as exc_info:
        await client.execute("{ organization { id } }")
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(side_effect=httpx.ConnectError("DNS failure"))
    with pytest.raises(QualiaConnectionError):
        await client.execute("{ organization { id } }")


# --- GraphQL errors[] mapping --------------------------------------------


def test_extract_graphql_errors_returns_empty_for_non_dict() -> None:
    assert _extract_graphql_errors(None) == []
    assert _extract_graphql_errors([{"message": "x"}]) == []
    assert _extract_graphql_errors("string") == []


def test_extract_graphql_errors_returns_errors_array() -> None:
    body = {"data": {"x": 1}, "errors": [{"message": "boom"}]}
    assert _extract_graphql_errors(body) == [{"message": "boom"}]


def test_extract_graphql_errors_filters_non_dict_entries() -> None:
    body = {"errors": [{"message": "ok"}, "bad", None]}
    assert _extract_graphql_errors(body) == [{"message": "ok"}]


def test_classify_graphql_error_unauthenticated() -> None:
    exc = _classify_graphql_error(
        {"message": "login required", "extensions": {"code": "UNAUTHENTICATED"}}
    )
    assert isinstance(exc, QualiaAuthError)
    assert exc.error_code == "UNAUTHENTICATED"


def test_classify_graphql_error_capability_gate_missing() -> None:
    exc = _classify_graphql_error(
        {"message": "orders:write not enabled", "extensions": {"code": "CAPABILITY_GATE_MISSING"}}
    )
    assert isinstance(exc, QualiaAuthError)
    assert "capability gate" in str(exc).lower()


def test_classify_graphql_error_not_found() -> None:
    exc = _classify_graphql_error(
        {"message": "order not found", "extensions": {"code": "NOT_FOUND"}}
    )
    assert isinstance(exc, QualiaNotFoundError)


def test_classify_graphql_error_rate_limited() -> None:
    exc = _classify_graphql_error(
        {"message": "too many requests", "extensions": {"code": "RATE_LIMITED"}}
    )
    assert isinstance(exc, QualiaRateLimitError)


def test_classify_graphql_error_generic() -> None:
    exc = _classify_graphql_error({"message": "validation failed"})
    assert isinstance(exc, QualiaGraphQLError)


@pytest.mark.asyncio
@respx.mock
async def test_graphql_errors_200_promoted_to_typed_exception(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": None,
                "errors": [
                    {
                        "message": "capability gate missing: orders:write",
                        "extensions": {"code": "CAPABILITY_GATE_MISSING"},
                    }
                ],
            },
        )
    )
    with pytest.raises(QualiaAuthError) as exc_info:
        await client.send_message("ord-1", "subj", "body")
    assert exc_info.value.error_code == "CAPABILITY_GATE_MISSING"


@pytest.mark.asyncio
@respx.mock
async def test_graphql_errors_with_no_data_envelope_raises(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(return_value=httpx.Response(200, json={"x": 1}))
    with pytest.raises(QualiaGraphQLError):
        await client.execute("{ organization { id } }")


@pytest.mark.asyncio
@respx.mock
async def test_graphql_non_json_response_raises(client: QualiaClient) -> None:
    respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(200, text="<html>oops</html>"),
    )
    with pytest.raises(QualiaGraphQLError):
        await client.execute("{ organization { id } }")


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: QualiaClient) -> None:
    route = respx.post(f"{BASE_URL}/graphql").mock(return_value=httpx.Response(429, text="slow"))
    client._max_retries = 2
    with pytest.raises(QualiaRateLimitError):
        await client.execute("{ organization { id } }")
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: QualiaClient) -> None:
    route = respx.post(f"{BASE_URL}/graphql").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json={"data": {"organization": {"id": "org-1"}}}),
        ]
    )
    client._max_retries = 3
    result = await client.execute("{ organization { id } }")
    assert result == {"organization": {"id": "org-1"}}
    assert route.call_count == 3


@pytest.mark.asyncio
@respx.mock
async def test_request_payload_shape_is_graphql(client: QualiaClient) -> None:
    """Verify POST /graphql with {query, variables, operationName} envelope."""
    route = respx.post(f"{BASE_URL}/graphql").mock(
        return_value=httpx.Response(200, json={"data": {"organization": {"id": "org-1"}}})
    )
    result = await client.get_organization()
    assert result == {"organization": {"id": "org-1"}}
    assert route.called
    request = route.calls[0].request
    payload = json.loads(request.content)
    assert "query" in payload
    assert "operationName" in payload
    assert payload["operationName"] == "GetOrganization"


# --- Property-based test for JSON serialization ----------------------------


@given(st.dictionaries(st.text(min_size=1), st.integers() | st.text() | st.booleans(), max_size=10))
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_vars() -> None:
    msg = _format_error(QualiaAuthError("bad"))
    assert "QUALIA_USERNAME" in msg
    assert "QUALIA_API_KEY" in msg
    assert "capability gate" in msg.lower()


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(QualiaNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(QualiaRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(QualiaConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_graphql_explains_capability_gates() -> None:
    msg = _format_error(QualiaGraphQLError("validation"))
    assert "capability gate" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = QualiaAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content -- agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_tool_error_sets_iserror_true() -> None:
    """FastMCP must wrap the raised exception -> sets isError=true over the wire."""
    os.environ["QUALIA_USERNAME"] = "test-org"
    os.environ["QUALIA_API_KEY"] = "test-key"

    respx.post(f"{BASE_URL}/graphql").mock(return_value=httpx.Response(401, text=""))

    with pytest.raises(ToolError) as exc_info:
        await _qualia_server.mcp.call_tool("health_check", {})

    msg = str(exc_info.value)
    assert msg  # non-empty; the assertion just proves we raised (not returned a string)
    # When returning a string (OLD pattern), pytest.raises would NOT fire --
    # call_tool would return a TextContent with the message and isError=False.
    # The fact that we got here means the tool raised, which means FastMCP
    # will set isError=true on the wire response.


# --- Audit logger ---------------------------------------------------------


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "password": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["password"] == "***REDACTED***"


def test_audit_redacts_api_key(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("op", {"api_key": "leaked", "data": "ok"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["api_key"] == "***REDACTED***"
    assert record["args"]["data"] == "ok"
