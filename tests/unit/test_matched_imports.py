from dataclasses import replace
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest

from tests.fakes import FakeGateway
from ymca.conversion import FULL_HISTORY_SINCE_DATE, build_prepared_conversion, execute_conversion
from ymca.errors import ApiError
from ymca.memo import SENTINEL_PAYEE_NAME
from ymca.models import (
    AccountConfig,
    AccountSnapshot,
    AppState,
    FxRule,
    PlanConfig,
    PlanState,
    PreparedConversion,
    RemoteAccount,
    RemotePlan,
    RemoteTransaction,
    RemoteTransactionDetail,
    TransactionSnapshot,
)

PLAN = PlanConfig(
    alias="personal",
    name="Example",
    base_currency="USD",
    accounts=(AccountConfig("card", "Card", "GBP", enabled=True, track_local_balance=True),),
    fx_rates={"GBP": FxRule(Decimal("1.35"), "1.35", divide_to_base=False)},
)
STATE = AppState(version=1, plans={"personal": PlanState("plan", {"card": "account"}, 0)})
POSTED = RemoteTransaction(
    id="posted",
    matched_transaction_id="import",
    date=date(2026, 4, 12),
    amount_milliunits=-13_500,
    memo="[FX] -10 GBP (rate: 1.35 USD/GBP)",
    account_id="account",
    transfer_account_id=None,
    transfer_transaction_id=None,
    cleared="cleared",
    deleted=False,
)
IMPORTED = replace(POSTED, id="import", matched_transaction_id="posted", memo=None)
SENTINEL = replace(
    POSTED,
    id="sentinel",
    date=date(2026, 1, 1),
    matched_transaction_id=None,
    payee_name=SENTINEL_PAYEE_NAME,
    memo="0.00 GBP [YMCA-BAL]",
    amount_milliunits=0,
    cleared="reconciled",
)


def _gateway(*responses: tuple[RemoteTransaction, ...]) -> FakeGateway:
    return FakeGateway(
        plans=(RemotePlan("plan", PLAN.name),),
        account_snapshots={
            "plan": AccountSnapshot((RemoteAccount("account", "Card", deleted=False),), 10)
        },
        transaction_details={},  # Any unexpected detail request fails the test.
        transaction_snapshots_by_account={
            "account": [
                TransactionSnapshot(rows, server_knowledge=knowledge)
                for knowledge, rows in enumerate(responses, start=10)
            ]
        },
    )


def _prepare(
    gateway: FakeGateway, *, bootstrap_since: date | None = None, rebuild: bool = False
) -> PreparedConversion:
    return build_prepared_conversion(
        plan=PLAN,
        state=STATE,
        gateway=gateway,
        selected_account_aliases=(),
        bootstrap_since=bootstrap_since,
        rebuild_balance=rebuild,
        prompt_for_start_date=lambda: pytest.fail("Unexpected bootstrap prompt"),
    )


def test_one_register_read_filters_multiple_matches_before_conversion_and_tracking() -> None:
    # Only one side of the second pair has a link. The hidden row has an FX
    # marker, while the visible one needs conversion. Neither clue decides visibility.
    visible = replace(
        IMPORTED, id="purchase", matched_transaction_id="other-import", amount_milliunits=-2000
    )
    hidden = replace(
        visible,
        id="other-import",
        matched_transaction_id=None,
        date=date(2026, 4, 8),
        memo="[FX] -2 GBP (rate: 1.35 USD/GBP)",
    )
    unrelated = replace(IMPORTED, id="unrelated", matched_transaction_id=None)
    gateway = _gateway(
        (SENTINEL, IMPORTED, POSTED, visible, hidden),
        (POSTED, visible, unrelated),
    )
    gateway.transaction_details[visible.id] = RemoteTransactionDetail(
        id=visible.id,
        date=visible.date,
        amount_milliunits=visible.amount_milliunits,
        memo=None,
        account_id=visible.account_id,
        transfer_account_id=None,
        transfer_transaction_id=None,
        deleted=False,
        subtransaction_count=0,
        cleared="cleared",
    )

    prepared = _prepare(gateway)

    assert gateway.list_transactions_by_account_calls == [
        ("plan", "account", FULL_HISTORY_SINCE_DATE, 0),
        ("plan", "account", hidden.date, None),
    ]
    assert prepared.fetched_transactions == 5
    assert prepared.fetched_account_knowledge == {"card": 10}
    assert prepared.fetched_server_knowledge == 10
    assert {s.transaction_id for s in prepared.skipped if s.reason == "hidden-import"} == {
        IMPORTED.id,
        hidden.id,
    }
    assert [u.transaction_id for u in prepared.updates] == [visible.id]
    (tracking,) = prepared.tracking
    assert tracking.new_balance_milliunits == -12_000
    assert [flip.transaction_id for flip in tracking.memo_flips] == [POSTED.id]


