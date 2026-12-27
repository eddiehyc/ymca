from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path

from .balance import DISPLAY_TOLERANCE_STRONGER_UNITS, TransferDirectionPrompt
from .config import load_config, write_config_template
from .conversion import build_prepared_conversion, execute_conversion, resolve_bindings
from .errors import UserInputError, YmcaError
from .memo import format_balance_milliunits, format_milliunits
from .models import AmbiguousTransfer, AppState, ConversionOutcome, PreparedConversion, SyncRequest
from .paths import default_config_path, default_state_path
from .secrets import load_api_key
from .state import load_state, merge_api_request_times, save_state
from .ynab_client import YNAB_HOURLY_REQUEST_LIMIT, YnabClient


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        return _dispatch(args)
    except YmcaError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "config" and args.config_command == "init":
        return _handle_config_init(path=args.path, force=args.force)
    if args.command == "config" and args.config_command == "check":
        return _handle_config_check(path=args.path)
    if args.command == "discover":
        return _handle_discover()
    if args.command == "sync":
        return _handle_sync(
            account_aliases=tuple(args.account),
            apply_updates=args.apply,
            bootstrap_since=args.bootstrap_since,
            rebuild_balance=args.rebuild_balance,
        )
    raise RuntimeError(f"Unsupported command: {args}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ymca",
        description=(
            "YNAB FX conversion CLI. Runtime commands read YMCA_CONFIG_PATH and "
            "YMCA_STATE_PATH when set."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    config_parser = subparsers.add_parser("config", help="Manage local YMCA config.")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)

    config_init_parser = config_subparsers.add_parser(
        "init",
        help="Create a sample config file.",
    )
    config_init_parser.add_argument(
        "--path",
        type=Path,
        default=default_config_path(),
        help=(
            "Write the template to this path. This does not change the runtime path used by "
            "discover or sync."
        ),
    )
    config_init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing config file.",
    )

    config_check_parser = config_subparsers.add_parser(
        "check",
        help="Validate a config file and secret access.",
    )
    config_check_parser.add_argument(
        "--path",
        type=Path,
        default=default_config_path(),
        help=(
            "Validate this config file. This does not change the runtime path used by "
            "discover or sync."
        ),
    )

    subparsers.add_parser(
        "discover",
        help="List visible YNAB plans and open account names from the runtime config path.",
    )

    sync_parser = subparsers.add_parser(
        "sync",
        help="Sync YNAB: convert foreign-currency transactions to the base currency.",
        description=(
            "Preview sync changes and ask whether to apply them on an interactive terminal. "
            "With redirected input or output, sync stays a dry run unless you pass --apply."
        ),
    )
    sync_parser.add_argument(
        "--account",
        action="append",
        default=[],
        help=(
            "Limit the sync to one configured account alias. Repeat to include multiple accounts."
        ),
    )
    sync_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply sync changes without asking for confirmation.",
    )
    mode_group = sync_parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--bootstrap-since",
        type=_parse_date_argument,
        help="Sync from this date and ignore saved server knowledge for the current run.",
    )
    mode_group.add_argument(
        "--rebuild-balance",
        action="store_true",
        help=(
            "Rebuild the tracked local-currency balance for every tracked account in scope "
            "by scanning every active transaction and re-parsing FX markers. Mutually "
            "exclusive with --bootstrap-since."
        ),
    )

    return parser


def _handle_config_init(*, path: Path, force: bool) -> int:
    write_config_template(path, force=force)
    print(f"Wrote config template to {path}")
    if path != default_config_path():
        print(
            "Note: discover and sync still use YMCA_CONFIG_PATH or the default config path "
            "unless you set YMCA_CONFIG_PATH."
        )
    return 0


def _handle_config_check(*, path: Path) -> int:
    config = load_config(path)
    api_key = load_api_key(api_key_file=config.secrets.api_key_file)

    print(f"Config path: {path}")
    print("Config schema: OK")
    print("API key: OK")

    request_times: tuple[datetime, ...] = ()
    with YnabClient(api_key) as gateway:
        bindings = resolve_bindings(config.plan, gateway)
        request_times = _gateway_request_times(gateway)

    rolling_hour = _persist_api_usage(default_state_path(), request_times)

    print("YNAB auth: OK")
    print(f"Plan: OK ({config.plan.name})")
    for account in config.plan.accounts:
        resolved_id = bindings.account_ids.get(account.alias)
        status = "OK" if resolved_id is not None else "MISSING"
        print(f"Account {account.alias}: {status} ({account.name})")

    if path != default_config_path():
        print(
            "Note: discover and sync still use YMCA_CONFIG_PATH or the default config path "
            "unless you set YMCA_CONFIG_PATH."
        )
    _print_api_request_count(this_run=len(request_times), rolling_hour=rolling_hour)

    return 0


