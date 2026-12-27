from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from _pytest.capture import CaptureFixture
from pytest import MonkeyPatch

from deprecated.one_off_scripts import (
    fix_double_converted_transactions,
    get_account_delta,
    migrate_legacy_fx_memos,
)
from tests.workflows.helpers import (
    InMemoryGateway,
    InMemoryGatewayContext,
    SimulatedAccount,
    SimulatedTransaction,
)
from ymca.cli import main
from ymca.memo import SENTINEL_PAYEE_NAME
from ymca.models import RemoteSubTransaction, TransactionUpdateRequest
from ymca.state import load_state


def _write_config(
    path: Path,
    *,
    track_local_balance: bool = False,
    include_gbp: bool = False,
) -> None:
    gbp_block = (
        """
  travel_gbp:
    name: Travel GBP
    currency: GBP
    enabled: true
"""
        if include_gbp
        else ""
    )
    tracking_line = "    track_local_balance: true\n" if track_local_balance else ""
    config_text = f"""version: 1
secrets:
  api_key_file: ./ynab_api_key
plan:
  alias: personal
  name: Example Plan
  base_currency: USD
accounts:
  travel_hkd:
    name: Travel HKD
    currency: HKD
    enabled: true
{tracking_line}{gbp_block}fx_rates:
  HKD:
    rate: "7.8"
    divide_to_base: true
"""
    if include_gbp:
        config_text += """  GBP:
    rate: "1.35"
    divide_to_base: false
"""
    path.write_text(config_text, encoding="utf-8")


