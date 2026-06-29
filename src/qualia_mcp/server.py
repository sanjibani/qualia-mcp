"""Qualia MCP server.

Exposes Qualia's GraphQL API as MCP tools so Claude / Cursor / any MCP client
can read and write title-production resources (orders, messages, documents).

Quick start:
    pip install -e .
    export QUALIA_USERNAME=your-org-id
    export QUALIA_API_KEY=your-secret-key
    qualia-mcp

Auth: basic HTTP (organization id + secret key). Capability gates must be
enabled on your organization before write tools can succeed. Contact
``partners@qualia.com`` to request gate access.

Wire-protocol note: every tool raises on failure (instead of returning the
error string as content). FastMCP's `_make_error_result` translates that
into a wire-level ``isError=true`` so the agent can distinguish a tool
failure from a successful response.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import QualiaClient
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


def _format_error(e: Exception) -> str:
    """Render any Qualia error as a human-readable MCP tool response."""
    if isinstance(e, QualiaAuthError):
        return (
            "Authentication failed against Qualia. "
            "Check QUALIA_USERNAME and QUALIA_API_KEY. "
            "Verify the capability gates are enabled for this organization. "
            f"Details: {e}"
        )
    if isinstance(e, QualiaNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, QualiaRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"Qualia rate limit hit.{wait} Slow down."
    if isinstance(e, QualiaGraphQLError):
        return (
            "Qualia rejected the GraphQL request. "
            "This often means a missing capability gate, malformed input, or "
            f"a resource conflict. Details: {e}"
        )
    if isinstance(e, QualiaConnectionError):
        return f"Network failure talking to Qualia: {e}"
    if isinstance(e, QualiaAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"Qualia API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, QualiaError):
        return f"Qualia error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "qualia-mcp",
    instructions=(
        "Tools for Qualia -- title and escrow production platform. "
        "Read and create title orders, exchange messages and documents, and "
        "look up organization details. "
        "Auth: basic HTTP (QUALIA_USERNAME + QUALIA_API_KEY). "
        "Capability gates must be enabled per organization -- write tools fail "
        "with CAPABILITY_GATE_MISSING if not. "
        "Run qualia-mcp-auth if you get auth errors."
    ),
)


def _client() -> QualiaClient:
    return QualiaClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work. If this fails, all other tools will too."""
    with audit_tool_call("health_check", {}) as audit:
        try:
            data = await _client().health_check()
        except QualiaError:
            audit.set_error(QualiaError("health_check failed"))
            raise
        out = _json({"status": "ok", "data": data})
        audit.set_result(out)
        return out


# --- Organization ----------------------------------------------------------


@mcp.tool()
async def get_organization() -> str:
    """Return the authenticated Qualia organization (id, name, display name).

    Use when: "what's my Qualia org id?" or "verify the org I'm authenticated as".
    Requires: organization:read capability gate.
    """
    args: dict[str, Any] = {}
    with audit_tool_call("get_organization", args) as audit:
        try:
            data = await _client().get_organization()
        except QualiaError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


# --- Orders ----------------------------------------------------------------


@mcp.tool()
async def list_orders(
    limit: int = 25,
    offset: int = 0,
    status: str | None = None,
) -> str:
    """List title orders for the authenticated organization.

    Use when: "show me the last 10 orders" or "list orders awaiting closing".
    Args:
        limit: page size (default 25, max 100).
        offset: skip N orders for pagination.
        status: optional filter -- e.g. "OPEN", "CLOSED", "CANCELLED".
    Requires: orders:read capability gate.
    """
    args = {"limit": limit, "offset": offset, "status": status}
    with audit_tool_call("list_orders", args) as audit:
        try:
            data = await _client().list_orders(limit=limit, offset=offset, status=status)
        except QualiaError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_order(order_id: str) -> str:
    """Return a single title order by id (status, property address, timestamps).

    Use when: "look up order ORD-12345" or "what's the status of this closing?".
    Args:
        order_id: the Qualia order id (e.g. "ord_abc123").
    Requires: orders:read capability gate.
    """
    args = {"order_id": order_id}
    with audit_tool_call("get_order", args) as audit:
        try:
            data = await _client().get_order(order_id)
        except QualiaError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


# --- Messages --------------------------------------------------------------


@mcp.tool()
async def list_messages(order_id: str, limit: int = 25) -> str:
    """List messages on a title order (most recent first).

    Use when: "what's the latest message on this order?" or "show all messages
    from the buyer side".
    Args:
        order_id: the Qualia order id.
        limit: page size (default 25, max 100).
    Requires: messages:read capability gate.
    """
    args = {"order_id": order_id, "limit": limit}
    with audit_tool_call("list_messages", args) as audit:
        try:
            data = await _client().list_messages(order_id, limit=limit)
        except QualiaError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def send_message(order_id: str, subject: str, body: str) -> str:
    """Post a message on a title order.

    Use when: "send the buyer an update on the closing timeline" or "ask
    escrow to verify the wire instructions".
    Args:
        order_id: the Qualia order id.
        subject: short subject line (1-200 chars).
        body: message text (1-10000 chars). Plain text or basic markdown.
    Requires: messages:write capability gate.
    """
    args = {"order_id": order_id, "subject": subject, "body": body}
    with audit_tool_call("send_message", args) as audit:
        try:
            data = await _client().send_message(order_id, subject, body)
        except QualiaError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


# --- Documents -------------------------------------------------------------


@mcp.tool()
async def list_documents(order_id: str, limit: int = 25) -> str:
    """List documents attached to a title order (name, mime, size, created).

    Use when: "what documents are on this order?" or "did the buyer upload
    the LOI yet?".
    Args:
        order_id: the Qualia order id.
        limit: page size (default 25, max 100).
    Requires: documents:read capability gate.
    """
    args = {"order_id": order_id, "limit": limit}
    with audit_tool_call("list_documents", args) as audit:
        try:
            data = await _client().list_documents(order_id, limit=limit)
        except QualiaError:
            raise
        out = _json(data)
        audit.set_result(out)
        return out


# --- Error helper exposure (for tests + future helpers) -------------------


def main() -> None:
    try:
        mcp.run()
    except QualiaAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