def _handle_discover() -> int:
    config_path = default_config_path()
    configured_api_key_file = None
    if config_path.is_file():
        configured_api_key_file = load_config(config_path).secrets.api_key_file

    api_key = load_api_key(api_key_file=configured_api_key_file)
    request_times: tuple[datetime, ...] = ()
    with YnabClient(api_key) as gateway:
        plans = gateway.list_plans(include_accounts=True)
        request_times = _gateway_request_times(gateway)

    rolling_hour = _persist_api_usage(default_state_path(), request_times)

    if not plans:
        print("No YNAB plans found.")
        _print_api_request_count(this_run=len(request_times), rolling_hour=rolling_hour)
        return 0

    for plan in plans:
        print(f"Plan: {plan.name}")
        if not plan.accounts:
            print("  Accounts: none returned")
            continue
        for account in plan.accounts:
            if account.deleted or account.closed:
                continue
            print(f"  - {account.name}")
    _print_api_request_count(this_run=len(request_times), rolling_hour=rolling_hour)
    return 0


def _handle_sync(
    *,
    account_aliases: tuple[str, ...],
    apply_updates: bool,
    bootstrap_since: date | None,
    rebuild_balance: bool,
) -> int:
    config_path = default_config_path()
    state_path = default_state_path()
    config = load_config(config_path)
    state = load_state(state_path)
    api_key = load_api_key(api_key_file=config.secrets.api_key_file)

    prompt_for_transfer = _build_transfer_direction_prompt(
        apply_updates=apply_updates,
    )

    request_times: tuple[datetime, ...] = ()
    with YnabClient(api_key) as gateway:
        prepared = build_prepared_conversion(
            plan=config.plan,
            state=state,
            gateway=gateway,
            selected_account_aliases=account_aliases,
            bootstrap_since=bootstrap_since,
            prompt_for_start_date=_prompt_for_start_date,
            rebuild_balance=rebuild_balance,
            prompt_for_transfer_direction=prompt_for_transfer,
        )
        previewed = not apply_updates and sys.stdin.isatty() and sys.stdout.isatty()
        if previewed:
            _print_prepared_conversion(prepared, applied=False)
            apply_updates = _confirm_apply()

        outcome = execute_conversion(
            prepared=prepared,
            state=state,
            gateway=gateway,
            apply_updates=apply_updates,
        )
        request_times = _gateway_request_times(gateway)

    rolling_hour = _persist_api_usage(
        state_path,
        request_times,
        base_state=outcome.new_state if outcome.applied else None,
    )

    _print_conversion_summary(outcome, previewed=previewed)
    _print_api_request_count(this_run=len(request_times), rolling_hour=rolling_hour)
    return 0


def _confirm_apply() -> bool:
    while True:
        try:
            answer = input("Apply these changes and save sync state? [y/N] ").strip().lower()
        except EOFError:
            print()
            return False
        if answer in {"y", "yes"}:
            return True
        if answer in {"", "n", "no"}:
            return False
        print("Please enter 'y' or 'n'.", file=sys.stderr)


def _build_transfer_direction_prompt(*, apply_updates: bool) -> TransferDirectionPrompt:
    """Return a callback that resolves 0-amount-transfer directions.

    Interactive prompt on a TTY. Non-TTY + apply: fail fast. Non-TTY dry-run:
    mark as ambiguous (return None) so the summary surfaces the rows.
    """

    def prompt(event: AmbiguousTransfer) -> int | None:
        if not sys.stdin.isatty():
            if apply_updates:
                raise UserInputError(
                    "Zero-amount transfer direction is ambiguous for transaction "
                    f"{event.transaction_id} (account {event.account_alias}). "
                    "Re-run on a TTY, or drop --apply, to resolve."
                )
            return None
        while True:
            raw = input(
                f"\nZero-amount transfer in account {event.account_alias} "
                f"(txn {event.transaction_id}, date {event.date.isoformat()}): "
                f"magnitude {format_balance_milliunits(event.memo_amount_milliunits)} "
                f"{event.currency}. (i)n / (o)ut / (s)kip? "
            ).strip().lower()
            if raw in {"i", "in"}:
                return 1
            if raw in {"o", "out"}:
                return -1
            if raw in {"s", "skip"}:
                return None
            print("Please enter 'i', 'o', or 's'.", file=sys.stderr)

    return prompt


