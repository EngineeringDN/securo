from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.schemas.category import CategoryUpdate
from app.services import category_group_service, category_service
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import parse_uuid, resolve_workspace_id
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply


@tool(
    name="list_categories",
    description=(
        "List the user's categories. Each category has an id, name, icon, color, "
        "and the group_id and group_name it belongs to (null if ungrouped). "
        "`category_groups` maps every visible category group id to its name, "
        "including groups with no categories. These are not the shared expense "
        "groups of `list_groups`. Use the ids when filtering or proposing "
        "categorization."
    ),
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
    tags=["read", "categories"],
)
async def list_categories(
    *,
    session: AsyncSession,
    ctx: CallContext,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    cats = await category_service.get_categories(session, ws_id)
    groups = await category_group_service.get_groups(session, ws_id)
    group_names = {g.id: g.name for g in groups}
    items = [
        {
            "id": str(c.id),
            "name": c.name,
            "group_id": str(c.group_id) if c.group_id else None,
            "group_name": group_names.get(c.group_id),
            "icon": c.icon,
            "color": c.color,
            "is_system": bool(c.is_system),
            "treat_as_transfer": bool(getattr(c, "treat_as_transfer", False)),
            "is_income": bool(c.is_income),
        }
        for c in cats
    ]
    return {
        "items": items,
        "total": len(items),
        "category_groups": {str(gid): name for gid, name in group_names.items()},
    }


@tool(
    name="propose_update_category",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for editing an existing category (name, icon, "
        "color, group_id, treat_as_transfer, is_ignored, is_income, "
        "is_hidden). Pass only the fields to change; empty string for "
        "`group_id` ungroups the category."
    ),
    parameters={
        "type": "object",
        "properties": {
            "category_id": {"type": "string", "format": "uuid"},
            "name": {"type": "string", "minLength": 1, "maxLength": 100},
            "icon": {"type": "string", "maxLength": 50},
            "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
            "group_id": {
                "type": "string",
                "description": "UUID of a category group, or empty string to ungroup",
            },
            "treat_as_transfer": {"type": "boolean"},
            "is_ignored": {"type": "boolean"},
            "is_income": {"type": "boolean"},
            "is_hidden": {"type": "boolean"},
            "deactivate_rules": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["category_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "categories"],
)
async def propose_update_category(
    *,
    session: AsyncSession,
    ctx: CallContext,
    category_id: str,
    name: str | None = None,
    icon: str | None = None,
    color: str | None = None,
    group_id: str | None = None,
    treat_as_transfer: bool | None = None,
    is_ignored: bool | None = None,
    is_income: bool | None = None,
    is_hidden: bool | None = None,
    deactivate_rules: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    cid = parse_uuid(category_id)
    if cid is None:
        return {"error": "invalid category_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    cat = await session.scalar(
        select(Category).where(Category.id == cid, Category.workspace_id == ws_id)
    )
    if cat is None:
        return {"error": "category not found"}

    changes: dict[str, Any] = {}
    if name is not None:
        changes["name"] = name.strip()
    if icon is not None:
        changes["icon"] = icon
    if color is not None:
        changes["color"] = color
    if group_id is not None:
        if group_id == "":
            changes["group_id"] = None
        else:
            gid = parse_uuid(group_id)
            if gid is None:
                return {"error": "invalid group_id"}
            changes["group_id"] = gid
    if treat_as_transfer is not None:
        changes["treat_as_transfer"] = bool(treat_as_transfer)
    if is_ignored is not None:
        changes["is_ignored"] = bool(is_ignored)
    if is_income is not None:
        changes["is_income"] = bool(is_income)
    if is_hidden is not None:
        changes["is_hidden"] = bool(is_hidden)
    if not changes:
        return {"error": "no changes provided"}

    try:
        payload = CategoryUpdate(**changes)
    except Exception as exc:
        return {"error": f"invalid category update: {exc}"}

    preview = {
        "kind": "update_category",
        "target": {
            "id": str(cat.id),
            "name": cat.name,
            "icon": cat.icon,
            "color": cat.color,
            "group_id": str(cat.group_id) if cat.group_id else None,
            "treat_as_transfer": bool(cat.treat_as_transfer),
            "is_ignored": bool(cat.is_ignored),
            "is_income": bool(cat.is_income),
            "is_hidden": bool(cat.is_hidden),
        },
        "changes": {
            k: (str(v) if k == "group_id" and v is not None else v)
            for k, v in changes.items()
        },
        "apply_endpoint": f"PATCH /api/categories/{cat.id}",
    }

    if _can_apply(ctx, apply):
        try:
            updated = await category_service.update_category(
                session, cat.id, ws_id, payload, deactivate_rules=deactivate_rules
            )
        except ValueError as exc:
            return {**preview, "applied": False, "error": str(exc)}
        if updated is None:
            return {**preview, "applied": False, "error": "category not found"}
        return {**preview, "applied": True, "id": str(updated.id)}

    return preview


@tool(
    name="propose_delete_category",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for deleting a category, optionally moving its "
        "transactions, budgets, recurring entries, and rules to "
        "`transfer_to_id`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "category_id": {"type": "string", "format": "uuid"},
            "transfer_to_id": {
                "type": "string",
                "format": "uuid",
                "description": "Optional: destination category to receive existing items",
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["category_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "categories"],
)
async def propose_delete_category(
    *,
    session: AsyncSession,
    ctx: CallContext,
    category_id: str,
    transfer_to_id: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    cid = parse_uuid(category_id)
    if cid is None:
        return {"error": "invalid category_id"}
    dest_id = parse_uuid(transfer_to_id) if transfer_to_id else None
    if transfer_to_id and dest_id is None:
        return {"error": "invalid transfer_to_id"}
    ws_id = await resolve_workspace_id(session, ctx)
    cat = await session.scalar(
        select(Category).where(Category.id == cid, Category.workspace_id == ws_id)
    )
    if cat is None:
        return {"error": "category not found"}
    dest = None
    if dest_id is not None:
        dest = await session.scalar(
            select(Category).where(Category.id == dest_id, Category.workspace_id == ws_id)
        )
        if dest is None:
            return {"error": "transfer_to_id category not found"}

    preview = {
        "kind": "delete_category",
        "target": {"id": str(cat.id), "name": cat.name},
        "transfer_to": {"id": str(dest.id), "name": dest.name} if dest else None,
        "apply_endpoint": f"DELETE /api/categories/{cat.id}",
    }

    if _can_apply(ctx, apply):
        try:
            deleted = await category_service.delete_category(
                session, cat.id, ws_id, transfer_to_id=dest_id
            )
        except ValueError as exc:
            return {**preview, "applied": False, "error": str(exc)}
        if not deleted:
            return {**preview, "applied": False, "error": "category not found"}
        return {**preview, "applied": True, "id": str(cat.id)}

    return preview
