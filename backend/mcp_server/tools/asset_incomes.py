"""Asset income (dividends, interest, distributions) tools for the MCP server."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.asset_income import AssetIncomeLinkInput
from app.services import (
    asset_income_service,
    asset_income_summary_service,
    transaction_service,
)
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import (
    num,
    parse_date,
    parse_uuid,
    parse_uuid_list,
    resolve_workspace_id,
)
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply

_INCOME_TYPES = [
    "dividend",
    "interest_on_equity",
    "interest",
    "distribution",
    "return_of_capital",
    "other",
]


@tool(
    name="list_asset_incomes",
    description=(
        "Read-only. List recorded payouts (dividends, interest, "
        "distributions, return of capital) for one investment holding/asset."
    ),
    parameters={
        "type": "object",
        "properties": {
            "asset_id": {"type": "string", "format": "uuid"},
        },
        "required": ["asset_id"],
        "additionalProperties": False,
    },
    tags=["read", "assets"],
)
async def list_asset_incomes(
    *,
    session: AsyncSession,
    ctx: CallContext,
    asset_id: str,
) -> dict[str, Any]:
    aid = parse_uuid(asset_id)
    if aid is None:
        return {"error": "invalid asset_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    try:
        listing = await asset_income_service.list_for_asset(session, ws_id, aid)
    except ValueError as exc:
        return {"error": str(exc)}
    return listing.model_dump(mode="json")


@tool(
    name="get_asset_income_summary",
    description=(
        "Read-only. Summarize investment payouts (dividends, interest, "
        "distributions) across the workspace by month, income type, and "
        "holding. Optional `start_date` and `asset_group_ids` filters."
    ),
    parameters={
        "type": "object",
        "properties": {
            "start_date": {"type": "string", "format": "date"},
            "asset_group_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
            },
        },
        "additionalProperties": False,
    },
    tags=["read", "assets"],
)
async def get_asset_income_summary(
    *,
    session: AsyncSession,
    ctx: CallContext,
    start_date: str | None = None,
    asset_group_ids: list[str] | None = None,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    summary = await asset_income_summary_service.get_summary(
        session,
        ws_id,
        ctx.user_id,
        start_date=parse_date(start_date),
        asset_group_ids=parse_uuid_list(asset_group_ids),
    )
    return summary.model_dump(mode="json")


@tool(
    name="propose_link_asset_income",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for linking a posted credit transaction to one or "
        "more holdings that paid it out (dividends, interest, distributions). "
        "Replaces all asset income links on `transaction_id`; pass `links: []` "
        "to unlink all holdings."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {"type": "string", "format": "uuid"},
            "links": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "asset_id": {"type": "string", "format": "uuid"},
                        "income_type": {"type": "string", "enum": _INCOME_TYPES},
                        "cash_amount": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": "Optional: part of the credit in its currency; omit for the whole credit on a single link",
                        },
                        "converted_part": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": "Optional: broker-stated amount in the holding's currency for cross-currency payouts",
                        },
                        "tax_withheld": {"type": "number", "minimum": 0, "default": 0},
                        "cash_basis": {
                            "type": "string",
                            "enum": ["net", "gross"],
                            "default": "net",
                        },
                        "ex_date": {"type": "string", "format": "date"},
                    },
                    "required": ["asset_id", "income_type"],
                    "additionalProperties": False,
                },
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_id", "links"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "assets"],
)
async def propose_link_asset_income(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    links: list[dict[str, Any]],
    apply: bool = False,
) -> dict[str, Any]:
    tx_id = parse_uuid(transaction_id)
    if tx_id is None:
        return {"error": "invalid transaction_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    tx = await transaction_service.get_transaction(session, tx_id, ws_id)
    if tx is None:
        return {"error": "transaction not found"}

    parsed: list[AssetIncomeLinkInput] = []
    for item in links:
        aid = parse_uuid(item["asset_id"])
        if aid is None:
            return {"error": "invalid asset_id"}
        try:
            parsed.append(
                AssetIncomeLinkInput(
                    asset_id=aid,
                    income_type=item["income_type"],
                    cash_amount=(
                        Decimal(str(item["cash_amount"]))
                        if item.get("cash_amount") is not None
                        else None
                    ),
                    converted_part=(
                        Decimal(str(item["converted_part"]))
                        if item.get("converted_part") is not None
                        else None
                    ),
                    tax_withheld=Decimal(str(item.get("tax_withheld", 0))),
                    cash_basis=item.get("cash_basis", "net"),
                    ex_date=parse_date(item.get("ex_date")),
                )
            )
        except Exception as exc:
            return {"error": f"invalid link: {exc}"}

    preview = {
        "kind": "link_asset_income",
        "transaction": {
            "id": str(tx.id),
            "description": tx.description,
            "date": tx.date.isoformat() if tx.date else None,
            "amount": num(tx.amount),
            "currency": tx.currency,
            "type": tx.type,
        },
        "links": [link.model_dump(mode="json") for link in parsed],
        "apply_endpoint": f"PUT /api/transactions/{tx.id}/asset-incomes",
    }

    if _can_apply(ctx, apply):
        try:
            await asset_income_service.replace_links(session, ws_id, tx, parsed)
            await session.commit()
        except ValueError as exc:
            await session.rollback()
            return {**preview, "applied": False, "error": str(exc)}
        return {**preview, "applied": True, "transaction_id": str(tx.id), "count": len(parsed)}

    return preview
