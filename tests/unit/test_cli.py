from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from _pytest.capture import CaptureFixture
from pytest import MonkeyPatch

from tests.fakes import FakeGateway, FakeGatewayContext
from ymca.cli import (
    _parse_date_argument,
    _print_conversion_summary,
    _print_table,
    _prompt_for_start_date,
    _render_table,
    main,
)
from ymca.errors import ApiError
from ymca.models import (
    AccountConfig,
    AccountSnapshot,
    AppState,
    ConversionOutcome,
    FxRule,
    PlanConfig,
    PreparedConversion,
    PreparedUpdate,
    RemoteAccount,
    RemotePlan,
    RemoteTransaction,
    RemoteTransactionDetail,
    ResolvedBindings,
    SkippedTransaction,
    SyncRequest,
    TransactionSnapshot,
    TransactionUpdateRequest,
)
from ymca.state import load_state


def test_config_init_writes_template(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"

    exit_code = main(["config", "init", "--path", str(config_path)])

    assert exit_code == 0
    assert config_path.read_text(encoding="utf-8").startswith("version: 1")


def test_config_check_reports_success(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """version: 1
plan:
  alias: personal
  name: Example Plan
  base_currency: USD
accounts:
  travel_hkd:
    name: Travel HKD
    currency: HKD
    enabled: true
fx_rates:
  HKD:
    rate: "7.8"
    divide_to_base: true
""",
        encoding="utf-8",
    )

    gateway = FakeGateway(
        plans=(RemotePlan(id="plan-1", name="Example Plan"),),
        account_snapshots={
            "plan-1": AccountSnapshot(
                accounts=(RemoteAccount(id="acct-1", name="Travel HKD", deleted=False),),
                server_knowledge=1,
            )
        },
        transaction_details={},
    )

    monkeypatch.setattr(
        "ymca.cli.load_api_key",
        lambda **_: "secret",
    )
    monkeypatch.setenv("YMCA_STATE_PATH", str(tmp_path / "state.yaml"))
    monkeypatch.setattr("ymca.cli.YnabClient", lambda api_key: FakeGatewayContext(gateway))

    exit_code = main(["config", "check", "--path", str(config_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Config schema: OK" in captured.out
    assert "YNAB auth: OK" in captured.out
    assert "Account travel_hkd: OK" in captured.out
    assert "YNAB API requests: 2 this run; 2 / 200 in the rolling hour" in captured.out


@pytest.fixture
def sync_gateway(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> FakeGateway:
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
  travel_hkd:
    name: Travel HKD
    currency: HKD
    enabled: true
fx_rates:
  HKD:
    rate: "7.8"
    divide_to_base: true
""",
        encoding="utf-8",
    )

    gateway = FakeGateway(
        plans=(RemotePlan(id="plan-1", name="Example Plan"),),
        account_snapshots={
            "plan-1": AccountSnapshot(
                accounts=(RemoteAccount(id="acct-1", name="Travel HKD", deleted=False),),
                server_knowledge=1,
            )
        },
        transaction_details={
            "txn-1": RemoteTransactionDetail(
                id="txn-1",
                date=date(2026, 4, 10),
                amount_milliunits=12340,
                memo=None,
                account_id="acct-1",
                transfer_account_id=None,
                transfer_transaction_id=None,
                deleted=False,
                subtransaction_count=0,
            )
        },
        transaction_snapshots_by_account={
            "acct-1": [
                TransactionSnapshot(
                    transactions=(
                        RemoteTransaction(
                            id="txn-1",
                            date=date(2026, 4, 10),
                            amount_milliunits=12340,
                            memo=None,
                            account_id="acct-1",
                            transfer_account_id=None,
                            transfer_transaction_id=None,
                            deleted=False,
                        ),
                    ),
                    server_knowledge=44,
                ),
                TransactionSnapshot(transactions=(), server_knowledge=55),
            ]
        },
    )

    monkeypatch.setenv("YMCA_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("YMCA_STATE_PATH", str(state_path))
    monkeypatch.setattr(
        "ymca.cli.load_api_key",
        lambda **_: "secret",
    )
    monkeypatch.setattr("ymca.cli.YnabClient", lambda api_key: FakeGatewayContext(gateway))
    return gateway


def test_sync_apply_updates_state_file(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    sync_gateway: FakeGateway,
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("--apply must skip confirmation"))

    exit_code = main(["sync", "--apply", "--bootstrap-since", "2026-04-01"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Mode: APPLY" in captured.out
    assert "Mode: DRY RUN" not in captured.out
    assert "Writes applied: 1" in captured.out
    assert "this run;" in captured.out
    assert "/ 200 in the rolling hour" in captured.out
    saved_state = load_state(tmp_path / "state.yaml")
    assert saved_state.plans["personal"].server_knowledge == 55
    assert len(saved_state.api_request_times) == sync_gateway.request_count == 6


def test_sync_confirms_preview_without_repeating_reads(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    sync_gateway: FakeGateway,
) -> None:
    def confirm(prompt: str) -> str:
        output = capsys.readouterr().out
        assert "Mode: DRY RUN" in output
        assert "Prepared updates: 1" in output
        assert "[FX] 12.34 HKD" in output
        assert "[y/N]" in prompt
        assert not sync_gateway.updates
        assert sync_gateway.request_count == 4
        return " YES "

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", confirm)
    assert main(["sync", "--bootstrap-since", "2026-04-01"]) == 0

    output = capsys.readouterr().out
    assert "Prepared updates:" not in output
    assert "Writes applied: 1" in output
    assert "YNAB API requests: 6 this run; 6 / 200" in output
    assert len(sync_gateway.update_batches) == 1
    assert [call[-1] for call in sync_gateway.list_transactions_by_account_calls] == [None, 44]
    saved_state = load_state(tmp_path / "state.yaml")
    assert saved_state.plans["personal"].server_knowledge == 55
    assert len(saved_state.api_request_times) == 6


@pytest.mark.parametrize("answer", ["n", "no", "", None])
def test_sync_declines_keep_dry_run_and_record_reads(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    sync_gateway: FakeGateway,
    answer: str | None,
) -> None:
    prompts: list[str] = []

    def decline(prompt: str) -> str:
        prompts.append(prompt)
        if answer is None:
            raise EOFError
        return answer

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", decline)
    assert main(["sync", "--bootstrap-since", "2026-04-01"]) == 0

    assert len(prompts) == 1
    output = capsys.readouterr().out
    assert output.count("Mode: DRY RUN") == 1
    assert "Writes applied:" not in output
    assert not sync_gateway.updates
    saved_state = load_state(tmp_path / "state.yaml")
    assert not saved_state.plans
    assert len(saved_state.api_request_times) == sync_gateway.request_count == 4


@pytest.mark.parametrize(("stdin_tty", "stdout_tty"), [(False, True), (True, False)])
def test_sync_noninteractive_stays_dry(
    stdin_tty: bool,
    stdout_tty: bool,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    sync_gateway: FakeGateway,
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: stdin_tty)
    monkeypatch.setattr("sys.stdout.isatty", lambda: stdout_tty)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected prompt"))
    assert main(["sync", "--bootstrap-since", "2026-04-01"]) == 0
    assert "Mode: DRY RUN" in capsys.readouterr().out
    assert not sync_gateway.updates
    assert not load_state(tmp_path / "state.yaml").plans


def test_sync_can_confirm_a_checkpoint_without_writes(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
    sync_gateway: FakeGateway,
) -> None:
    sync_gateway.transaction_snapshots_by_account["acct-1"].pop(0)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    answers = iter(["maybe", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert main(["sync", "--bootstrap-since", "2026-04-01"]) == 0
    output = capsys.readouterr()
    assert "Prepared updates: 0" in output.out
    assert "Writes applied: 0" in output.out
    assert "Please enter" in output.err
    assert sync_gateway.request_count == 3
    assert load_state(tmp_path / "state.yaml").plans["personal"].server_knowledge == 55


def test_discover_hides_closed_accounts(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    gateway = FakeGateway(
        plans=(
            RemotePlan(
                id="plan-1",
                name="Example Plan",
                accounts=(
                    RemoteAccount(id="acct-1", name="Open HKD", deleted=False, closed=False),
                    RemoteAccount(id="acct-2", name="Closed HKD", deleted=False, closed=True),
                    RemoteAccount(id="acct-3", name="Deleted HKD", deleted=True, closed=False),
                ),
            ),
        ),
        account_snapshots={},
        transaction_details={},
    )

    monkeypatch.setattr("ymca.cli.load_api_key", lambda **_: "secret")
    monkeypatch.setenv("YMCA_STATE_PATH", str(tmp_path / "state.yaml"))
    monkeypatch.setattr("ymca.cli.YnabClient", lambda api_key: FakeGatewayContext(gateway))

    exit_code = main(["discover"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Plan: Example Plan" in captured.out
    assert "Open HKD" in captured.out
    assert "Closed HKD" not in captured.out
    assert "Deleted HKD" not in captured.out
    assert "YNAB API requests: 1 this run; 1 / 200 in the rolling hour" in captured.out


def test_discover_accumulates_rolling_hour_across_runs(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    monkeypatch.setenv("YMCA_STATE_PATH", str(tmp_path / "state.yaml"))
    monkeypatch.setattr("ymca.cli.load_api_key", lambda **_: "secret")

    def _client(_api_key: str) -> FakeGatewayContext:
        return FakeGatewayContext(
            FakeGateway(
                plans=(RemotePlan(id="plan-1", name="Example Plan", accounts=()),),
                account_snapshots={},
                transaction_details={},
            )
        )

    monkeypatch.setattr("ymca.cli.YnabClient", _client)
    assert main(["discover"]) == 0
    capsys.readouterr()
    assert main(["discover"]) == 0
    captured = capsys.readouterr()
    assert "YNAB API requests: 1 this run; 2 / 200 in the rolling hour" in captured.out


def test_main_translates_ymca_error_to_exit_code_one(
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    def _raise(**_: object) -> str:
        raise ApiError("boom")

    monkeypatch.setattr("ymca.cli.load_api_key", _raise)

    exit_code = main(["discover"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Error: boom" in captured.err


def test_main_translates_keyboard_interrupt_to_one_thirty(
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    def _raise(**_: object) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("ymca.cli.load_api_key", _raise)

    exit_code = main(["discover"])
    captured = capsys.readouterr()

    assert exit_code == 130
    assert "Interrupted." in captured.err


def test_discover_reports_when_no_plans_are_returned(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    gateway = FakeGateway(plans=(), account_snapshots={}, transaction_details={})
    monkeypatch.setenv("YMCA_STATE_PATH", str(tmp_path / "state.yaml"))
    monkeypatch.setattr("ymca.cli.load_api_key", lambda **_: "secret")
    monkeypatch.setattr("ymca.cli.YnabClient", lambda api_key: FakeGatewayContext(gateway))

    exit_code = main(["discover"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "No YNAB plans found." in captured.out


def test_discover_reports_when_plan_has_no_accounts(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    gateway = FakeGateway(
        plans=(RemotePlan(id="plan-1", name="Empty Plan", accounts=()),),
        account_snapshots={},
        transaction_details={},
    )
    monkeypatch.setenv("YMCA_STATE_PATH", str(tmp_path / "state.yaml"))
    monkeypatch.setattr("ymca.cli.load_api_key", lambda **_: "secret")
    monkeypatch.setattr("ymca.cli.YnabClient", lambda api_key: FakeGatewayContext(gateway))

    exit_code = main(["discover"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Plan: Empty Plan" in captured.out
    assert "Accounts: none returned" in captured.out


def test_parse_date_argument_rejects_invalid_iso_date() -> None:
    import argparse

    with pytest.raises(argparse.ArgumentTypeError, match="Invalid date"):
        _parse_date_argument("2026/04/01")


def test_parse_date_argument_accepts_iso_date() -> None:
    assert _parse_date_argument("2026-04-01") == date(2026, 4, 1)


def test_prompt_for_start_date_retries_until_valid_input(
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
) -> None:
    responses = iter(["not-a-date", "2026-04-01"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(responses))

    result = _prompt_for_start_date()
    captured = capsys.readouterr()

    assert result == date(2026, 4, 1)
    assert "Invalid date" in captured.err


def test_missing_bootstrap_input_explains_start_date_flag(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str], sync_gateway: FakeGateway
) -> None:
    def no_input(prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", no_input)
    assert main(["sync", "--apply"]) == 1
    assert "--bootstrap-since YYYY-MM-DD" in capsys.readouterr().err
    assert not sync_gateway.updates


def test_print_conversion_summary_rejects_unexpected_outcome_type() -> None:
    with pytest.raises(RuntimeError, match="Unexpected conversion result"):
        _print_conversion_summary(object())


def test_render_table_returns_empty_string_for_no_rows() -> None:
    assert _render_table(("Date", "Amount"), ()) == ""


def test_print_table_is_silent_when_there_are_no_rows(
    capsys: CaptureFixture[str],
) -> None:
    _print_table(("Date", "Amount"), ())
    captured = capsys.readouterr()
    assert captured.out == ""


def test_render_table_aligns_numeric_columns_to_the_right() -> None:
    rendered = _render_table(
        ("Name", "Amount"),
        (("hkd", "12.340 HKD"), ("usd", "1.582 USD")),
        aligns=("left", "right"),
    )

    assert rendered.splitlines()[1] == "│ Name │     Amount │"
    assert " 12.340 HKD " in rendered
    assert "  1.582 USD " in rendered


def _sample_plan() -> PlanConfig:
    from decimal import Decimal

    return PlanConfig(
        alias="personal",
        name="Example Plan",
        base_currency="USD",
        accounts=(
            AccountConfig(alias="travel_hkd", name="Travel HKD", currency="HKD", enabled=True),
        ),
        fx_rates={"HKD": FxRule(rate=Decimal("7.8"), rate_text="7.8", divide_to_base=True)},
    )


def test_print_conversion_summary_renders_sync_and_skipped_details(
    capsys: CaptureFixture[str],
) -> None:
    plan = _sample_plan()
    prepared = PreparedConversion(
        bindings=ResolvedBindings(
            plan=plan,
            plan_id="plan-1",
            account_ids={"travel_hkd": "acct-1"},
        ),
        sync_request=SyncRequest(
            last_knowledge_of_server=117506,
            since_date=None,
            used_bootstrap=False,
        ),
        queried_account_ids=("acct-1",),
        fetched_transactions=2,
        fetched_server_knowledge=117506,
        updates=(
            PreparedUpdate(
                transaction_id="txn-1",
                date=date(2026, 4, 10),
                account_alias="travel_hkd",
                account_name="Travel HKD",
                is_transfer=False,
                source_currency="HKD",
                source_amount_milliunits=12340,
                converted_currency="USD",
                converted_amount_milliunits=1582,
                rate_text="7.8",
                pair_label="HKD/USD",
                old_memo="Dinner",
                new_memo="Dinner | [FX] 12.34 HKD (rate: 7.8 HKD/USD)",
                request=TransactionUpdateRequest(
                    transaction_id="txn-1",
                    amount_milliunits=1582,
                    memo="Dinner | [FX] 12.34 HKD (rate: 7.8 HKD/USD)",
                ),
            ),
        ),
        skipped=(
            SkippedTransaction(
                transaction_id="txn-2",
                date=date(2026, 4, 11),
                account_alias="travel_hkd",
                reason="already-converted",
            ),
            SkippedTransaction(
                transaction_id="txn-3",
                date=date(2026, 4, 12),
                account_alias=None,
                reason="deleted",
            ),
        ),
    )
    outcome = ConversionOutcome(
        prepared=prepared,
        applied=False,
        writes_performed=0,
        saved_server_knowledge=None,
        new_state=AppState(version=1, plans={}),
    )

    _print_conversion_summary(outcome)
    captured = capsys.readouterr()

    assert "Mode: DRY RUN" in captured.out
    assert "Sync: last_knowledge_of_server=117506" in captured.out
    assert "Updates:" in captured.out
    assert "12.340 HKD" in captured.out
    assert "1.582 USD" in captured.out
    assert "Skipped:" in captured.out
    assert "already-converted" in captured.out
    assert "<unknown>" in captured.out


def test_sync_argument_parser_rejects_old_convert_command() -> None:
    with pytest.raises(SystemExit):
        main(["convert"])


def test_sync_argument_parser_rejects_rebuild_and_bootstrap_together() -> None:
    with pytest.raises(SystemExit):
        main(["sync", "--rebuild-balance", "--bootstrap-since", "2026-04-01"])


def test_sync_errors_when_rebuild_balance_has_no_tracked_account(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    capsys: CaptureFixture[str],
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
  travel_hkd:
    name: Travel HKD
    currency: HKD
    enabled: true
fx_rates:
  HKD:
    rate: "7.8"
    divide_to_base: true
""",
        encoding="utf-8",
    )
    gateway = FakeGateway(
        plans=(RemotePlan(id="plan-1", name="Example Plan"),),
        account_snapshots={
            "plan-1": AccountSnapshot(
                accounts=(RemoteAccount(id="acct-1", name="Travel HKD", deleted=False),),
                server_knowledge=1,
            )
        },
        transaction_details={},
    )
    monkeypatch.setenv("YMCA_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("YMCA_STATE_PATH", str(state_path))
    monkeypatch.setattr("ymca.cli.load_api_key", lambda **_: "secret")
    monkeypatch.setattr("ymca.cli.YnabClient", lambda api_key: FakeGatewayContext(gateway))

    exit_code = main(["sync", "--rebuild-balance"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "track_local_balance" in captured.err


def test_sync_summary_prints_tracking_block_and_within_tolerance(
    capsys: CaptureFixture[str],
) -> None:
    plan = PlanConfig(
        alias="personal",
        name="Example Plan",
        base_currency="USD",
        accounts=(
            AccountConfig(
                alias="travel_hkd",
                name="Travel HKD",
                currency="HKD",
                enabled=True,
                track_local_balance=True,
            ),
        ),
        fx_rates={
            "HKD": FxRule(
                rate=Decimal("7.8"), rate_text="7.8", divide_to_base=True
            )
        },
    )
    from ymca.models import NewTransactionRequest, PreparedTrackingUpdate

    prepared = PreparedConversion(
        bindings=ResolvedBindings(
            plan=plan,
            plan_id="plan-1",
            account_ids={"travel_hkd": "acct-1"},
        ),
        sync_request=SyncRequest(
            last_knowledge_of_server=1, since_date=None, used_bootstrap=False
        ),
        queried_account_ids=("acct-1",),
        fetched_transactions=0,
        fetched_server_knowledge=1,
        updates=(),
        skipped=(),
        tracking=(
            PreparedTrackingUpdate(
                account_alias="travel_hkd",
                currency="HKD",
                account_id="acct-1",
                account_name="Travel HKD",
                prior_sentinel=None,
                prior_balance_milliunits=0,
                contributions=(),
                ambiguous_transfers=(),
                new_balance_milliunits=123400,
                ynab_cleared_balance_milliunits=15820,
                stronger_currency="USD",
                drift_milliunits_stronger=0,
                within_tolerance=True,
                rebuild=False,
                create_sentinel=NewTransactionRequest(
                    account_id="acct-1",
                    date=date(2026, 4, 19),
                    amount_milliunits=0,
                    memo="123.40 HKD [YMCA-BAL]",
                    payee_name="[YMCA] Tracked Balance",
                    cleared="reconciled",
                ),
                update_sentinel=None,
            ),
        ),
    )
    outcome = ConversionOutcome(
        prepared=prepared,
        applied=True,
        writes_performed=0,
        saved_server_knowledge=1,
        new_state=AppState(version=1, plans={}),
        sentinel_writes=1,
        sentinels_created=1,
    )

    _print_conversion_summary(outcome)
    captured = capsys.readouterr()

    assert "Local currency tracking:" in captured.out
    assert "travel_hkd" in captured.out
    assert "HKD" in captured.out
    assert "(ok)" in captured.out
    assert "Sentinel writes: 1 (1 created)" in captured.out


def test_sync_summary_prints_contributions_and_ambiguous_transfers(
    capsys: CaptureFixture[str],
) -> None:
    plan = PlanConfig(
        alias="personal",
        name="Example Plan",
        base_currency="USD",
        accounts=(
            AccountConfig(
                alias="travel_hkd",
                name="Travel HKD",
                currency="HKD",
                enabled=True,
                track_local_balance=True,
            ),
        ),
        fx_rates={
            "HKD": FxRule(
                rate=Decimal("7.8"), rate_text="7.8", divide_to_base=True
            )
        },
    )
    from ymca.models import (
        AmbiguousTransfer,
        BalanceContribution,
        PreparedTrackingUpdate,
        TransactionUpdateRequest,
    )

    prepared = PreparedConversion(
        bindings=ResolvedBindings(
            plan=plan,
            plan_id="plan-1",
            account_ids={"travel_hkd": "acct-1"},
        ),
        sync_request=SyncRequest(
            last_knowledge_of_server=None, since_date=None, used_bootstrap=True
        ),
        queried_account_ids=("acct-1",),
        fetched_transactions=0,
        fetched_server_knowledge=1,
        updates=(),
        skipped=(),
        tracking=(
            PreparedTrackingUpdate(
                account_alias="travel_hkd",
                currency="HKD",
                account_id="acct-1",
                account_name="Travel HKD",
                prior_sentinel=None,
                prior_balance_milliunits=0,
                contributions=(
                    BalanceContribution(
                        transaction_id="t1",
                        signed_source_milliunits=1000,
                        reason="count",
                    ),
                ),
                ambiguous_transfers=(
                    AmbiguousTransfer(
                        transaction_id="ambig",
                        date=date(2026, 4, 10),
                        account_alias="travel_hkd",
                        memo_amount_milliunits=1000,
                        currency="HKD",
                    ),
                ),
                new_balance_milliunits=1000,
                ynab_cleared_balance_milliunits=128,
                stronger_currency="USD",
                drift_milliunits_stronger=0,
                within_tolerance=True,
                rebuild=True,
                create_sentinel=None,
                update_sentinel=TransactionUpdateRequest(
                    transaction_id="sentinel-1",
                    amount_milliunits=0,
                    memo="stub",
                ),
                memo_flips=(
                    TransactionUpdateRequest(
                        transaction_id="t1",
                        amount_milliunits=None,
                        memo="[FX+] 1.00 HKD (rate: 7.8 HKD/USD)",
                    ),
                ),
            ),
        ),
        rebuild_balance=True,
    )
    outcome = ConversionOutcome(
        prepared=prepared,
        applied=False,
        writes_performed=0,
        saved_server_knowledge=None,
        new_state=AppState(version=1, plans={}),
    )

    _print_conversion_summary(outcome)
    captured = capsys.readouterr()

    assert "Prepared updates: 0" in captured.out
    assert "Tracking memo updates: 1" in captured.out
    assert "Rows" in captured.out
    assert "│ update " in captured.out
    assert "Ambiguous 0-amount transfers (skipped):" in captured.out
    assert "ambig" in captured.out
    assert "Sync: full scan (no since_date, no server_knowledge)" in captured.out


def test_sync_summary_omits_sentinel_action_when_tracking_entry_is_noop(
    capsys: CaptureFixture[str],
) -> None:
    plan = PlanConfig(
        alias="personal",
        name="Example Plan",
        base_currency="USD",
        accounts=(
            AccountConfig(
                alias="travel_hkd",
                name="Travel HKD",
                currency="HKD",
                enabled=True,
                track_local_balance=True,
            ),
        ),
        fx_rates={
            "HKD": FxRule(
                rate=Decimal("7.8"), rate_text="7.8", divide_to_base=True
            )
        },
    )
    from ymca.models import PreparedTrackingUpdate

    prepared = PreparedConversion(
        bindings=ResolvedBindings(
            plan=plan,
            plan_id="plan-1",
            account_ids={"travel_hkd": "acct-1"},
        ),
        sync_request=SyncRequest(
            last_knowledge_of_server=1, since_date=None, used_bootstrap=False
        ),
        queried_account_ids=("acct-1",),
        fetched_transactions=0,
        fetched_server_knowledge=1,
        updates=(),
        skipped=(),
        tracking=(
            PreparedTrackingUpdate(
                account_alias="travel_hkd",
                currency="HKD",
                account_id="acct-1",
                account_name="Travel HKD",
                prior_sentinel=None,
                prior_balance_milliunits=123400,
                contributions=(),
                ambiguous_transfers=(),
                new_balance_milliunits=123400,
                ynab_cleared_balance_milliunits=15820,
                stronger_currency="USD",
                drift_milliunits_stronger=0,
                within_tolerance=True,
                rebuild=False,
                create_sentinel=None,
                update_sentinel=None,
            ),
        ),
        rebuild_balance=False,
    )
    outcome = ConversionOutcome(
        prepared=prepared,
        applied=False,
        writes_performed=0,
        saved_server_knowledge=None,
        new_state=AppState(version=1, plans={}),
    )

    _print_conversion_summary(outcome)
    captured = capsys.readouterr()

    assert "123.40" in captured.out
    assert "create" not in captured.out
    assert "│ update " not in captured.out


def test_sync_summary_warns_on_drift_beyond_tolerance(
    capsys: CaptureFixture[str],
) -> None:
    plan = PlanConfig(
        alias="personal",
        name="Example Plan",
        base_currency="USD",
        accounts=(
            AccountConfig(
                alias="travel_hkd",
                name="Travel HKD",
                currency="HKD",
                enabled=True,
                track_local_balance=True,
            ),
        ),
        fx_rates={
            "HKD": FxRule(
                rate=Decimal("7.8"), rate_text="7.8", divide_to_base=True
            )
        },
    )
    from ymca.models import NewTransactionRequest, PreparedTrackingUpdate

    prepared = PreparedConversion(
        bindings=ResolvedBindings(
            plan=plan,
            plan_id="plan-1",
            account_ids={"travel_hkd": "acct-1"},
        ),
        sync_request=SyncRequest(
            last_knowledge_of_server=None, since_date=None, used_bootstrap=True
        ),
        queried_account_ids=("acct-1",),
        fetched_transactions=0,
        fetched_server_knowledge=1,
        updates=(),
        skipped=(),
        tracking=(
            PreparedTrackingUpdate(
                account_alias="travel_hkd",
                currency="HKD",
                account_id="acct-1",
                account_name="Travel HKD",
                prior_sentinel=None,
                prior_balance_milliunits=0,
                contributions=(),
                ambiguous_transfers=(),
                new_balance_milliunits=123400,
                ynab_cleared_balance_milliunits=100,
                stronger_currency="USD",
                drift_milliunits_stronger=15720,
                within_tolerance=False,
                rebuild=True,
                create_sentinel=NewTransactionRequest(
                    account_id="acct-1",
                    date=date(2026, 4, 19),
                    amount_milliunits=0,
                    memo="stub",
                    payee_name="[YMCA] Tracked Balance",
                    cleared="reconciled",
                ),
                update_sentinel=None,
            ),
        ),
        rebuild_balance=True,
    )
    outcome = ConversionOutcome(
        prepared=prepared,
        applied=False,
        writes_performed=0,
        saved_server_knowledge=None,
        new_state=AppState(version=1, plans={}),
    )

    _print_conversion_summary(outcome)
    captured = capsys.readouterr()

    assert "Balance mode: REBUILD" in captured.out
    assert "DRIFT beyond 0.02" in captured.out
    assert "ymca sync --rebuild-balance" in captured.out