def _patch_cli_gateway(
    monkeypatch: MonkeyPatch,
    *,
    gateway: InMemoryGateway,
    config_path: Path,
    state_path: Path,
) -> None:
    monkeypatch.setenv("YMCA_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("YMCA_STATE_PATH", str(state_path))
    monkeypatch.setattr("ymca.cli.load_api_key", lambda **_: "secret")
    monkeypatch.setattr("ymca.cli.YnabClient", lambda api_key: InMemoryGatewayContext(gateway))


def _patch_script_gateway(
    monkeypatch: MonkeyPatch,
    module_name: str,
    gateway: InMemoryGateway,
) -> None:
    monkeypatch.setattr(f"{module_name}.load_api_key", lambda **_: "secret")
    monkeypatch.setattr(
        f"{module_name}.YnabClient",
        lambda api_key: InMemoryGatewayContext(gateway),
    )


def test_sync_apply_then_quiet_delta_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-1",
                date=date(2026, 4, 10),
                amount_milliunits=-12340,
                memo="Dinner",
                account_id="acct-hkd",
                payee_name="Dinner",
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    first_exit = main(["sync", "--apply", "--bootstrap-since", "2026-04-01"])
    first_output = capsys.readouterr()

    assert first_exit == 0
    assert "Writes applied: 1" in first_output.out
    converted = gateway.detail("txn-1")
    assert converted.amount_milliunits == -1580
    assert converted.amount_milliunits % 10 == 0
    assert converted.memo == "Dinner | [FX] -12.34 HKD (rate: 7.8 HKD/USD)"

    saved_state = load_state(state_path)
    saved_knowledge = saved_state.plans["personal"].server_knowledge
    assert saved_knowledge is not None

    writes_before_second_run = len(gateway.updates)
    second_exit = main(["sync", "--apply"])
    second_output = capsys.readouterr()

    assert second_exit == 0
    assert "Fetched transactions: 0" in second_output.out
    assert "Prepared updates: 0" in second_output.out
    assert len(gateway.updates) == writes_before_second_run
    assert load_state(state_path).plans["personal"].server_knowledge == saved_knowledge


def test_sync_bootstrap_and_account_filter_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path, include_gbp=True)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(
            SimulatedAccount(id="acct-hkd", name="Travel HKD"),
            SimulatedAccount(id="acct-gbp", name="Travel GBP"),
        ),
        transactions=(
            SimulatedTransaction(
                id="txn-hkd",
                date=date(2026, 4, 10),
                amount_milliunits=-12340,
                memo="HKD spend",
                account_id="acct-hkd",
                payee_name="HKD spend",
            ),
            SimulatedTransaction(
                id="txn-gbp",
                date=date(2026, 4, 10),
                amount_milliunits=-1000,
                memo="GBP spend",
                account_id="acct-gbp",
                payee_name="GBP spend",
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    exit_code = main(
        ["sync", "--apply", "--bootstrap-since", "2026-04-01", "--account", "travel_hkd"]
    )
    output = capsys.readouterr()

    assert exit_code == 0
    assert "Writes applied: 1" in output.out
    assert gateway.detail("txn-hkd").amount_milliunits == -1580
    assert gateway.detail("txn-gbp").amount_milliunits == -1000
    assert gateway.detail("txn-gbp").memo == "GBP spend"
    partial = load_state(state_path).plans["personal"]
    assert partial.server_knowledge is None
    assert set(partial.account_server_knowledge) == {"travel_hkd"}

    # A repeat can use the account checkpoint. Only GBP still needs a bootstrap.
    assert main(["sync", "--apply", "--account", "travel_hkd"]) == 0
    prompts: list[str] = []

    def bootstrap(prompt: str) -> str:
        prompts.append(prompt)
        return "2026-04-01"

    monkeypatch.setattr("builtins.input", bootstrap)
    gateway.list_transactions_by_account_calls.clear()
    assert main(["sync", "--apply"]) == 0
    assert len(prompts) == 1
    assert gateway.list_transactions_by_account_calls[0][-1] == (
        partial.account_server_knowledge["travel_hkd"]
    )
    assert gateway.list_transactions_by_account_calls[1][2:] == (date(2026, 4, 1), None)
    assert gateway.detail("txn-gbp").amount_milliunits == -1350
    assert load_state(state_path).plans["personal"].account_server_knowledge == {}


def test_transaction_added_during_confirmation_remains_pending(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(SimulatedTransaction("first", date(2026, 4, 2), 7800, None, "acct-hkd"),),
    )
    _patch_cli_gateway(
        monkeypatch, gateway=gateway, config_path=config_path, state_path=tmp_path / "state.yaml"
    )

    def confirm(prompt: str) -> str:
        gateway.add_transaction(
            SimulatedTransaction("next", date(2026, 4, 3), 7800, None, "acct-hkd")
        )
        return "yes"

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", confirm)
    assert main(["sync", "--bootstrap-since", "2026-04-01"]) == 0
    assert gateway.detail("next").memo is None
    assert main(["sync", "--apply"]) == 0
    assert [update.transaction_id for update in gateway.updates] == ["first", "next"]


def test_filtered_apply_preserves_other_deltas_without_replaying_deletes(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path, track_local_balance=True, include_gbp=True)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(
            SimulatedAccount(id="acct-hkd", name="Travel HKD"),
            SimulatedAccount(id="acct-gbp", name="Travel GBP"),
        ),
        transactions=(
            SimulatedTransaction(
                "counted", date(2026, 4, 2), -7800, None, "acct-hkd", cleared="cleared"
            ),
        ),
    )
    _patch_cli_gateway(monkeypatch, gateway=gateway, config_path=config_path, state_path=state_path)
    assert main(["sync", "--apply", "--bootstrap-since", "2026-04-01"]) == 0
    prior = load_state(state_path).plans["personal"]
    sentinel = prior.sentinel_ids["travel_hkd"]
    assert gateway.detail(sentinel).memo == "-7.80 HKD [YMCA-BAL]"

    gateway.add_transaction(SimulatedTransaction("gbp", date(2026, 4, 3), -1000, None, "acct-gbp"))
    gateway.delete_transaction("plan-1", "counted")
    assert main(["sync", "--apply", "--account", "travel_hkd", "--account", "travel_hkd"]) == 0
    assert gateway.detail(sentinel).memo == "0.00 HKD [YMCA-BAL]"
    assert gateway.detail("gbp").memo is None
    partial = load_state(state_path).plans["personal"]
    assert partial.server_knowledge == prior.server_knowledge
    assert set(partial.account_server_knowledge) == {"travel_hkd"}

    gateway.list_transactions_by_account_calls.clear()
    assert main(["sync", "--apply", "--account", "travel_hkd", "--account", "travel_gbp"]) == 0
    assert [call[-1] for call in gateway.list_transactions_by_account_calls[:2]] == [
        partial.account_server_knowledge["travel_hkd"], prior.server_knowledge
    ]
    assert gateway.detail("gbp").amount_milliunits == -1350
    assert gateway.detail(sentinel).memo == "0.00 HKD [YMCA-BAL]"
    final = load_state(state_path).plans["personal"]
    assert final.server_knowledge != prior.server_knowledge
    assert final.account_server_knowledge == {}


def test_tracking_uncleared_then_cleared_updates_sentinel(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    """Uncleared first sync: ``[FX]`` and zero sentinel; after clear: ``[FX+]`` and balance."""
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path, track_local_balance=True)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-uc",
                date=date(2026, 4, 10),
                amount_milliunits=-12340,
                memo="Track after clear",
                account_id="acct-hkd",
                payee_name="Track after clear",
                cleared="uncleared",
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    first_exit = main(["sync", "--apply", "--bootstrap-since", "2026-04-01"])
    capsys.readouterr()

    assert first_exit == 0
    first_txn = gateway.detail("txn-uc")
    assert "[FX] -12.34 HKD (rate: 7.8 HKD/USD)" in (first_txn.memo or "")
    assert "[FX+]" not in (first_txn.memo or "")
    sentinel_first = gateway.find_active_transaction_by_payee(
        SENTINEL_PAYEE_NAME, account_id="acct-hkd"
    )
    assert "0.00 HKD [YMCA-BAL]" in (sentinel_first.memo or "")

    gateway.set_cleared("txn-uc", "cleared")
    second_exit = main(["sync", "--apply"])
    capsys.readouterr()

    assert second_exit == 0
    cleared_txn = gateway.detail("txn-uc")
    assert "[FX+] -12.34 HKD (rate: 7.8 HKD/USD)" in (cleared_txn.memo or "")
    sentinel_second = gateway.find_active_transaction_by_payee(
        SENTINEL_PAYEE_NAME, account_id="acct-hkd"
    )
    assert "-12.34 HKD [YMCA-BAL]" in (sentinel_second.memo or "")


def test_local_currency_tracking_lifecycle_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path, track_local_balance=True)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-1",
                date=date(2026, 4, 10),
                amount_milliunits=-12340,
                memo="Tracked spend",
                account_id="acct-hkd",
                payee_name="Tracked spend",
                cleared="cleared",
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    first_exit = main(["sync", "--apply", "--bootstrap-since", "2026-04-01"])
    first_output = capsys.readouterr()

    assert first_exit == 0
    assert "Sentinel writes: 1 (1 created)" in first_output.out
    tracked = gateway.detail("txn-1")
    assert "[FX+] -12.34 HKD (rate: 7.8 HKD/USD)" in (tracked.memo or "")
    sentinel = gateway.find_active_transaction_by_payee(
        SENTINEL_PAYEE_NAME, account_id="acct-hkd"
    )
    assert "-12.34 HKD [YMCA-BAL]" in (sentinel.memo or "")

    saved_state = load_state(state_path)
    sentinel_id = saved_state.plans["personal"].sentinel_ids["travel_hkd"]
    gateway.delete_transaction("plan-1", "txn-1")

    second_exit = main(["sync", "--apply"])
    second_output = capsys.readouterr()

    assert second_exit == 0
    assert "Sentinel writes: 1" in second_output.out
    updated_sentinel = gateway.detail(sentinel_id)
    assert "0.00 HKD [YMCA-BAL]" in (updated_sentinel.memo or "")

    gateway.update_transaction(
        "plan-1",
        TransactionUpdateRequest(
            transaction_id=sentinel_id,
            amount_milliunits=None,
            memo="9,999.99 HKD [YMCA-BAL]",
            flag_color=None,
        ),
    )
    rebuild_exit = main(["sync", "--rebuild-balance", "--apply", "--account", "travel_hkd"])
    rebuild_output = capsys.readouterr()

    assert rebuild_exit == 0
    assert "Balance mode: REBUILD (full scan)" in rebuild_output.out
    rebuilt_sentinel = gateway.detail(sentinel_id)
    assert "0.00 HKD [YMCA-BAL]" in (rebuilt_sentinel.memo or "")

    writes_before_quiet_run = len(gateway.updates)
    quiet_exit = main(["sync", "--apply"])
    quiet_output = capsys.readouterr()

    assert quiet_exit == 0
    assert "Sentinel writes:" not in quiet_output.out
    assert len(gateway.updates) == writes_before_quiet_run


