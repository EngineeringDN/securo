"""Bank connection status & sync trigger tools for the MCP server."""
from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import connection_service
from app.tasks.sync_tasks import sync_single_connection
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import parse_uuid, resolve_workspace_id
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply


@tool(
    name="list_connections",
    description=(
        "Read-only. List bank/provider connections in the workspace with "
        "their provider, display name, status, last sync time, account "
        "count, and any last sync error (credentials are never exposed)."
    ),
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
    tags=["read", "accounts"],
)
async def list_connections(
    *,
    session: AsyncSession,
    ctx: CallContext,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await connection_service.get_connections(session, ws_id)
    items: list[dict[str, Any]] = []
    for conn in rows:
        items.append({
            "id": str(conn.id),
            "provider": conn.provider,
            "institution_name": conn.institution_name,
            "display_name": conn.display_name,
            "status": conn.status,
            "last_sync_at": conn.last_sync_at.isoformat() if conn.last_sync_at else None,
            "last_sync_failure": conn.last_sync_failure,
            "account_count": len(conn.accounts) if getattr(conn, "accounts", None) else 0,
        })
    return {"items": items, "total": len(items)}


@tool(
    name="propose_trigger_sync",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for triggering a background bank sync for one "
        "active connection via Celery. Call `list_connections` first to "
        "find the `connection_id`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "connection_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["connection_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "accounts"],
)
async def propose_trigger_sync(
    *,
    session: AsyncSession,
    ctx: CallContext,
    connection_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    cid = parse_uuid(connection_id)
    if cid is None:
        return {"error": "invalid connection_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    conn = await connection_service.get_connection(session, cid, ws_id)
    if conn is None:
        return {"error": "connection not found"}
    if conn.status == "disconnected":
        return {"error": "cannot sync a disconnected connection"}

    preview = {
        "kind": "trigger_sync",
        "target": {
            "id": str(conn.id),
            "provider": conn.provider,
            "display_name": conn.display_name,
            "status": conn.status,
            "last_sync_at": conn.last_sync_at.isoformat() if conn.last_sync_at else None,
        },
        "apply_endpoint": f"POST /api/connections/{conn.id}/sync",
    }

    if _can_apply(ctx, apply):
        task = sync_single_connection.delay(str(conn.id), str(ctx.user_id))
        return {
            **preview,
            "applied": True,
            "connection_id": str(conn.id),
            "task_id": str(getattr(task, "id", "")),
        }

    return preview
