"""Reconciliation suggestion tools for the MCP server."""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.invoice import Invoice
from app.models.transaction import Transaction
from app.services import (
    asset_income_service,
    invoice_service,
    reconciliation_service,
    reconciliation_suggestion_service as suggestions,
    reimbursement_service,
)
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import num, parse_uuid, resolve_workspace_id
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply


def _transfer_still_holds(moved: Transaction, counterpart: Transaction, row: Any) -> bool:
    if moved.account_id == counterpart.account_id:
        return False
    if moved.has_category_lines or counterpart.has_category_lines:
        return False
    if moved.type == counterpart.type:
        return False
    if moved.currency != counterpart.currency:
        return False
    scores = row.scores or {}
    for leg, key in ((moved, "amount_moved"), (counterpart, "amount_expected")):
        recorded = scores.get(key)
        if recorded is None:
            continue
        try:
            if abs(Decimal(leg.amount)) != Decimal(str(recorded)):
                return False
        except (ArithmeticError, ValueError):
            return False
    return True


async def _settle_member(
    session: AsyncSession, workspace_id: uuid.UUID, row: Any
) -> None:
    if row.expectation_kind == "transaction":
        locked = await session.execute(
            select(Transaction)
            .where(
                Transaction.id.in_([row.transaction_id, row.expectation_id]),
                Transaction.workspace_id == workspace_id,
            )
            .order_by(Transaction.id)
            .with_for_update(of=Transaction)
        )
        by_id = {leg.id: leg for leg in locked.scalars().all()}
        moved = by_id.get(row.transaction_id)
        counterpart = by_id.get(row.expectation_id)
        if moved is None or counterpart is None:
            raise ValueError("One of the transactions is no longer there")
        legs = (moved, counterpart)
        if any(leg.transfer_pair_id is not None for leg in legs):
            raise ValueError("One of these is already part of a transfer")
        if not _transfer_still_holds(moved, counterpart, row):
            raise ValueError("These transactions changed since we asked. Check them again.")
        for leg in legs:
            if await reimbursement_service.is_linked(session, leg.id) or await asset_income_service.is_linked(session, leg.id):
                raise ValueError("These transactions changed since we asked. Check them again.")
        pair_id = uuid.uuid4()
        for leg in legs:
            leg.transfer_pair_id = pair_id
        return

    if row.expectation_kind == "invoice":
        invoice = await session.get(Invoice, row.expectation_id)
        if invoice is None or invoice.workspace_id != workspace_id:
            raise ValueError("The invoice is no longer there")
        await invoice_service.allocate(
            session,
            invoice,
            row.transaction_id,
            amount=row.amount,
            method=row.strategy_id,
        )
        return

    scores = row.scores or {}
    asked = scores.get("amount_moved")
    await reconciliation_service.accept_recurring(
        session,
        workspace_id,
        row.expectation_id,
        row.transaction_id,
        asked_amount=Decimal(str(asked)) if asked is not None else None,
        asked_currency=scores.get("currency_moved"),
    )


def _suggestion_dict(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "group_id": str(row.group_id) if row.group_id else None,
        "transaction_id": str(row.transaction_id),
        "expectation_kind": row.expectation_kind,
        "expectation_id": str(row.expectation_id),
        "amount": num(row.amount),
        "strategy_id": row.strategy_id,
        "score": num(row.score),
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@tool(
    name="list_reconciliation_suggestions",
    description=(
        "Read-only. List pending reconciliation suggestions (candidate "
        "transfer pairs, invoice payments, or recurring bill matches) "
        "waiting for review in the workspace."
    ),
    parameters={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
        },
        "additionalProperties": False,
    },
    tags=["read", "transactions"],
)
async def list_reconciliation_suggestions(
    *,
    session: AsyncSession,
    ctx: CallContext,
    limit: int = 50,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await suggestions.open_for(session, ws_id, limit=max(1, min(int(limit), 100)))
    return {
        "items": [_suggestion_dict(r) for r in rows],
        "total": len(rows),
    }


@tool(
    name="propose_accept_reconciliation",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for accepting a pending reconciliation suggestion "
        "(linking a transfer pair, allocating an invoice payment, or "
        "binding a recurring charge). Grouped multi-invoice suggestions "
        "are accepted whole."
    ),
    parameters={
        "type": "object",
        "properties": {
            "suggestion_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["suggestion_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "transactions"],
)
async def propose_accept_reconciliation(
    *,
    session: AsyncSession,
    ctx: CallContext,
    suggestion_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    sid = parse_uuid(suggestion_id)
    if sid is None:
        return {"error": "invalid suggestion_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    row = await suggestions.get(session, ws_id, sid)
    if row is None:
        return {"error": "suggestion not found"}
    if row.status != "pending":
        return {"error": "this suggestion is already settled"}

    members = await suggestions.members_of(session, row)
    preview = {
        "kind": "accept_reconciliation",
        "suggestion": _suggestion_dict(row),
        "members": [_suggestion_dict(m) for m in members],
        "apply_endpoint": f"POST /api/reconciliation/suggestions/{row.id}/accept",
    }

    if _can_apply(ctx, apply):
        try:
            async with session.begin_nested():
                for member in members:
                    await _settle_member(session, ws_id, member)
            for member in members:
                await suggestions.mark_accepted(session, member, ctx.user_id)
            await suggestions.answered(session, members, "accepted", ctx.user_id)
            await session.commit()
        except (ValueError, invoice_service.InvoiceError) as exc:
            await session.rollback()
            return {**preview, "applied": False, "error": str(exc)}
        return {**preview, "applied": True, "id": str(row.id)}

    return preview


@tool(
    name="propose_decline_reconciliation",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for declining a pending reconciliation suggestion "
        "so that pair is not offered again."
    ),
    parameters={
        "type": "object",
        "properties": {
            "suggestion_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["suggestion_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "transactions"],
)
async def propose_decline_reconciliation(
    *,
    session: AsyncSession,
    ctx: CallContext,
    suggestion_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    sid = parse_uuid(suggestion_id)
    if sid is None:
        return {"error": "invalid suggestion_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    row = await suggestions.get(session, ws_id, sid)
    if row is None:
        return {"error": "suggestion not found"}
    if row.status != "pending":
        return {"error": "this suggestion is already settled"}

    members = await suggestions.members_of(session, row)
    preview = {
        "kind": "decline_reconciliation",
        "suggestion": _suggestion_dict(row),
        "members": [_suggestion_dict(m) for m in members],
        "apply_endpoint": f"POST /api/reconciliation/suggestions/{row.id}/decline",
    }

    if _can_apply(ctx, apply):
        for member in members:
            await suggestions.decline(session, member, ctx.user_id)
        await suggestions.answered(session, members, "declined", ctx.user_id)
        await session.commit()
        return {**preview, "applied": True, "id": str(row.id)}

    return preview