def test_new_cleared_transaction_does_not_report_drift_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    """A cleared row entered since the last sync must not trip the tolerance check.

    YNAB reports ``cleared_balance`` before this run's FX writes land, so the
    new row is still counted at its pre-conversion source amount. Comparing the
    tracked balance against that raw figure reports the whole FX spread as
    drift (see docs/edge-cases.md E34).
    """
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path, track_local_balance=True)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-seed",
                date=date(2026, 4, 10),
                amount_milliunits=780000,
                memo="Seed",
                account_id="acct-hkd",
                payee_name="Seed",
                cleared="cleared",
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    seed_exit = main(["sync", "--apply", "--bootstrap-since", "2026-04-01"])
    seed_output = capsys.readouterr()

    assert seed_exit == 0
    assert "DRIFT" not in seed_output.out
    assert gateway.detail("txn-seed").amount_milliunits == 100000
    assert "780.00 HKD [YMCA-BAL]" in (
        gateway.find_active_transaction_by_payee(
            SENTINEL_PAYEE_NAME, account_id="acct-hkd"
        ).memo
        or ""
    )

    gateway.add_transaction(
        SimulatedTransaction(
            id="txn-new",
            date=date(2026, 4, 12),
            amount_milliunits=78000,
            memo="Entered as cleared",
            account_id="acct-hkd",
            payee_name="Entered as cleared",
            cleared="cleared",
        )
    )

    dry_run_exit = main(["sync"])
    dry_run_output = capsys.readouterr()

    assert dry_run_exit == 0
    assert "Prepared updates: 1" in dry_run_output.out
    assert "DRIFT" not in dry_run_output.out

    apply_exit = main(["sync", "--apply"])
    apply_output = capsys.readouterr()

    assert apply_exit == 0
    assert "DRIFT" not in apply_output.out
    assert gateway.detail("txn-new").amount_milliunits == 10000
    assert "858.00 HKD [YMCA-BAL]" in (
        gateway.find_active_transaction_by_payee(
            SENTINEL_PAYEE_NAME, account_id="acct-hkd"
        ).memo
        or ""
    )

    quiet_exit = main(["sync"])
    quiet_output = capsys.readouterr()

    assert quiet_exit == 0
    assert "DRIFT" not in quiet_output.out