def test_match_to_already_counted_transfer_leaves_the_sentinel_unchanged() -> None:
    transfer = replace(
        POSTED,
        transfer_account_id="other-account",
        transfer_transaction_id="other-leg",
        memo="[FX+] +/-10 GBP (rate: 1.35 USD/GBP)",
    )
    sentinel = replace(SENTINEL, memo="-10.00 GBP [YMCA-BAL]")
    gateway = _gateway((transfer, IMPORTED, sentinel), (transfer,))
    prepared = _prepare(gateway)
    assert not prepared.updates
    assert {s.transaction_id: s.reason for s in prepared.skipped} == {
        IMPORTED.id: "hidden-import",
        transfer.id: "already-converted",
        sentinel.id: "sentinel",
    }
    (tracking,) = prepared.tracking
    assert not tracking.contributions
    assert not tracking.memo_flips
    assert tracking.new_balance_milliunits == -10_000
    assert tracking.update_sentinel is None


def test_only_hidden_side_in_delta_does_not_pull_register_entry_into_sync() -> None:
    gateway = _gateway((IMPORTED, SENTINEL), (POSTED,))
    prepared = _prepare(gateway)
    assert not prepared.updates
    assert not prepared.tracking[0].contributions
    assert not prepared.tracking[0].memo_flips
    assert any(s.reason == "hidden-import" for s in prepared.skipped)

    result = execute_conversion(prepared=prepared, state=STATE, gateway=gateway, apply_updates=True)
    assert result.saved_server_knowledge == 10
    assert not gateway.updates
    assert len(gateway.list_transactions_by_account_calls) == 2


def test_deleted_matched_row_still_reverses_its_counted_amount_without_a_lookup() -> None:
    deleted = replace(POSTED, deleted=True, memo="[FX+] -10 GBP (rate: 1.35 USD/GBP)")
    gateway = _gateway((deleted, replace(SENTINEL, memo="-10.00 GBP [YMCA-BAL]")))
    prepared = _prepare(gateway)
    assert len(gateway.list_transactions_by_account_calls) == 1
    assert prepared.tracking[0].new_balance_milliunits == 0
    assert not prepared.tracking[0].memo_flips
    assert any(s.reason == "deleted" for s in prepared.skipped)


@pytest.mark.parametrize("rebuild", [True, False])
def test_normal_register_reads_do_not_recheck_matches(rebuild: bool) -> None:
    gateway = _gateway((POSTED, SENTINEL))
    prepared = _prepare(
        gateway, bootstrap_since=None if rebuild else SENTINEL.date, rebuild=rebuild
    )
    assert len(gateway.list_transactions_by_account_calls) == 1
    assert prepared.tracking[0].new_balance_milliunits == -10_000


def test_register_lookup_failure_aborts_even_for_404() -> None:
    gateway = _gateway()
    with patch.object(
        gateway,
        "list_transactions_by_account",
        side_effect=[TransactionSnapshot((POSTED, IMPORTED), 10), ApiError("register", status=404)],
    ), pytest.raises(ApiError, match="register"):
        _prepare(gateway)
