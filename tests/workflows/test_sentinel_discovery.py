from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from tests.workflows.helpers import (
    InMemoryGateway,
    InMemoryGatewayContext,
    SimulatedAccount,
    SimulatedTransaction,
)
from ymca.cli import main
from ymca.conversion import FULL_HISTORY_SINCE_DATE
from ymca.memo import SENTINEL_PAYEE_NAME
from ymca.models import AppState, PlanState
from ymca.state import load_state, save_state


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InMemoryGateway:
    config = tmp_path / "config.yaml"
    config.write_text(
        """version: 1
plan: {alias: personal, name: Example Plan, base_currency: USD}
accounts:
  wallet: {name: Wallet, currency: HKD, track_local_balance: true}
fx_rates:
  HKD: {rate: "7.8", divide_to_base: true}
""",
        encoding="utf-8",
    )
    sentinel = SimulatedTransaction(
        id="existing",
        account_id="hkd",
        date=date(2026, 1, 1),
        amount_milliunits=0,
        memo="12.00 HKD [YMCA-BAL]",
        payee_name=SENTINEL_PAYEE_NAME,
        cleared="reconciled",
    )
    client = InMemoryGateway(
        plan_id="plan",
        plan_name="Example Plan",
        accounts=(SimulatedAccount("hkd", "Wallet"), SimulatedAccount("other", "Other")),
        transactions=(
            replace(sentinel, id="deleted", deleted=True),
            replace(sentinel, id="wrong-account", account_id="other"),
            sentinel,
        ),
    )
    monkeypatch.setenv("YMCA_CONFIG_PATH", str(config))
    monkeypatch.setenv("YMCA_STATE_PATH", str(tmp_path / "state.yaml"))
    monkeypatch.setattr("ymca.cli.sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("ymca.cli.load_api_key", lambda **_: "fake")
    monkeypatch.setattr("ymca.cli.YnabClient", lambda _: InMemoryGatewayContext(client))
    return client


@pytest.mark.parametrize("saved_id", [None, "missing", "deleted", "wrong-account"])
def test_sync_recovers_sentinel_outside_delta(
    tmp_path: Path, gateway: InMemoryGateway, saved_id: str | None
) -> None:
    state_path = tmp_path / "state.yaml"
    prior = PlanState(
        plan_id="plan",
        account_ids={"wallet": "hkd"},
        server_knowledge=1,
        sentinel_ids={"wallet": saved_id} if saved_id else {},
    )
    save_state(state_path, AppState(version=1, plans={"personal": prior}))

    assert main(["sync", "--apply"]) == 0
    assert not gateway.created_transactions
    assert not gateway.updates
    assert load_state(state_path).plans["personal"].sentinel_ids == {"wallet": "existing"}
    assert gateway.list_transactions_by_account_calls == [
        ("plan", "hkd", FULL_HISTORY_SINCE_DATE, 1),
        ("plan", "hkd", FULL_HISTORY_SINCE_DATE, None),
    ]

    # The next quiet delta can use the recovered ID directly.
    gateway.list_transactions_by_account_calls.clear()
    assert main(["sync", "--apply"]) == 0
    assert gateway.list_transactions_by_account_calls == [
        ("plan", "hkd", FULL_HISTORY_SINCE_DATE, 1)
    ]


def test_bootstrap_reuses_older_sentinel_without_processing_other_history(
    gateway: InMemoryGateway,
) -> None:
    old = SimulatedTransaction(
        id="old",
        account_id="hkd",
        date=date(2026, 1, 2),
        amount_milliunits=7800,
        memo="Older than bootstrap",
        cleared="cleared",
    )
    gateway.add_transaction(old)
    gateway.add_transaction(replace(old, id="new", date=date(2026, 2, 1), memo="In scope"))

    assert main(["sync", "--apply", "--bootstrap-since", "2026-02-01"]) == 0
    assert not gateway.created_transactions
    assert gateway.detail("old").memo == "Older than bootstrap"
    assert gateway.detail("new").amount_milliunits == 1000
    assert gateway.detail("existing").memo == "19.80 HKD [YMCA-BAL]"


def test_visible_sentinel_is_cached_without_an_extra_scan(
    tmp_path: Path, gateway: InMemoryGateway
) -> None:
    assert main(["sync", "--apply", "--bootstrap-since", "2026-01-01"]) == 0
    assert not gateway.updates
    assert not gateway.created_transactions
    assert len(gateway.list_transactions_by_account_calls) == 1
    state = load_state(tmp_path / "state.yaml")
    assert state.plans["personal"].sentinel_ids == {"wallet": "existing"}


@pytest.mark.parametrize(
    "args", [("--rebuild-balance",), ("--bootstrap-since", FULL_HISTORY_SINCE_DATE.isoformat())]
)
def test_full_scan_without_a_sentinel_needs_no_discovery_scan(
    gateway: InMemoryGateway, args: tuple[str, ...]
) -> None:
    gateway.delete_transaction("plan", "existing")
    assert main(["sync", *args]) == 0
    assert gateway.list_transactions_by_account_calls == [
        ("plan", "hkd", FULL_HISTORY_SINCE_DATE, None)
    ]