def test_hand_edited_converted_row_still_reports_drift_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    """Projecting pending conversions must not mask the §12.8 hand-edit drift.

    An already-converted row keeps its ``already-converted`` skip, so it never
    joins the pending-conversion projection and its edit still surfaces.
    """
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path, track_local_balance=True)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-seed",
                date=date(2026, 4, 10),
                amount_milliunits=780000,
                memo="Seed",
                account_id="acct-hkd",
                payee_name="Seed",
                cleared="cleared",
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    seed_exit = main(["sync", "--apply", "--bootstrap-since", "2026-04-01"])
    capsys.readouterr()

    assert seed_exit == 0

    gateway.set_amount("txn-seed", 500000)

    drifted_exit = main(["sync"])
    drifted_output = capsys.readouterr()

    assert drifted_exit == 0
    assert "Prepared updates: 0" in drifted_output.out
    assert "DRIFT beyond 0.02" in drifted_output.out
    assert "ymca sync --rebuild-balance" in drifted_output.out


@pytest.mark.parametrize("filtered", [False, True])
def test_transfer_tracking_partial_clear_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    filtered: bool,
) -> None:
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    config_path.write_text(
        """version: 1
secrets:
  api_key_file: ./ynab_api_key
plan:
  alias: personal
  name: Example Plan
  base_currency: USD
accounts:
  wallet_out:
    name: Wallet Out
    currency: HKD
    enabled: true
    track_local_balance: true
  wallet_in:
    name: Wallet In
    currency: HKD
    enabled: true
    track_local_balance: true
fx_rates:
  HKD:
    rate: "7.8"
    divide_to_base: true
""",
        encoding="utf-8",
    )
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(
            SimulatedAccount(id="acct-out", name="Wallet Out"),
            SimulatedAccount(id="acct-in", name="Wallet In"),
        ),
        transactions=(
            SimulatedTransaction(
                id="txn-out",
                date=date(2026, 4, 10),
                amount_milliunits=-12340,
                memo="Move",
                account_id="acct-out",
                transfer_account_id="acct-in",
                transfer_transaction_id="txn-in",
                payee_name="Move",
                cleared="cleared",
            ),
            SimulatedTransaction(
                id="txn-in",
                date=date(2026, 4, 10),
                amount_milliunits=12340,
                memo="Move",
                account_id="acct-in",
                transfer_account_id="acct-out",
                transfer_transaction_id="txn-out",
                payee_name="Move",
                cleared="cleared" if filtered else "uncleared",
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    scope = ["--account", "wallet_out"] if filtered else []
    first_exit = main(["sync", "--apply", "--bootstrap-since", "2026-04-01", *scope])
    first_output = capsys.readouterr()

    assert first_exit == 0
    created = 1 if filtered else 2
    assert f"Sentinel writes: {created} ({created} created)" in first_output.out
    assert gateway.detail("txn-out").memo == "Move | [FX→] +/-12.34 HKD (rate: 7.8 HKD/USD)"
    assert gateway.detail("txn-in").memo == "Move | [FX→] +/-12.34 HKD (rate: 7.8 HKD/USD)"

    if filtered:
        # The incoming leg is already cleared, but its balance hasn't been synced.
        monkeypatch.setattr("builtins.input", lambda _: "2026-04-01")
    else:
        gateway.set_cleared("txn-in", "cleared")

    second_exit = main(["sync", "--apply"])
    second_output = capsys.readouterr()

    assert second_exit == 0
    assert "Sentinel writes:" in second_output.out
    assert gateway.detail("txn-out").memo == "Move | [FX+] +/-12.34 HKD (rate: 7.8 HKD/USD)"
    assert gateway.detail("txn-in").memo == "Move | [FX+] +/-12.34 HKD (rate: 7.8 HKD/USD)"
    assert "-12.34 HKD [YMCA-BAL]" in (
        gateway.find_active_transaction_by_payee(
            SENTINEL_PAYEE_NAME,
            account_id="acct-out",
        ).memo
        or ""
    )
    assert "12.34 HKD [YMCA-BAL]" in (
        gateway.find_active_transaction_by_payee(
            SENTINEL_PAYEE_NAME,
            account_id="acct-in",
        ).memo
        or ""
    )

    gateway.set_cleared("txn-in", "uncleared")

    third_exit = main(["sync", "--apply"])
    capsys.readouterr()

    assert third_exit == 0
    assert gateway.detail("txn-out").memo == "Move | [FX→] +/-12.34 HKD (rate: 7.8 HKD/USD)"
    assert gateway.detail("txn-in").memo == "Move | [FX→] +/-12.34 HKD (rate: 7.8 HKD/USD)"
    assert "-12.34 HKD [YMCA-BAL]" in (
        gateway.find_active_transaction_by_payee(
            SENTINEL_PAYEE_NAME,
            account_id="acct-out",
        ).memo
        or ""
    )
    assert "0.00 HKD [YMCA-BAL]" in (
        gateway.find_active_transaction_by_payee(
            SENTINEL_PAYEE_NAME,
            account_id="acct-in",
        ).memo
        or ""
    )


def test_rebuild_tracking_errors_for_split_transfer_parent_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.yaml"
    _write_config(config_path, track_local_balance=True)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(
            SimulatedAccount(id="acct-hkd", name="Travel HKD"),
            SimulatedAccount(id="acct-cash", name="Cash"),
        ),
        transactions=(
            SimulatedTransaction(
                id="txn-split-out",
                date=date(2026, 4, 10),
                amount_milliunits=-78000,
                memo="FPS | [FX] -/+78 HKD (rate: 0.12821 USD/HKD)",
                account_id="acct-hkd",
                transfer_account_id="acct-cash",
                transfer_transaction_id="txn-split-in",
                payee_id="11111111-1111-1111-1111-111111111111",
                payee_name="Transfer : Cash",
                cleared="cleared",
                subtransaction_count=2,
                subtransactions=(
                    RemoteSubTransaction(
                        amount_milliunits=-39000,
                        category_id="22222222-2222-2222-2222-222222222222",
                        memo="Food",
                    ),
                    RemoteSubTransaction(
                        amount_milliunits=-39000,
                        category_id="33333333-3333-3333-3333-333333333333",
                        memo="Taxi",
                    ),
                ),
            ),
        ),
    )
    _patch_cli_gateway(
        monkeypatch,
        gateway=gateway,
        config_path=config_path,
        state_path=state_path,
    )

    exit_code = main(["sync", "--rebuild-balance", "--apply", "--account", "travel_hkd"])
    output = capsys.readouterr()

    assert exit_code == 1
    assert "YNAB's API cannot update transfer transactions with split categories" in (
        output.err
    )
    assert "YNAB web UI" in output.err
    assert "txn-split-out" in output.err
    assert "[FX→] -/+78 HKD" in output.err
    assert "Mode: APPLY" not in output.out
    assert gateway.update_batches == []
    assert gateway.updates == []
    assert gateway.created_transactions == []
    assert gateway.detail("txn-split-out").memo == "FPS | [FX] -/+78 HKD (rate: 0.12821 USD/HKD)"


def test_migrate_legacy_memo_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-legacy",
                date=date(2026, 4, 10),
                amount_milliunits=-12340,
                memo="-12.34 HKD (FX rate: 7.8) · FPS",
                account_id="acct-hkd",
                payee_name="Legacy",
            ),
        ),
    )
    _patch_script_gateway(
        monkeypatch,
        "deprecated.one_off_scripts.migrate_legacy_fx_memos",
        gateway,
    )

    exit_code = migrate_legacy_fx_memos.main(["--config", str(config_path), "--apply"])
    output = capsys.readouterr()

    assert exit_code == 0
    assert "Prepared memo migrations: 1" in output.out
    assert gateway.detail("txn-legacy").memo == "FPS | [FX] -12.34 HKD (rate: 7.8 USD/HKD)"


