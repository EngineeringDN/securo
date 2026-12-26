"""Tests for Pockets MCP tools and extended Securo MCP capabilities."""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401
from app.models.account import Account
from app.models.group import Group, GroupMember
from app.models.transaction import Transaction
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY, call_tool


@pytest_asyncio.fixture
async def ext_ctx(test_user, test_workspace) -> CallContext:
    return CallContext(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        conversation_id=uuid.uuid4(),
        external=True,
    )


@pytest.mark.asyncio
async def test_pocket_full_mcp_lifecycle(
    session: AsyncSession,
    ext_ctx: CallContext,
    test_user,
    test_workspace,
):
    # Seed two manual EUR accounts with balances
    acc1 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        currency="EUR",
        balance=Decimal("1000.00"),
    )
    acc2 = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Savings",
        type="savings",
        currency="EUR",
        balance=Decimal("500.00"),
    )
    session.add_all([acc1, acc2])
    await session.commit()
    # Add opening balance transactions so manual balances match
    session.add_all([
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=acc1.id,
            description="Opening",
            amount=Decimal("1000.00"),
            currency="EUR",
            date=date(2026, 1, 1),
            effective_date=date(2026, 1, 1),
            type="credit",
            source="opening_balance",
            status="posted",
        ),
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=acc2.id,
            description="Opening",
            amount=Decimal("500.00"),
            currency="EUR",
            date=date(2026, 1, 1),
            effective_date=date(2026, 1, 1),
            type="credit",
            source="opening_balance",
            status="posted",
        ),
    ])
    await session.commit()

    # 1. Create two Pockets (one per account)
    p1 = await call_tool(
        session,
        ext_ctx,
        "propose_create_goal",
        {
            "name": "Emergency",
            "tracking_type": "pocket",
            "account_id": str(acc1.id),
            "target_amount": 500,
            "initial_allocation": 150,
            "apply": True,
        },
    )
    assert p1["applied"] is True
    p1_id = p1["id"]

    p2 = await call_tool(
        session,
        ext_ctx,
        "propose_create_goal",
        {
            "name": "Vacation",
            "tracking_type": "pocket",
            "account_id": str(acc2.id),
            "target_amount": 1000,
            "initial_allocation": 50,
            "apply": True,
        },
    )
    assert p2["applied"] is True
    p2_id = p2["id"]

    # 2. Verify list_goals & list_accounts / get_account_summary expose reserved/available
    goals_res = await call_tool(
        session, ext_ctx, "list_goals", {"tracking_type": "pocket", "account_id": str(acc1.id)}
    )
    assert goals_res["total"] == 1
    assert goals_res["items"][0]["current_amount"] == 150.0
    assert goals_res["items"][0]["account_reserved"] == 150.0
    assert goals_res["items"][0]["account_available"] == 850.0

    accounts_res = await call_tool(session, ext_ctx, "list_accounts", {})
    by_id = {a["id"]: a for a in accounts_res["items"]}
    assert by_id[str(acc1.id)]["reserved_balance"] == 150.0
    assert by_id[str(acc1.id)]["available_balance"] == 850.0

    summary = await call_tool(session, ext_ctx, "get_account_summary", {"account_id": str(acc1.id)})
    assert summary["reserved_balance"] == 150.0
    assert summary["available_balance"] == 850.0

    # 3. Adjust Pocket (+50 reserve, then -20 release) & read activity
    adj = await call_tool(
        session, ext_ctx, "propose_adjust_pocket", {"goal_id": p1_id, "amount": 50, "apply": True}
    )
    assert adj["applied"] is True
    assert adj["current_amount"] == 200.0

    rel = await call_tool(
        session, ext_ctx, "propose_adjust_pocket", {"goal_id": p1_id, "amount": -20, "apply": True}
    )
    assert rel["applied"] is True
    assert rel["current_amount"] == 180.0

    activity = await call_tool(session, ext_ctx, "list_pocket_activity", {"goal_id": p1_id})
    assert activity["total"] == 3

    # 4. Create transaction with goal_allocations & filter list_transactions by goal_id
    tx = await call_tool(
        session,
        ext_ctx,
        "propose_create_transaction",
        {
            "description": "Bonus",
            "amount": 100,
            "type": "credit",
            "account_id": str(acc1.id),
            "goal_allocations": [{"goal_id": p1_id, "amount": 40}],
            "apply": True,
        },
    )
    assert tx["applied"] is True
    tx_id = tx["id"]

    tx_list = await call_tool(session, ext_ctx, "list_transactions", {"goal_id": p1_id})
    assert tx_list["total"] == 1
    assert tx_list["items"][0]["id"] == tx_id
    assert tx_list["items"][0]["goal_allocations"][0]["amount"] == 40.0

    # 5. Update transaction flags + clear pocket allocations, then delete transaction
    upd = await call_tool(
        session,
        ext_ctx,
        "propose_update_transaction",
        {
            "transaction_id": tx_id,
            "is_flagged": True,
            "flag_note": "Check bonus",
            "goal_allocations": [],
            "apply": True,
        },
    )
    assert upd["applied"] is True

    tx_list_after = await call_tool(session, ext_ctx, "list_transactions", {"goal_id": p1_id})
    assert tx_list_after["total"] == 0

    del_tx = await call_tool(
        session, ext_ctx, "propose_delete_transaction", {"transaction_id": tx_id, "apply": True}
    )
    assert del_tx["applied"] is True

    # 6. Create transfer allocating both legs to Pockets
    tr = await call_tool(
        session,
        ext_ctx,
        "propose_create_transfer",
        {
            "from_account_id": str(acc1.id),
            "to_account_id": str(acc2.id),
            "amount": 50,
            "description": "Move to vacation",
            "from_goal_allocations": [{"goal_id": p1_id, "amount": 30}],
            "to_goal_allocations": [{"goal_id": p2_id, "amount": 50}],
            "apply": True,
        },
    )
    assert tr["applied"] is True

    # 7. Delete Pocket
    del_goal = await call_tool(
        session, ext_ctx, "propose_delete_goal", {"goal_id": p2_id, "apply": True}
    )
    assert del_goal["applied"] is True


