"""Read-only group + member + balance + settlement exposure for the agent.

Splits are written through `propose_create_transaction` (with its
`group_id` + `splits` parameters) — there's no `propose_create_split`
tool because splits live attached to the parent transaction, not as
standalone rows.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.schemas.group_settlement import GroupSettlementCreate
from app.services import balance_service, group_service, settlement_service
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import num, parse_date, parse_uuid, resolve_workspace_id
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply


@tool(
    name="list_groups",
    description=(
        "List the user's expense-sharing groups (Splitwise-style: 'Amigos', "
        "'Roommates', etc.) along with their members. Returns each group "
        "with `members: [{id, name, is_self}]` so a single call gives the "
        "model everything it needs to propose a transaction with equal/"
        "exact/percent splits. The `is_self` flag marks the member that "
        "represents the user (used to compute who-owes-who balances)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "include_archived": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    },
    tags=["read", "groups"],
)
async def list_groups(
    *,
    session: AsyncSession,
    ctx: CallContext,
    include_archived: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    groups = await group_service.list_groups(session, ws_id, ctx.user_id, include_archived=include_archived)
    return {
        "items": [
            {
                "id": str(g.id),
                "name": g.name,
                "kind": g.kind,
                "default_currency": g.default_currency,
                "is_archived": bool(g.is_archived),
                "members": [
                    {
                        "id": str(m.id),
                        "name": m.name,
                        "is_self": bool(m.is_self),
                    }
                    for m in (g.members or [])
                ],
            }
            for g in groups
        ],
        "total": len(groups),
    }


@tool(
    name="get_group_balances",
    description=(
        "Compute the who-owes-who balance for one expense-sharing group. "
        "Returns lines per member: positive `amount` means the member "
        "OWES the user (self) that much in `currency`; negative means the "
        "user owes them. `amount_in_default_currency` is the value "
        "converted to the group's default currency for a single bottom "
        "line. Already accounts for past `group_settlements` (payments "
        "that closed previous balances). Use this for 'quem ainda me "
        "deve?', 'estamos quites?', 'qual o saldo do grupo Amigos?'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "format": "uuid"},
        },
        "required": ["group_id"],
        "additionalProperties": False,
    },
    tags=["read", "groups"],
)
async def get_group_balances(
    *,
    session: AsyncSession,
    ctx: CallContext,
    group_id: str,
) -> dict[str, Any]:
    gid = parse_uuid(group_id)
    if gid is None:
        return dict(error="group not found or not visible to this user")


    ws_id = await resolve_workspace_id(session, ctx)
    result = await balance_service.compute_balances(session, gid, ws_id, ctx.user_id)
    if result is None:
        return {"error": "group not found or not visible to this user"}

    # Resolve member names so the agent doesn't need a second list_groups
    # call to humanize the output.
    from sqlalchemy import select
    from app.models.group import GroupMember
    rows = (await session.execute(
        select(GroupMember).where(GroupMember.group_id == gid)
    )).scalars().all()
    name_by_id = {m.id: m.name for m in rows}
    is_self_by_id = {m.id: bool(m.is_self) for m in rows}

    lines = []
    for ln in result.get("lines", []):
        mid = ln["member_id"]
        lines.append({
            "member_id": str(mid),
            "member_name": name_by_id.get(mid),
            "is_self": is_self_by_id.get(mid, False),
            "currency": ln["currency"],
            "amount": num(ln["amount"]),
            "amount_in_default_currency": num(ln.get("amount_in_default_currency")),
        })
    return {
        "group_id": str(result["group_id"]),
        "self_member_id": str(result["self_member_id"]) if result.get("self_member_id") else None,
        "default_currency": result.get("default_currency"),
        "lines": lines,
    }


@tool(
    name="list_group_settlements",
    description=(
        "List the recorded settlements (payments between members that "
        "close out balances) for one group, newest first. Each row has "
        "{from_member_id, to_member_id, amount, currency, date, notes}. "
        "Pair with `get_group_balances` when the user asks 'quem já me "
        "pagou?' or 'qual o histórico de acertos?'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "format": "uuid"},
        },
        "required": ["group_id"],
        "additionalProperties": False,
    },
    tags=["read", "groups"],
)
async def list_group_settlements(
    *,
    session: AsyncSession,
    ctx: CallContext,
    group_id: str,
) -> dict[str, Any]:
    gid = parse_uuid(group_id)
    if gid is None:
        return dict(error="group not found or not visible to this user")

    ws_id = await resolve_workspace_id(session, ctx)
    rows = await settlement_service.list_settlements(session, gid, ws_id, ctx.user_id)
    if rows is None:
        return {"error": "group not found or not visible to this user"}

    items = [
        {
            "id": str(s.id),
            "group_id": str(s.group_id),
            "from_member_id": str(s.from_member_id),
            "to_member_id": str(s.to_member_id),
            "amount": num(s.amount),
            "currency": s.currency,
            "date": s.date.isoformat() if s.date else None,
            "notes": getattr(s, "notes", None),
            "transaction_id": str(s.transaction_id) if getattr(s, "transaction_id", None) else None,
        }
        for s in rows
    ]
    return {"items": items, "total": len(items)}


@tool(
    name="propose_create_group_settlement",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for recording a settlement payment between two "
        "members of an expense-sharing group. Optionally pass `account_id` "
        "(payer's account to create a debit transaction) or "
        "`receiver_account_id` (receiver's account for the mirror credit)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "format": "uuid"},
            "from_member_id": {"type": "string", "format": "uuid"},
            "to_member_id": {"type": "string", "format": "uuid"},
            "amount": {"type": "number", "exclusiveMinimum": 0},
            "currency": {"type": "string", "minLength": 3, "maxLength": 3},
            "date": {"type": "string", "format": "date", "description": "Defaults to today"},
            "account_id": {"type": "string", "format": "uuid"},
            "receiver_account_id": {"type": "string", "format": "uuid"},
            "description": {"type": "string", "maxLength": 500},
            "notes": {"type": "string", "maxLength": 1000},
            "apply": _APPLY_FIELD,
        },
        "required": ["group_id", "from_member_id", "to_member_id", "amount", "currency"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "groups"],
)
async def propose_create_group_settlement(
    *,
    session: AsyncSession,
    ctx: CallContext,
    group_id: str,
    from_member_id: str,
    to_member_id: str,
    amount: float,
    currency: str,
    date: str | None = None,
    account_id: str | None = None,
    receiver_account_id: str | None = None,
    description: str | None = None,
    notes: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    gid = parse_uuid(group_id)
    from_mid = parse_uuid(from_member_id)
    to_mid = parse_uuid(to_member_id)
    if gid is None or from_mid is None or to_mid is None:
        return {"error": "group_id, from_member_id, and to_member_id must be uuids"}
    if from_mid == to_mid:
        return {"error": "from_member_id and to_member_id must differ"}
    ws_id = await resolve_workspace_id(session, ctx)
    target_date = parse_date(date) or app_today()
    try:
        payload = GroupSettlementCreate(
            from_member_id=from_mid,
            to_member_id=to_mid,
            amount=Decimal(str(amount)),
            currency=currency.strip().upper(),
            date=target_date,
            account_id=parse_uuid(account_id) if account_id else None,
            receiver_account_id=parse_uuid(receiver_account_id) if receiver_account_id else None,
            description=description,
            notes=notes,
        )
    except Exception as exc:
        return {"error": f"invalid settlement: {exc}"}

    preview = {
        "kind": "create_group_settlement",
        "group_id": str(gid),
        "proposed": payload.model_dump(mode="json"),
        "apply_endpoint": f"POST /api/groups/{gid}/settlements",
    }

    if _can_apply(ctx, apply):
        try:
            created = await settlement_service.create_settlement(
                session, gid, ws_id, ctx.user_id, payload
            )
        except (ValueError, PermissionError) as exc:
            return {**preview, "applied": False, "error": str(exc)}
        if created is None:
            return {**preview, "applied": False, "error": "group not found or not writable"}
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


@tool(
    name="propose_delete_group_settlement",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for deleting a recorded settlement in an "
        "expense-sharing group (and any transactions created by it)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "format": "uuid"},
            "settlement_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["group_id", "settlement_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "groups"],
)
async def propose_delete_group_settlement(
    *,
    session: AsyncSession,
    ctx: CallContext,
    group_id: str,
    settlement_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    gid = parse_uuid(group_id)
    sid = parse_uuid(settlement_id)
    if gid is None or sid is None:
        return {"error": "group_id and settlement_id must be uuids"}
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await settlement_service.list_settlements(session, gid, ws_id, ctx.user_id)
    if rows is None:
        return {"error": "group not found or not visible"}
    match = next((s for s in rows if s.id == sid), None)
    if match is None:
        return {"error": "settlement not found"}

    preview = {
        "kind": "delete_group_settlement",
        "target": {
            "id": str(match.id),
            "group_id": str(gid),
            "from_member_id": str(match.from_member_id),
            "to_member_id": str(match.to_member_id),
            "amount": num(match.amount),
            "currency": match.currency,
            "date": match.date.isoformat() if match.date else None,
            "notes": getattr(match, "notes", None),
        },
        "apply_endpoint": f"DELETE /api/groups/{gid}/settlements/{sid}",
    }

    if _can_apply(ctx, apply):
        try:
            deleted = await settlement_service.delete_settlement(
                session, gid, sid, ws_id, ctx.user_id
            )
        except (ValueError, PermissionError) as exc:
            return {**preview, "applied": False, "error": str(exc)}
        if not deleted:
            return {**preview, "applied": False, "error": "settlement not found"}
        return {**preview, "applied": True, "id": str(sid)}

    return preview