def test_migrate_legacy_split_transfer_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(
            SimulatedAccount(id="acct-hkd", name="Travel HKD"),
            SimulatedAccount(id="acct-cash", name="Cash"),
        ),
        transactions=(
            SimulatedTransaction(
                id="txn-split-out",
                date=date(2026, 4, 10),
                amount_milliunits=-78000,
                memo="-/+78 HKD (FX rate: 0.12821) · FPS",
                account_id="acct-hkd",
                transfer_account_id="acct-cash",
                transfer_transaction_id="txn-split-in",
                payee_id="11111111-1111-1111-1111-111111111111",
                payee_name="Transfer : Cash",
                cleared="cleared",
                approved=True,
                subtransaction_count=2,
                flag_color="blue",
                subtransactions=(
                    RemoteSubTransaction(
                        amount_milliunits=-39000,
                        category_id="22222222-2222-2222-2222-222222222222",
                        memo="Food",
                    ),
                    RemoteSubTransaction(
                        amount_milliunits=-39000,
                        category_id="33333333-3333-3333-3333-333333333333",
                        memo="Taxi",
                    ),
                ),
            ),
            SimulatedTransaction(
                id="txn-split-in",
                date=date(2026, 4, 10),
                amount_milliunits=78000,
                memo="Cash transfer",
                account_id="acct-cash",
                transfer_account_id="acct-hkd",
                transfer_transaction_id="txn-split-out",
                payee_name="Transfer : Travel HKD",
                cleared="cleared",
            ),
        ),
    )
    _patch_script_gateway(
        monkeypatch,
        "deprecated.one_off_scripts.migrate_legacy_fx_memos",
        gateway,
    )

    exit_code = migrate_legacy_fx_memos.main(["--config", str(config_path), "--apply"])
    output = capsys.readouterr()

    assert exit_code == 0
    assert "Prepared memo migrations: 1" in output.out
    assert "Writes applied: 1" in output.out
    assert gateway.update_batches == []
    assert len(gateway.updates) == 1
    request = gateway.updates[0]
    assert request.transaction_id == "txn-split-out"
    assert request.amount_milliunits == -78000
    assert request.account_id == "acct-hkd"
    assert request.date == date(2026, 4, 10)
    assert request.payee_id == "11111111-1111-1111-1111-111111111111"
    assert request.payee_name == "Transfer : Cash"
    assert request.cleared == "cleared"
    assert request.approved is True
    assert request.flag_color == "blue"
    assert len(request.subtransactions) == 2
    assert request.subtransactions[0].category_id == (
        "22222222-2222-2222-2222-222222222222"
    )
    assert gateway.detail("txn-split-out").memo == "FPS | [FX] -/+78 HKD (rate: 0.12821 USD/HKD)"
    assert gateway.detail("txn-split-in").memo == "FPS | [FX] -/+78 HKD (rate: 0.12821 USD/HKD)"


