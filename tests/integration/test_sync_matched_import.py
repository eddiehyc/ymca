"""Exercise YNAB's automatic matching of an import to an uncleared register entry."""

from datetime import date
from unittest.mock import patch
from uuid import uuid4

import pytest

from ymca.conversion import build_prepared_conversion, execute_conversion
from ymca.memo import SENTINEL_PAYEE_NAME
from ymca.models import AppState, PlanState

from .conftest import IntegrationEnvironment
from .helpers import (
    apply_account_tracking,
    build_new_transaction,
    build_plan_config,
    clear_active_plan_transactions,
    resolve_integration_accounts,
)


@pytest.mark.integration
def test_matched_import_counts_only_the_cleared_register_entry(
    integration_env: IntegrationEnvironment,
) -> None:
    gateway = integration_env.gateway
    plan_id = integration_env.plan.id
    accounts = resolve_integration_accounts(integration_env.accounts)
    plan = apply_account_tracking(
        build_plan_config(integration_env.plan.name, accounts), {"gbp_main"}
    )
    account_id = accounts.gbp.id
    today = date.today()
    # The API can match a posted import to a register entry with the same
    # amount and date. The bank's pending section itself is not exposed.
    original = build_new_transaction(
        account_id=account_id,
        date_=today,
        amount_milliunits=-13_500,
        payee_name="YMCA IT Matched Purchase",
        memo="[FX] -10 GBP (rate: 1.35 USD/GBP)",
    )
    original.approved = True
    imported = build_new_transaction(
        account_id=account_id,
        date_=today,
        amount_milliunits=-13_500,
        payee_name="YMCA IT Matched Purchase",
        memo=None,
        cleared="cleared",
    )
    imported.import_id = uuid4().hex
    try:
        gateway.create_transactions(plan_id, [original])
        before = gateway.list_transactions_by_account(plan_id, account_id, since_date=today)
        (register_entry,) = before.transactions
        assert register_entry.cleared == "uncleared"
        state = AppState(
            version=1,
            plans={
                plan.alias: PlanState(
                    plan_id=plan_id,
                    account_ids={"gbp_main": account_id},
                    server_knowledge=before.server_knowledge,
                )
            },
        )
        gateway.create_transactions(plan_id, [imported])
        with patch.object(
            gateway, "get_transaction_detail", wraps=gateway.get_transaction_detail
        ) as detail:
            prepared = build_prepared_conversion(
                plan=plan,
                state=state,
                gateway=gateway,
                selected_account_aliases=("gbp_main",),
                bootstrap_since=None,
                prompt_for_start_date=lambda: pytest.fail("Expected a delta sync"),
            )
        detail.assert_not_called()
        (hidden,) = [row for row in prepared.skipped if row.reason == "hidden-import"]
        assert not prepared.updates
        (tracking,) = prepared.tracking
        assert tracking.new_balance_milliunits == -10_000
        assert tracking.within_tolerance
        assert len(tracking.memo_flips) == 1
        assert tracking.memo_flips[0].transaction_id == register_entry.id

        execute_conversion(prepared=prepared, state=state, gateway=gateway, apply_updates=True)
        rows = gateway.list_plan_transactions_raw(plan_id)
        visible = next(row for row in rows if row.id == register_entry.id)
        assert hidden.transaction_id == str(visible.matched_transaction_id)
        assert visible.amount == -13_500
        assert "[FX+] -10 GBP" in visible.memo
        assert [r.memo for r in rows if r.payee_name == SENTINEL_PAYEE_NAME] == [
            "-10.00 GBP [YMCA-BAL]"
        ]
    finally:
        clear_active_plan_transactions(gateway, plan_id)