@pytest.mark.asyncio
async def test_extra_mcp_tools_smoke(
    session: AsyncSession,
    ext_ctx: CallContext,
    test_user,
    test_workspace,
    test_account,
    test_categories,
):
    # Verify all new tools are registered
    expected_tools = {
        "list_pocket_activity",
        "propose_adjust_pocket",
        "propose_delete_goal",
        "propose_create_transfer",
        "propose_delete_transaction",
        "list_credit_card_bills",
        "get_loan_schedule",
        "propose_close_account",
        "propose_reopen_account",
        "propose_update_category",
        "propose_delete_category",
        "list_reimbursement_candidates",
        "propose_link_reimbursement",
        "list_asset_incomes",
        "get_asset_income_summary",
        "propose_link_asset_income",
        "list_connections",
        "propose_trigger_sync",
        "list_reconciliation_suggestions",
        "propose_accept_reconciliation",
        "propose_decline_reconciliation",
        "propose_create_group_settlement",
        "propose_delete_group_settlement",
    }
    assert expected_tools.issubset(set(REGISTRY.keys()))

    # Close and reopen account
    closed = await call_tool(
        session, ext_ctx, "propose_close_account", {"account_id": str(test_account.id), "apply": True}
    )
    assert closed["applied"] is True
    reopened = await call_tool(
        session, ext_ctx, "propose_reopen_account", {"account_id": str(test_account.id), "apply": True}
    )
    assert reopened["applied"] is True

    # Update category
    cat = test_categories[0]
    upd_cat = await call_tool(
        session,
        ext_ctx,
        "propose_update_category",
        {"category_id": str(cat.id), "name": "Renamed MCP Cat", "apply": True},
    )
    assert upd_cat["applied"] is True

    # Connections, reconciliation suggestions, asset income summary
    conns = await call_tool(session, ext_ctx, "list_connections", {})
    assert conns["total"] >= 1
    recs = await call_tool(session, ext_ctx, "list_reconciliation_suggestions", {})
    assert recs["total"] == 0
    inc = await call_tool(session, ext_ctx, "get_asset_income_summary", {})
    assert "by_month" in inc or isinstance(inc, dict)

    # Group settlement create + delete
    grp = Group(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Trip",
        default_currency="EUR",
    )
    m1 = GroupMember(id=uuid.uuid4(), group_id=grp.id, name="Me", is_self=True, linked_user_id=test_user.id)
    m2 = GroupMember(id=uuid.uuid4(), group_id=grp.id, name="Alex", is_self=False)
    session.add_all([grp, m1, m2])
    await session.commit()

    settled = await call_tool(
        session,
        ext_ctx,
        "propose_create_group_settlement",
        {
            "group_id": str(grp.id),
            "from_member_id": str(m1.id),
            "to_member_id": str(m2.id),
            "amount": 25,
            "currency": "EUR",
            "apply": True,
        },
    )
    assert settled["applied"] is True

    del_settled = await call_tool(
        session,
        ext_ctx,
        "propose_delete_group_settlement",
        {"group_id": str(grp.id), "settlement_id": settled["id"], "apply": True},
    )
    assert del_settled["applied"] is True