def test_fix_double_converted_transaction_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-double",
                date=date(2026, 4, 10),
                amount_milliunits=78520,
                memo=(
                    "612.49 HKD (FX rate: 0.12821) · "
                    "[FX] 4,777.44 HKD (rate: 0.12821 USD/HKD)"
                ),
                account_id="acct-hkd",
                payee_name="Double",
            ),
        ),
    )
    _patch_script_gateway(
        monkeypatch,
        "deprecated.one_off_scripts.fix_double_converted_transactions",
        gateway,
    )

    exit_code = fix_double_converted_transactions.main(
        ["--config", str(config_path), "--apply"]
    )
    output = capsys.readouterr()

    assert exit_code == 0
    assert "Prepared fixes: 1" in output.out
    repaired = gateway.detail("txn-double")
    assert repaired.amount_milliunits == 612490
    assert repaired.memo == "[FX] 4,777.44 HKD (rate: 0.12821 USD/HKD)"


def test_get_account_delta_workflow(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    gateway = InMemoryGateway(
        plan_id="plan-1",
        plan_name="Example Plan",
        accounts=(SimulatedAccount(id="acct-hkd", name="Travel HKD"),),
        transactions=(
            SimulatedTransaction(
                id="txn-old",
                date=date(2026, 4, 8),
                amount_milliunits=-1000,
                memo="Old",
                account_id="acct-hkd",
                payee_name="Old",
                modified_knowledge=2,
            ),
            SimulatedTransaction(
                id="txn-new",
                date=date(2026, 4, 10),
                amount_milliunits=-12340,
                memo="New",
                account_id="acct-hkd",
                payee_name="New",
                modified_knowledge=4,
            ),
        ),
    )
    _patch_script_gateway(
        monkeypatch,
        "deprecated.one_off_scripts.get_account_delta",
        gateway,
    )

    exit_code = get_account_delta.main(
        ["--config", str(config_path), "--last-server-knowledge", "3"]
    )
    output = capsys.readouterr()

    assert exit_code == 0
    assert "Fetched changed transactions: 1" in output.out
    assert "txn-new" not in output.out
    assert "- 2026-04-10 travel_hkd: -12.340" in output.out
