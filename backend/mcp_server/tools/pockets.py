"""Pocket read & proposal tools for the MCP server.

Provides direct read access to a Pocket's allocation ledger (`list_pocket_activity`)
and proposal/apply tools to reserve/release Pocket funds (`propose_adjust_pocket`)
and delete a goal or Pocket (`propose_delete_goal`).
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.goal import Goal
from app.schemas.goal import GoalAdjustmentCreate
from app.services import goal_service
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import num, parse_uuid, resolve_workspace_id
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply


@tool(
    name="list_pocket_activity",
    description=(
        "Read-only. Return the allocation ledger for one Pocket goal "
        "(opening reservation, manual reserve/release adjustments, and "
        "posted transaction assignments), newest first. Call `list_goals` "
        "first to find the Pocket's `goal_id`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "goal_id": {"type": "string", "format": "uuid"},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "default": 50,
            },
        },
        "required": ["goal_id"],
        "additionalProperties": False,
    },
    tags=["read", "goals"],
)
async def list_pocket_activity(
    *,
    session: AsyncSession,
    ctx: CallContext,
    goal_id: str,
    limit: int = 50,
) -> dict[str, Any]:
    gid = parse_uuid(goal_id)
    if gid is None:
        return {"error": "invalid goal_id"}
    limit = max(1, min(int(limit), 100))
    ws_id = await resolve_workspace_id(session, ctx)
    try:
        rows = await goal_service.get_pocket_activity(session, gid, ws_id)
    except ValueError as exc:
        return {"error": str(exc)}
    if rows is None:
        return {"error": "goal not found"}
    items = [
        {
            "id": str(entry.id),
            "goal_id": str(entry.goal_id),
            "goal_name": entry.goal_name,
            "transaction_id": str(entry.transaction_id) if entry.transaction_id else None,
            "amount": num(entry.amount),
            "source": entry.source,
            "created_at": entry.created_at.isoformat() if entry.created_at else None,
        }
        for entry in rows[:limit]
    ]
    return {"goal_id": str(gid), "items": items, "total": len(rows)}


@tool(
    name="propose_adjust_pocket",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for directly reserving money into a Pocket "
        "(positive `amount`) or releasing money back to its linked account "
        "(negative `amount`). Does not create a financial transaction or "
        "change the account's total balance. Call `list_goals` first to "
        "find the Pocket's `goal_id` and available balance."
    ),
    parameters={
        "type": "object",
        "properties": {
            "goal_id": {"type": "string", "format": "uuid"},
            "amount": {
                "type": "number",
                "description": (
                    "Signed adjustment in the Pocket's currency: positive to "
                    "reserve more funds from the account's available balance, "
                    "negative to release funds back to the account."
                ),
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["goal_id", "amount"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "goals"],
)
async def propose_adjust_pocket(
    *,
    session: AsyncSession,
    ctx: CallContext,
    goal_id: str,
    amount: float,
    apply: bool = False,
) -> dict[str, Any]:
    gid = parse_uuid(goal_id)
    if gid is None:
        return {"error": "invalid goal_id"}
    try:
        dec_amount = Decimal(str(amount))
        payload = GoalAdjustmentCreate(amount=dec_amount)
    except Exception as exc:
        return {"error": f"invalid amount: {exc}"}

    ws_id = await resolve_workspace_id(session, ctx)
    enriched = await goal_service.get_goal(session, gid, ws_id, ctx.user_id)
    if enriched is None:
        return {"error": "goal not found"}
    if enriched.tracking_type != "pocket":
        return {"error": "only pocket goals can be adjusted"}

    current = Decimal(str(enriched.current_amount))
    projected = current + payload.amount
    if payload.amount > 0 and enriched.status != "active":
        return {"error": "only active pockets can receive new reservations"}
    if projected < 0:
        return {"error": "adjustment would make the pocket balance negative"}
    available = (
        Decimal(str(enriched.account_available))
        if enriched.account_available is not None
        else None
    )
    if payload.amount > 0 and available is not None and payload.amount > available:
        return {"error": "adjustment exceeds the account's available balance"}

    preview = {
        "kind": "adjust_pocket",
        "target": {
            "id": str(enriched.id),
            "name": enriched.name,
            "currency": enriched.currency,
            "account_id": str(enriched.account_id) if enriched.account_id else None,
            "account_name": enriched.account_name,
            "current_amount": num(current),
            "account_available": num(available),
        },
        "proposed": {
            "direction": "reserve" if payload.amount > 0 else "release",
            "amount": num(payload.amount),
            "projected_amount": num(projected),
            "projected_account_available": num(available - payload.amount) if available is not None else None,
        },
        "apply_endpoint": f"POST /api/goals/{enriched.id}/adjustments",
    }

    if _can_apply(ctx, apply):
        try:
            updated = await goal_service.adjust_pocket(
                session, gid, ws_id, ctx.user_id, payload
            )
        except ValueError as exc:
            return {**preview, "applied": False, "error": str(exc)}
        if updated is None:
            return {**preview, "applied": False, "error": "goal not found"}
        return {
            **preview,
            "applied": True,
            "id": str(updated.id),
            "current_amount": num(updated.current_amount),
            "account_available": num(updated.account_available),
        }

    return preview


@tool(
    name="propose_delete_goal",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for permanently deleting a goal or Pocket. "
        "Deleting a Pocket releases all of its reserved funds back to the "
        "linked account without affecting transactions."
    ),
    parameters={
        "type": "object",
        "properties": {
            "goal_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["goal_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "goals"],
)
async def propose_delete_goal(
    *,
    session: AsyncSession,
    ctx: CallContext,
    goal_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    gid = parse_uuid(goal_id)
    if gid is None:
        return {"error": "invalid goal_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    enriched = await goal_service.get_goal(session, gid, ws_id, ctx.user_id)
    if enriched is None:
        goal = await session.scalar(
            select(Goal).where(Goal.id == gid, Goal.workspace_id == ws_id)
        )
        if goal is None:
            return {"error": "goal not found"}
        target = {
            "id": str(goal.id),
            "name": goal.name,
            "tracking_type": goal.tracking_type,
            "currency": goal.currency,
            "current_amount": num(goal.current_amount),
        }
    else:
        target = {
            "id": str(enriched.id),
            "name": enriched.name,
            "tracking_type": enriched.tracking_type,
            "currency": enriched.currency,
            "current_amount": num(enriched.current_amount),
            "target_amount": num(enriched.target_amount),
            "account_id": str(enriched.account_id) if enriched.account_id else None,
            "account_name": enriched.account_name,
        }

    preview = {
        "kind": "delete_goal",
        "target": target,
        "apply_endpoint": f"DELETE /api/goals/{gid}",
    }

    if _can_apply(ctx, apply):
        deleted = await goal_service.delete_goal(session, gid, ws_id)
        if not deleted:
            return {**preview, "applied": False, "error": "goal not found"}
        return {**preview, "applied": True, "id": str(gid)}

    return preview