def _render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    aligns: Sequence[str] | None = None,
) -> str:
    if not rows:
        return ""
    align_list = list(aligns) if aligns is not None else ["left"] * len(headers)
    widths = [len(header) for header in headers]
    string_rows = [[str(cell) for cell in row] for row in rows]
    for row in string_rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def _pad(text: str, index: int) -> str:
        padding = widths[index] - len(text)
        if align_list[index] == "right":
            return f"{' ' * padding}{text}"
        return f"{text}{' ' * padding}"

    def _rule(left: str, middle: str, right: str) -> str:
        return left + middle.join("─" * (width + 2) for width in widths) + right

    def _line(cells: Sequence[str]) -> str:
        body = " │ ".join(_pad(cell, index) for index, cell in enumerate(cells))
        return f"│ {body} │"

    lines = [
        _rule("┌", "┬", "┐"),
        _line(headers),
        _rule("├", "┼", "┤"),
    ]
    lines.extend(_line(row) for row in string_rows)
    lines.append(_rule("└", "┴", "┘"))
    return "\n".join(lines)


def _gateway_request_times(gateway: object) -> tuple[datetime, ...]:
    raw_times = getattr(gateway, "request_times", None)
    if isinstance(raw_times, list):
        return tuple(item for item in raw_times if isinstance(item, datetime))
    count = int(getattr(gateway, "request_count", 0))
    stamp = datetime.now(UTC)
    return tuple(stamp for _ in range(count))


def _persist_api_usage(
    state_path: Path,
    new_times: Sequence[datetime],
    *,
    base_state: AppState | None = None,
) -> int:
    loaded = load_state(state_path)
    if base_state is not None:
        current = AppState(
            version=base_state.version,
            plans=base_state.plans,
            api_request_times=loaded.api_request_times,
        )
    else:
        current = loaded
    updated = merge_api_request_times(
        current,
        new_times,
        now=datetime.now(UTC),
    )
    save_state(state_path, updated)
    return len(updated.api_request_times)


def _print_api_request_count(*, this_run: int, rolling_hour: int) -> None:
    print(
        f"YNAB API requests: {this_run} this run; "
        f"{rolling_hour} / {YNAB_HOURLY_REQUEST_LIMIT} in the rolling hour"
    )


def _print_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    aligns: Sequence[str] | None = None,
) -> None:
    rendered = _render_table(headers, rows, aligns=aligns)
    if rendered:
        print(rendered)


def _describe_sync(request: SyncRequest) -> str:
    if request.since_date is not None:
        return f"bootstrap from {request.since_date.isoformat()}"
    if request.last_knowledge_of_server is not None:
        return f"last_knowledge_of_server={request.last_knowledge_of_server}"
    return "full scan (no since_date, no server_knowledge)"


