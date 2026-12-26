"""Reimbursement & refund linking tools for the MCP server."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.reimbursement import ReimbursementAllocationInput
from app.services import reimbursement_service, transaction_service
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import num, parse_date, parse_uuid, resolve_workspace_id
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply


@tool(
    name="list_reimbursement_candidates",
    description=(
        "Read-only. Return existing reimbursement/refund links for one "
        "transaction plus candidate transactions on the opposite side that "
        "could be linked to it (`looking_for='counterparts'` finds refunds "
        "for an expense; `'anchors'` finds expenses paid back by a refund)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {"type": "string", "format": "uuid"},
            "looking_for": {
                "type": "string",
                "enum": ["counterparts", "anchors"],
                "default": "counterparts",
            },
            "search": {"type": "string"},
            "from_date": {"type": "string", "format": "date"},
            "to_date": {"type": "string", "format": "date"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        },
        "required": ["transaction_id"],
        "additionalProperties": False,
    },
    tags=["read", "transactions"],
)
async def list_reimbursement_candidates(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    looking_for: Literal["counterparts", "anchors"] = "counterparts",
    search: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    tx_id = parse_uuid(transaction_id)
    if tx_id is None:
        return {"error": "invalid transaction_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    tx = await transaction_service.get_transaction(session, tx_id, ws_id)
    if tx is None:
        return {"error": "transaction not found"}

    current = await reimbursement_service.get_reimbursements(session, tx)
    candidates = await reimbursement_service.find_candidates(
        session,
        tx,
        looking_for=looking_for,
        search=search,
        from_date=parse_date(from_date),
        to_date=parse_date(to_date),
        limit=max(1, min(int(limit), 50)),
    )
    return {
        "transaction_id": str(tx.id),
        "current": current.model_dump(mode="json"),
        "candidates": [c.model_dump(mode="json") for c in candidates],
        "total_candidates": len(candidates),
    }


@tool(
    name="propose_link_reimbursement",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for linking one or more refund/reimbursement "
        "counterparts to an anchor expense transaction so reports net them "
        "out. Replaces all allocations on `anchor_transaction_id`; pass an "
        "empty `allocations` list `[]` to unlink all counterparts."
    ),
    parameters={
        "type": "object",
        "properties": {
            "anchor_transaction_id": {"type": "string", "format": "uuid"},
            "allocations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "counterpart_id": {"type": "string", "format": "uuid"},
                        "amount": {"type": "number", "exclusiveMinimum": 0},
                    },
                    "required": ["counterpart_id", "amount"],
                    "additionalProperties": False,
                },
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["anchor_transaction_id", "allocations"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "transactions"],
)
async def propose_link_reimbursement(
    *,
    session: AsyncSession,
    ctx: CallContext,
    anchor_transaction_id: str,
    allocations: list[dict[str, Any]],
    apply: bool = False,
) -> dict[str, Any]:
    anchor_id = parse_uuid(anchor_transaction_id)
    if anchor_id is None:
        return {"error": "invalid anchor_transaction_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    anchor = await transaction_service.get_transaction(session, anchor_id, ws_id)
    if anchor is None:
        return {"error": "anchor transaction not found"}

    parsed: list[ReimbursementAllocationInput] = []
    alloc_preview: list[dict[str, Any]] = []
    for item in allocations:
        cid = parse_uuid(item["counterpart_id"])
        if cid is None:
            return {"error": "invalid counterpart_id"}
        cp = await transaction_service.get_transaction(session, cid, ws_id)
        if cp is None:
            return {"error": f"counterpart transaction {cid} not found"}
        try:
            entry = ReimbursementAllocationInput(
                counterpart_id=cid,
                amount=Decimal(str(item["amount"])),
            )
        except Exception as exc:
            return {"error": f"invalid allocation: {exc}"}
        parsed.append(entry)
        alloc_preview.append({
            "counterpart_id": str(cp.id),
            "description": cp.description,
            "date": cp.date.isoformat() if cp.date else None,
            "amount": num(entry.amount),
            "currency": cp.currency,
        })

    preview = {
        "kind": "link_reimbursement",
        "anchor": {
            "id": str(anchor.id),
            "description": anchor.description,
            "date": anchor.date.isoformat() if anchor.date else None,
            "amount": num(anchor.amount),
            "currency": anchor.currency,
            "type": anchor.type,
        },
        "allocations": alloc_preview,
        "apply_endpoint": f"PUT /api/transactions/{anchor.id}/reimbursements",
    }

    if _can_apply(ctx, apply):
        try:
            await reimbursement_service.replace_allocations(session, anchor, parsed)
            await session.commit()
        except ValueError as exc:
            await session.rollback()
            return {**preview, "applied": False, "error": str(exc)}
        return {**preview, "applied": True, "anchor_id": str(anchor.id), "count": len(parsed)}

    return preview