def _print_prepared_conversion(prepared: PreparedConversion, *, applied: bool) -> None:
    mode = "APPLY" if applied else "DRY RUN"
    print(f"Mode: {mode}")
    if prepared.rebuild_balance:
        print("Balance mode: REBUILD (full scan)")
    if prepared.account_sync_requests:
        for alias, request in prepared.account_sync_requests.items():
            print(f"Sync ({alias}): {_describe_sync(request)}")
    else:
        print(f"Sync: {_describe_sync(prepared.sync_request)}")
    print(f"Fetched transactions: {prepared.fetched_transactions}")
    print(f"Prepared updates: {len(prepared.updates)}")
    print(f"Skipped transactions: {len(prepared.skipped)}")

    if prepared.updates:
        print("")
        print("Updates:")
        _print_table(
            ("Date", "Account", "Xfer", "Source", "Converted", "Rate", "Memo"),
            [
                (
                    update.date.isoformat(),
                    update.account_alias,
                    "yes" if update.is_transfer else "",
                    f"{format_milliunits(update.source_amount_milliunits, places=3)} "
                    f"{update.source_currency}",
                    f"{format_milliunits(update.converted_amount_milliunits, places=3)} "
                    f"{update.converted_currency}",
                    update.rate_text,
                    update.new_memo,
                )
                for update in prepared.updates
            ],
            aligns=("left", "left", "left", "right", "right", "right", "left"),
        )

    if prepared.skipped:
        print("")
        print("Skipped:")
        _print_table(
            ("Date", "Account", "Reason"),
            [
                (
                    skipped.date.isoformat(),
                    skipped.account_alias or "<unknown>",
                    skipped.reason,
                )
                for skipped in prepared.skipped
            ],
        )

    if prepared.tracking:
        print("")
        print("Local currency tracking:")
        memo_updates = sum(len(entry.memo_flips) for entry in prepared.tracking)
        if memo_updates:
            print(f"Tracking memo updates: {memo_updates}")
        tracking_rows: list[tuple[str, str, str, str, str, str, str, str]] = []
        drift_warnings: list[str] = []
        ambiguous_rows: list[tuple[str, str, str, str]] = []
        for entry in prepared.tracking:
            prior_text = format_balance_milliunits(entry.prior_balance_milliunits)
            new_text = format_balance_milliunits(entry.new_balance_milliunits)
            delta_text = format_balance_milliunits(
                entry.new_balance_milliunits - entry.prior_balance_milliunits
            )
            if entry.create_sentinel is not None:
                sentinel_text = "create"
            elif entry.update_sentinel is not None:
                sentinel_text = "update"
            else:
                sentinel_text = ""
            drift_text = format_balance_milliunits(entry.drift_milliunits_stronger)
            if entry.within_tolerance:
                drift_status = "ok"
            else:
                drift_status = "DRIFT"
                drift_warnings.append(
                    f"{entry.account_alias}: {drift_text} {entry.stronger_currency} "
                    f"(DRIFT beyond {DISPLAY_TOLERANCE_STRONGER_UNITS}; "
                    "run `ymca sync --rebuild-balance` to recover)"
                )
            tracking_rows.append(
                (
                    entry.account_alias,
                    entry.currency,
                    prior_text,
                    new_text,
                    delta_text,
                    sentinel_text,
                    str(len(entry.contributions)),
                    f"{drift_text} {entry.stronger_currency} ({drift_status})",
                )
            )
            for ambiguous in entry.ambiguous_transfers:
                ambiguous_rows.append(
                    (
                        ambiguous.date.isoformat(),
                        ambiguous.account_alias,
                        ambiguous.transaction_id,
                        ambiguous.currency,
                    )
                )
        _print_table(
            (
                "Account",
                "Currency",
                "Prior",
                "New",
                "Delta",
                "Sentinel",
                "Rows",
                "Drift",
            ),
            tracking_rows,
            aligns=("left", "left", "right", "right", "right", "left", "right", "left"),
        )
        if ambiguous_rows:
            print("")
            print("Ambiguous 0-amount transfers (skipped):")
            _print_table(
                ("Date", "Account", "Transaction", "Currency"),
                ambiguous_rows,
            )
        for warning in drift_warnings:
            print(warning)


def _print_conversion_summary(outcome: object, *, previewed: bool = False) -> None:
    if not isinstance(outcome, ConversionOutcome):
        raise RuntimeError("Unexpected conversion result.")

    if not previewed:
        _print_prepared_conversion(outcome.prepared, applied=outcome.applied)
    if outcome.applied:
        if previewed:
            print("Mode: APPLY")
        print(f"Writes applied: {outcome.writes_performed}")
        if outcome.sentinel_writes:
            created_text = (
                f" ({outcome.sentinels_created} created)"
                if outcome.sentinels_created
                else ""
            )
            print(f"Sentinel writes: {outcome.sentinel_writes}{created_text}")
        if outcome.saved_server_knowledge is not None:
            print(f"Saved server knowledge: {outcome.saved_server_knowledge}")
        else:
            print("Saved progress for selected accounts. Plan checkpoint unchanged.")


def _prompt_for_start_date() -> date:
    while True:
        try:
            raw_value = input(
                "Missing sync checkpoint. Enter bootstrap start date (YYYY-MM-DD): "
            ).strip()
        except EOFError as exc:
            raise UserInputError(
                "A selected account needs a start date. Pass --bootstrap-since YYYY-MM-DD."
            ) from exc
        try:
            return date.fromisoformat(raw_value)
        except ValueError:
            print("Invalid date. Please use YYYY-MM-DD.", file=sys.stderr)


def _parse_date_argument(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid date {value!r}. Use YYYY-MM-DD.") from exc
