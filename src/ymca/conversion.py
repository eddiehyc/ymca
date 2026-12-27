from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from .balance import TransferDirectionPrompt, build_tracking_update, find_existing_sentinel
from .errors import ApiError, ConfigError, UnsupportedOperationError, UserInputError
from .memo import (
    append_fx_marker,
    build_fx_marker,
    desired_transfer_marker_state,
    has_fx_marker,
    has_legacy_fx_marker,
    is_sentinel_payee,
    marker_counts_transaction,
    parse_sentinel_memo,
)
from .models import (
    AccountConfig,
    AccountSnapshot,
    AppState,
    ConversionOutcome,
    NewTransactionRequest,
    PlanConfig,
    PlanState,
    PreparedConversion,
    PreparedTrackingUpdate,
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
from .state import plan_state_for, upsert_plan_state

_ONE_CENT_IN_MILLIUNITS = Decimal("1E1")
"""Quantum for the converted-amount uploads.

Converted USD (base-currency) amounts are stored at cent precision (10
milliunits) rather than milliunit precision so YNAB's displayed account
balance (which cent-rounds each transaction for display) equals the raw sum
of stored milliunit amounts. See ``docs/spec.md`` §7.3.

The literal ``"1E1"`` (exponent +1) is intentional: ``Decimal.quantize`` uses
the *exponent* of its argument, so ``Decimal("10")`` (exponent 0) would round
to the nearest integer, not to the nearest ten.
"""

FULL_HISTORY_SINCE_DATE = date(2000, 1, 1)
"""Explicit ``since_date`` floor sent with every transactions fetch.

YNAB's transactions endpoints silently limit results to roughly the trailing
12 months when ``since_date`` is omitted -- even when
``last_knowledge_of_server`` is supplied. Without the floor, rebuild full
scans drop rows older than the window (undercounting the tracked balance)
and delta runs never see edits to older rows. Passing an explicit early
date disables the window; a fixed floor is used instead of the plan's
``first_month`` because YNAB allows transactions backdated before plan
creation. See ``docs/edge-cases.md`` E32.
"""


class YnabGateway(Protocol):
    def list_plans(self, *, include_accounts: bool = False) -> tuple[RemotePlan, ...]: ...

    def list_accounts(self, plan_id: str) -> AccountSnapshot: ...

    def list_transactions_by_account(
        self,
        plan_id: str,
        account_id: str,
        *,
        since_date: date | None = None,
        last_knowledge_of_server: int | None = None,
    ) -> TransactionSnapshot: ...

    def get_transaction_detail(
        self, plan_id: str, transaction_id: str
    ) -> RemoteTransactionDetail: ...

    def update_transaction(self, plan_id: str, request: TransactionUpdateRequest) -> None: ...

    def update_transactions(
        self, plan_id: str, requests: Sequence[TransactionUpdateRequest]
    ) -> None: ...

    def create_transaction(self, plan_id: str, request: NewTransactionRequest) -> str: ...

    def delete_transaction(self, plan_id: str, transaction_id: str) -> None: ...


def resolve_bindings(plan: PlanConfig, gateway: YnabGateway) -> ResolvedBindings:
    remote_plans = gateway.list_plans(include_accounts=False)
    matching_plans = [remote_plan for remote_plan in remote_plans if remote_plan.name == plan.name]
    if not matching_plans:
        raise ApiError(f"Configured plan {plan.name!r} was not found in YNAB.")
    if len(matching_plans) > 1:
        raise ApiError(f"Configured plan {plan.name!r} matched multiple YNAB plans.")

    remote_plan = matching_plans[0]
    account_snapshot = gateway.list_accounts(remote_plan.id)
    accounts_by_name: dict[str, list[RemoteAccount]] = defaultdict(list)
    for remote_account in account_snapshot.accounts:
        if remote_account.deleted:
            continue
        accounts_by_name[remote_account.name].append(remote_account)

    account_ids: dict[str, str] = {}
    remote_accounts_by_alias: dict[str, RemoteAccount] = {}
    for account in plan.accounts:
        matches = accounts_by_name.get(account.name, [])
        if not matches:
            raise ApiError(
                "Configured account "
                f"{account.alias!r} with name {account.name!r} was not found in YNAB."
            )
        if len(matches) > 1:
            raise ApiError(
                "Configured account "
                f"{account.alias!r} with name {account.name!r} matched multiple YNAB accounts."
            )
        account_ids[account.alias] = matches[0].id
        remote_accounts_by_alias[account.alias] = matches[0]

    return ResolvedBindings(
        plan=plan,
        plan_id=remote_plan.id,
        account_ids=account_ids,
        remote_accounts_by_alias=remote_accounts_by_alias,
    )


def build_prepared_conversion(
    *,
    plan: PlanConfig,
    state: AppState,
    gateway: YnabGateway,
    selected_account_aliases: Sequence[str],
    bootstrap_since: date | None,
    prompt_for_start_date: Callable[[], date],
    rebuild_balance: bool = False,
    prompt_for_transfer_direction: TransferDirectionPrompt | None = None,
    now_utc: datetime | None = None,
) -> PreparedConversion:
    selected_accounts = _select_accounts(plan, selected_account_aliases)
    if rebuild_balance and not any(a.track_local_balance for a in selected_accounts):
        raise UserInputError(
            "--rebuild-balance requires at least one account in scope with "
            "track_local_balance: true."
        )
    bindings = resolve_bindings(plan, gateway)
    prior_plan_state = plan_state_for(state, plan.alias)
    account_sync_requests = _build_sync_requests(
        selected_accounts,
        prior_plan_state,
        bootstrap_since=bootstrap_since,
        prompt_for_start_date=prompt_for_start_date,
        rebuild_balance=rebuild_balance,
    )
    fetched_items, fetched_knowledge, skipped = _fetch_transactions_for_accounts(
        bindings=bindings,
        selected_accounts=selected_accounts,
        gateway=gateway,
        account_sync_requests=account_sync_requests,
    )
    fetched_count = len(fetched_items) + len(skipped)
    fetched_items = _attach_transfer_pair_counted_state(
        plan=plan,
        bindings=bindings,
        gateway=gateway,
        selected_accounts=selected_accounts,
        items=fetched_items,
    )

    updates: list[PreparedUpdate] = []
    candidate_items: list[tuple[AccountConfig, RemoteTransaction]] = []
    saved_sentinel_ids: Mapping[str, str] = (
        dict(prior_plan_state.sentinel_ids) if prior_plan_state is not None else {}
    )
    saved_sentinel_id_values = set(saved_sentinel_ids.values())
    for account, transaction in fetched_items:
        if (
            transaction.id in saved_sentinel_id_values
            and parse_sentinel_memo(transaction.memo) is not None
        ):
            skipped.append(
                SkippedTransaction(
                    transaction_id=transaction.id,
                    date=transaction.date,
                    account_alias=account.alias,
                    reason="sentinel",
                )
            )
            continue
        if is_sentinel_payee(transaction.payee_name):
            skipped.append(
                SkippedTransaction(
                    transaction_id=transaction.id,
                    date=transaction.date,
                    account_alias=account.alias,
                    reason="sentinel",
                )
            )
            continue
        skip_reason = _summary_skip_reason(transaction)
        if skip_reason is None:
            candidate_items.append((account, transaction))
            continue
        skipped.append(
            SkippedTransaction(
                transaction_id=transaction.id,
                date=transaction.date,
                account_alias=account.alias,
                reason=skip_reason,
            )
        )

    deduped_items, transfer_skips = _dedupe_transfer_transactions(candidate_items)
    skipped.extend(transfer_skips)

    pending_conversion_deltas: dict[str, int] = defaultdict(int)
    unavailable_ids: set[str] = set()
    alias_by_account_id = {
        resolved_id: alias for alias, resolved_id in bindings.account_ids.items()
    }

    for account, transaction in deduped_items:
        try:
            detail = gateway.get_transaction_detail(bindings.plan_id, transaction.id)
        except ApiError as exc:
            if _is_not_found_api_error(exc):
                unavailable_ids.add(transaction.id)
                skipped.append(
                    SkippedTransaction(
                        transaction_id=transaction.id,
                        date=transaction.date,
                        account_alias=account.alias,
                        reason="missing",
                    )
                )
                continue
            raise
        detail_skip_reason = _detail_skip_reason(detail)
        if detail_skip_reason is not None:
            if detail.deleted:
                unavailable_ids.add(transaction.id)
            skipped.append(
                SkippedTransaction(
                    transaction_id=detail.id,
                    date=detail.date,
                    account_alias=account.alias,
                    reason=detail_skip_reason,
                )
            )
            continue

        update = _prepare_update(
            plan,
            account,
            detail,
            paired_transfer_counted=transaction.paired_transfer_counted,
        )
        updates.append(update)
        _accumulate_pending_conversion_delta(
            deltas=pending_conversion_deltas,
            alias_by_account_id=alias_by_account_id,
            account=account,
            detail=detail,
            update=update,
            paired_transfer_counted=transaction.paired_transfer_counted,
        )

    split_skipped_ids = {
        entry.transaction_id for entry in skipped if entry.reason == "split"
    }
    # An active row can disappear between the list and detail requests.
    # Keep actual delta deletions so they can reverse prior [FX+] contributions.
    tracking_items = (
        [item for item in fetched_items if item[1].id not in unavailable_ids]
        if unavailable_ids
        else fetched_items
    )
    tracking = _build_tracking_updates(
        plan=plan,
        bindings=bindings,
        selected_accounts=selected_accounts,
        fetched_items=tracking_items,
        split_skipped_ids=split_skipped_ids,
        rebuild=rebuild_balance,
        now_utc=now_utc or datetime.now(UTC),
        prompt_for_transfer_direction=prompt_for_transfer_direction,
        gateway=gateway,
        saved_sentinel_ids=saved_sentinel_ids,
        account_sync_requests=account_sync_requests,
        pending_conversion_deltas=pending_conversion_deltas,
    )

    sync_request = next(iter(account_sync_requests.values()))
    return PreparedConversion(
        bindings=bindings,
        sync_request=sync_request,
        account_sync_requests=(
            account_sync_requests if len(set(account_sync_requests.values())) > 1 else {}
        ),
        queried_account_ids=tuple(bindings.account_ids[alias] for alias in account_sync_requests),
        fetched_transactions=fetched_count,
        fetched_server_knowledge=max(fetched_knowledge.values()),
        fetched_account_knowledge=fetched_knowledge,
        updates=tuple(updates),
        skipped=tuple(skipped),
        tracking=tracking,
        rebuild_balance=rebuild_balance,
    )


def execute_conversion(
    *,
    prepared: PreparedConversion,
    state: AppState,
    gateway: YnabGateway,
    apply_updates: bool,
) -> ConversionOutcome:
    if not apply_updates:
        return ConversionOutcome(
            prepared=prepared,
            applied=False,
            writes_performed=0,
            saved_server_knowledge=None,
            new_state=state,
        )

    for requests in _group_update_requests_by_account(prepared.updates).values():
        gateway.update_transactions(prepared.bindings.plan_id, requests)

    sentinel_writes, sentinels_created, sentinel_ids = _apply_tracking_writes(
        gateway=gateway,
        plan_id=prepared.bindings.plan_id,
        tracking=prepared.tracking,
    )

    prior = plan_state_for(state, prepared.bindings.plan.alias)
    checkpoints = {
        alias: prepared.fetched_account_knowledge.get(alias, prepared.fetched_server_knowledge)
        for alias, account_id in prepared.bindings.account_ids.items()
        if account_id in prepared.queried_account_ids
    }
    if prepared.updates or sentinel_writes:
        _refresh_server_knowledge_for_accounts(
            gateway=gateway,
            prepared=prepared,
            checkpoints=checkpoints,
            sentinel_ids=sentinel_ids,
        )

    # Only a sync covering all enabled accounts can move the shared checkpoint.
    # Keep individual progress too: replaying a deleted [FX+] row would subtract
    # it again because a deleted transaction's memo can no longer be flipped.
    enabled = {account.alias for account in prepared.bindings.plan.accounts if account.enabled}
    full_sync = enabled == checkpoints.keys()
    saved_server_knowledge = max(checkpoints.values()) if full_sync else None
    shared = saved_server_knowledge if full_sync else (prior.server_knowledge if prior else None)
    overrides = dict(prior.account_server_knowledge) if prior else {}
    overrides.update(checkpoints)
    merged_sentinel_ids = dict(prior.sentinel_ids) if prior else {}
    merged_sentinel_ids.update(sentinel_ids)

    next_state = upsert_plan_state(
        state,
        alias=prepared.bindings.plan.alias,
        plan_id=prepared.bindings.plan_id,
        account_ids=prepared.bindings.account_ids,
        server_knowledge=shared,
        account_server_knowledge={
            alias: knowledge for alias, knowledge in overrides.items() if knowledge != shared
        },
        sentinel_ids=merged_sentinel_ids,
    )

    return ConversionOutcome(
        prepared=prepared,
        applied=True,
        writes_performed=len(prepared.updates),
        saved_server_knowledge=saved_server_knowledge,
        new_state=next_state,
        sentinel_writes=sentinel_writes,
        sentinels_created=sentinels_created,
    )


def _build_tracking_updates(
    *,
    plan: PlanConfig,
    bindings: ResolvedBindings,
    selected_accounts: tuple[AccountConfig, ...],
    fetched_items: Sequence[tuple[AccountConfig, RemoteTransaction]],
    split_skipped_ids: set[str],
    rebuild: bool,
    now_utc: datetime,
    prompt_for_transfer_direction: TransferDirectionPrompt | None,
    gateway: YnabGateway,
    saved_sentinel_ids: Mapping[str, str],
    account_sync_requests: Mapping[str, SyncRequest],
    pending_conversion_deltas: Mapping[str, int],
) -> tuple[PreparedTrackingUpdate, ...]:
    tracked_accounts = [a for a in selected_accounts if a.track_local_balance]
    if not tracked_accounts:
        return ()

    grouped: dict[str, list[RemoteTransaction]] = defaultdict(list)
    for account, transaction in fetched_items:
        grouped[account.alias].append(transaction)

    prepared: list[PreparedTrackingUpdate] = []
    for account in tracked_accounts:
        account_id = bindings.account_ids[account.alias]
        remote_account = bindings.remote_accounts_by_alias.get(account.alias)
        if remote_account is None:
            raise ApiError(
                f"Missing remote account snapshot for tracked account {account.alias!r}."
            )

        transactions = list(grouped.get(account.alias, []))
        request = account_sync_requests[account.alias]
        if find_existing_sentinel(transactions) is None and (
            request.last_knowledge_of_server is not None
            or (request.since_date is not None and request.since_date > FULL_HISTORY_SINCE_DATE)
        ):
            # Deltas and date-limited bootstraps can omit an unchanged sentinel.
            # Never feed the rest of the discovery scan into conversion or tracking.
            sentinel = _lookup_sentinel(
                gateway=gateway,
                plan_id=bindings.plan_id,
                account_id=account_id,
                saved_id=saved_sentinel_ids.get(account.alias),
                transactions=transactions,
            )
            if sentinel is not None:
                transactions.append(sentinel)

        prepared.append(
            build_tracking_update(
                plan=plan,
                account=account,
                account_id=account_id,
                remote_account=remote_account,
                transactions=transactions,
                split_skipped_ids=split_skipped_ids,
                rebuild=rebuild,
                now_utc=now_utc,
                prompt_for_transfer_direction=prompt_for_transfer_direction,
                pending_conversion_delta_milliunits=pending_conversion_deltas.get(
                    account.alias, 0
                ),
            )
        )
        _raise_if_split_transfer_memo_flip_is_unsupported(
            gateway=gateway,
            plan_id=bindings.plan_id,
            account_alias=account.alias,
            tracking_update=prepared[-1],
        )
    return tuple(prepared)


def _accumulate_pending_conversion_delta(
    *,
    deltas: dict[str, int],
    alias_by_account_id: Mapping[str, str],
    account: AccountConfig,
    detail: RemoteTransactionDetail,
    update: PreparedUpdate,
    paired_transfer_counted: bool | None,
) -> None:
    """Record how one pending FX write will move accounts' cleared balances.

    Only cleared/reconciled rows sit in YNAB's ``cleared_balance``; rewriting
    an uncleared row moves ``uncleared_balance`` instead and must not shift the
    drift baseline. A transfer write lands on both legs with opposite signs, so
    the paired account absorbs the negated delta whenever its own leg is
    cleared as well.
    """
    delta = update.converted_amount_milliunits - update.source_amount_milliunits
    if delta == 0:
        return
    if _should_count_remote_detail(detail):
        deltas[account.alias] += delta
    if not paired_transfer_counted or detail.transfer_account_id is None:
        return
    paired_alias = alias_by_account_id.get(detail.transfer_account_id)
    if paired_alias is not None:
        deltas[paired_alias] -= delta


def _lookup_sentinel(
    *,
    gateway: YnabGateway,
    plan_id: str,
    account_id: str,
    saved_id: str | None,
    transactions: Sequence[RemoteTransaction],
) -> RemoteTransaction | None:
    if saved_id is not None and not any(t.id == saved_id for t in transactions):
        saved = _fetch_saved_sentinel(gateway=gateway, plan_id=plan_id, sentinel_id=saved_id)
        if saved is not None and saved.account_id == account_id:
            return saved

    # Another device may have created or replaced the sentinel before our checkpoint.
    history = gateway.list_transactions_by_account(
        plan_id, account_id, since_date=FULL_HISTORY_SINCE_DATE
    )
    return find_existing_sentinel(history.transactions)


def _fetch_saved_sentinel(
    *, gateway: YnabGateway, plan_id: str, sentinel_id: str
) -> RemoteTransaction | None:
    try:
        detail = gateway.get_transaction_detail(plan_id, sentinel_id)
    except ApiError as exc:
        if _is_not_found_api_error(exc):
            return None
        raise
    if detail.deleted:
        return None
    if not is_sentinel_payee(detail.payee_name):
        return None
    return RemoteTransaction(
        id=detail.id,
        date=detail.date,
        amount_milliunits=detail.amount_milliunits,
        memo=detail.memo,
        account_id=detail.account_id,
        transfer_account_id=detail.transfer_account_id,
        transfer_transaction_id=detail.transfer_transaction_id,
        matched_transaction_id=detail.matched_transaction_id,
        deleted=detail.deleted,
        payee_id=detail.payee_id,
        payee_name=detail.payee_name,
        cleared=detail.cleared,
    )


def _raise_if_split_transfer_memo_flip_is_unsupported(
    *,
    gateway: YnabGateway,
    plan_id: str,
    account_alias: str,
    tracking_update: PreparedTrackingUpdate,
) -> None:
    for request in tracking_update.memo_flips:
        if request.payee_id is None:
            continue
        detail = gateway.get_transaction_detail(plan_id, request.transaction_id)
        if detail.transfer_transaction_id is None or detail.subtransaction_count == 0:
            continue
        raise UnsupportedOperationError(
            "YNAB's API cannot update transfer transactions with split categories. "
            f"Transaction {request.transaction_id} in account {account_alias} "
            f"needs its memo changed manually in the YNAB web UI to: {request.memo} "
            "Then rerun `ymca sync`."
        )


def _apply_tracking_writes(
    *,
    gateway: YnabGateway,
    plan_id: str,
    tracking: Sequence[PreparedTrackingUpdate],
) -> tuple[int, int, dict[str, str]]:
    """Apply sentinel create/update calls and per-row memo flips.

    Returns ``(total_writes, sentinels_created, sentinel_ids_by_alias)``.
    Memo flips for a tracked account are sent as a single batched
    ``update_transactions`` call; the sentinel upsert uses the single-row
    ``update_transaction`` / ``create_transaction`` endpoint so we can still
    capture the new id on first enablement.
    """
    total_writes = 0
    created = 0
    new_ids: dict[str, str] = {}
    for entry in tracking:
        if entry.memo_flips:
            gateway.update_transactions(plan_id, entry.memo_flips)
            total_writes += len(entry.memo_flips)
        if entry.create_sentinel is not None:
            new_id = gateway.create_transaction(plan_id, entry.create_sentinel)
            new_ids[entry.account_alias] = new_id
            total_writes += 1
            created += 1
            continue
        if entry.update_sentinel is not None:
            gateway.update_transaction(plan_id, entry.update_sentinel)
            new_ids[entry.account_alias] = entry.update_sentinel.transaction_id
            total_writes += 1
        elif entry.prior_sentinel is not None:
            new_ids[entry.account_alias] = entry.prior_sentinel.id
    return total_writes, created, new_ids


def _select_accounts(
    plan: PlanConfig,
    selected_account_aliases: Sequence[str],
) -> tuple[AccountConfig, ...]:
    configured_accounts = {account.alias: account for account in plan.accounts if account.enabled}
    if not configured_accounts:
        raise ConfigError("No enabled accounts found in config.")

    if not selected_account_aliases:
        return tuple(configured_accounts.values())

    missing = [alias for alias in selected_account_aliases if alias not in configured_accounts]
    if missing:
        missing_text = ", ".join(sorted(missing))
        raise UserInputError(f"Unknown or disabled account alias: {missing_text}.")

    return tuple(configured_accounts[alias] for alias in dict.fromkeys(selected_account_aliases))


def _build_sync_requests(
    accounts: Sequence[AccountConfig],
    plan_state: PlanState | None,
    *,
    bootstrap_since: date | None,
    prompt_for_start_date: Callable[[], date],
    rebuild_balance: bool,
) -> dict[str, SyncRequest]:
    requests: dict[str, SyncRequest] = {}
    start_date = bootstrap_since
    for account in accounts:
        if rebuild_balance and account.track_local_balance:
            requests[account.alias] = SyncRequest(
                last_knowledge_of_server=None, since_date=None, used_bootstrap=True
            )
            continue

        knowledge = None
        if bootstrap_since is None and plan_state is not None:
            knowledge = plan_state.account_server_knowledge.get(
                account.alias, plan_state.server_knowledge
            )
        if knowledge is None and start_date is None:
            start_date = prompt_for_start_date()
        requests[account.alias] = SyncRequest(
            last_knowledge_of_server=knowledge,
            since_date=start_date if knowledge is None else None,
            used_bootstrap=knowledge is None,
        )
    return requests


def _summary_skip_reason(transaction: RemoteTransaction | RemoteTransactionDetail) -> str | None:
    if transaction.deleted:
        return "deleted"
    if has_fx_marker(transaction.memo):
        return "already-converted"
    if has_legacy_fx_marker(transaction.memo):
        return "legacy-marker"
    return None


def _detail_skip_reason(transaction: RemoteTransactionDetail) -> str | None:
    summary_skip_reason = _summary_skip_reason(transaction)
    if summary_skip_reason is not None:
        return summary_skip_reason
    if transaction.subtransaction_count > 0:
        return "split"
    return None


def _prepare_update(
    plan: PlanConfig,
    account: AccountConfig,
    transaction: RemoteTransactionDetail,
    *,
    paired_transfer_counted: bool | None = None,
) -> PreparedUpdate:
    is_transfer = transaction.transfer_account_id is not None
    fx_rule = plan.fx_rates[account.currency]
    pair_label = fx_rule.pair_label(
        base_currency=plan.base_currency,
        source_currency=account.currency,
    )
    new_amount_milliunits = _convert_amount_milliunits(
        transaction.amount_milliunits,
        divide_to_base=fx_rule.divide_to_base,
        rate=fx_rule.rate,
    )
    # When this transaction is being FX-converted for the first time AND the
    # account has local-currency tracking enabled AND the row is currently
    # cleared/reconciled and not deleted, emit the ``[FX+]`` (counted) form so
    # that the balance engine does not have to issue a separate memo flip on
    # the same run. For non-tracked accounts or uncleared/deleted rows we stay
    # with the historic ``[FX]`` form.
    is_cleared = transaction.cleared in ("cleared", "reconciled")
    counted = account.track_local_balance and is_cleared and not transaction.deleted
    transfer_state = None
    if is_transfer and transaction.amount_milliunits != 0:
        direction_sign = 1 if transaction.amount_milliunits > 0 else -1
        transfer_state = desired_transfer_marker_state(
            direction_sign=direction_sign,
            current_side_counted=counted,
            paired_side_counted=bool(paired_transfer_counted),
        )
    marker = build_fx_marker(
        source_amount_milliunits=transaction.amount_milliunits,
        source_currency=account.currency,
        rate_text=fx_rule.rate_text,
        pair_label=pair_label,
        transfer_prefix=is_transfer,
        counted=counted or bool(paired_transfer_counted),
        transfer_state=transfer_state,
    )
    new_memo = append_fx_marker(transaction.memo, marker)
    request = TransactionUpdateRequest(
        transaction_id=transaction.id,
        amount_milliunits=new_amount_milliunits,
        memo=new_memo,
        payee_id=(
            transaction.payee_id
            if is_transfer and transaction.payee_id is not None
            else None
        ),
    )
    return PreparedUpdate(
        transaction_id=transaction.id,
        date=transaction.date,
        account_alias=account.alias,
        account_name=account.name,
        is_transfer=is_transfer,
        source_currency=account.currency,
        source_amount_milliunits=transaction.amount_milliunits,
        converted_currency=plan.base_currency,
        converted_amount_milliunits=new_amount_milliunits,
        rate_text=fx_rule.rate_text,
        pair_label=pair_label,
        old_memo=transaction.memo,
        new_memo=new_memo,
        request=request,
    )


def _convert_amount_milliunits(
    amount_milliunits: int,
    *,
    divide_to_base: bool,
    rate: Decimal,
) -> int:
    source_amount = Decimal(amount_milliunits)
    if divide_to_base:
        converted = source_amount / rate
    else:
        converted = source_amount * rate
    rounded = converted.quantize(_ONE_CENT_IN_MILLIUNITS, rounding=ROUND_HALF_UP)
    return int(rounded)


def _fetch_transactions_for_accounts(
    *,
    bindings: ResolvedBindings,
    selected_accounts: tuple[AccountConfig, ...],
    gateway: YnabGateway,
    account_sync_requests: Mapping[str, SyncRequest],
) -> tuple[
    list[tuple[AccountConfig, RemoteTransaction]], dict[str, int], list[SkippedTransaction]
]:
    fetched_items: list[tuple[AccountConfig, RemoteTransaction]] = []
    fetched_knowledge: dict[str, int] = {}
    skipped: list[SkippedTransaction] = []
    for account in selected_accounts:
        request = account_sync_requests[account.alias]
        account_id = bindings.account_ids[account.alias]
        snapshot = gateway.list_transactions_by_account(
            bindings.plan_id,
            account_id,
            since_date=(
                request.since_date
                if request.since_date is not None
                else FULL_HISTORY_SINCE_DATE
            ),
            last_knowledge_of_server=request.last_knowledge_of_server,
        )
        fetched_knowledge[account.alias] = snapshot.server_knowledge
        hidden_ids = (
            _hidden_import_ids(gateway, bindings.plan_id, account_id, snapshot.transactions)
            if request.last_knowledge_of_server is not None
            else set()
        )
        for transaction in snapshot.transactions:
            if transaction.id in hidden_ids:
                skipped.append(
                    SkippedTransaction(
                        transaction_id=transaction.id,
                        date=transaction.date,
                        account_alias=account.alias,
                        reason="hidden-import",
                    )
                )
                continue
            fetched_items.append((account, transaction))

    fetched_items.sort(key=lambda item: (item[1].date, item[1].id))
    return fetched_items, fetched_knowledge, skipped


def _hidden_import_ids(
    gateway: YnabGateway,
    plan_id: str,
    account_id: str,
    delta: Sequence[RemoteTransaction],
) -> set[str]:
    """A delta can expose both sides of a match. Only the register shows visibility."""
    linked_ids: set[str] = set()
    for row in delta:
        if row.matched_transaction_id is not None:
            linked_ids.update((row.id, row.matched_transaction_id))

    matched = [row for row in delta if not row.deleted and row.id in linked_ids]
    if not matched:
        return set()

    # Read once per account, even for multiple pairs. Use only membership here.
    # Other register rows and its newer checkpoint belong to a future sync.
    register = gateway.list_transactions_by_account(
        plan_id, account_id, since_date=min(row.date for row in matched)
    )
    visible_ids = {row.id for row in register.transactions if not row.deleted}
    return {row.id for row in matched if row.id not in visible_ids}


def _group_update_requests_by_account(
    updates: Sequence[PreparedUpdate],
) -> dict[str, tuple[TransactionUpdateRequest, ...]]:
    grouped_requests: dict[str, list[TransactionUpdateRequest]] = defaultdict(list)
    for update in updates:
        grouped_requests[update.account_alias].append(update.request)
    return {
        account_alias: tuple(requests)
        for account_alias, requests in grouped_requests.items()
    }


def _is_not_found_api_error(exc: ApiError) -> bool:
    if exc.status == 404:
        return True
    return "status=404" in str(exc)


def _dedupe_transfer_transactions(
    items: list[tuple[AccountConfig, RemoteTransaction]],
) -> tuple[list[tuple[AccountConfig, RemoteTransaction]], list[SkippedTransaction]]:
    selected: list[tuple[AccountConfig, RemoteTransaction]] = []
    skipped: list[SkippedTransaction] = []
    transfer_groups: dict[
        tuple[str, str], list[tuple[AccountConfig, RemoteTransaction]]
    ] = defaultdict(list)

    for account, transaction in items:
        if transaction.transfer_transaction_id is None:
            selected.append((account, transaction))
            continue
        transfer_groups[_transfer_group_key(transaction)].append((account, transaction))

    for group_items in transfer_groups.values():
        if len(group_items) == 1:
            selected.append(group_items[0])
            continue

        chosen = min(group_items, key=_transfer_preference_key)
        selected.append(chosen)
        for account, transaction in group_items:
            if (account, transaction) == chosen:
                continue
            skipped.append(
                SkippedTransaction(
                    transaction_id=transaction.id,
                    date=transaction.date,
                    account_alias=account.alias,
                    reason="paired-transfer",
                )
            )

    selected.sort(key=lambda item: (item[1].date, item[1].id))
    skipped.sort(key=lambda item: (item.date, item.transaction_id))
    return selected, skipped


def _transfer_group_key(transaction: RemoteTransaction) -> tuple[str, str]:
    if transaction.transfer_transaction_id is None:
        return (transaction.id, transaction.id)
    first, second = sorted((transaction.id, transaction.transfer_transaction_id))
    return first, second


def _transfer_preference_key(
    item: tuple[AccountConfig, RemoteTransaction],
) -> tuple[int, date, str, str]:
    account, transaction = item
    return (
        0 if transaction.amount_milliunits < 0 else 1,
        transaction.date,
        account.alias,
        transaction.id,
    )


def _refresh_server_knowledge_for_accounts(
    *,
    gateway: YnabGateway,
    prepared: PreparedConversion,
    checkpoints: dict[str, int],
    sentinel_ids: Mapping[str, str],
) -> None:
    written_ids = {update.transaction_id for update in prepared.updates}
    for entry in prepared.tracking:
        written_ids.update(flip.transaction_id for flip in entry.memo_flips)
        if entry.create_sentinel is not None or entry.update_sentinel is not None:
            written_ids.add(sentinel_ids[entry.account_alias])

    for alias, knowledge in checkpoints.items():
        snapshot = gateway.list_transactions_by_account(
            prepared.bindings.plan_id,
            prepared.bindings.account_ids[alias],
            since_date=FULL_HISTORY_SINCE_DATE,
            last_knowledge_of_server=knowledge,
        )
        # An unrelated change may have arrived while the user reviewed the
        # preview. Leave it in the next delta instead of acknowledging it unseen.
        if all(
            not row.deleted
            and (row.id in written_ids or row.transfer_transaction_id in written_ids)
            for row in snapshot.transactions
        ):
            checkpoints[alias] = snapshot.server_knowledge


def _attach_transfer_pair_counted_state(
    *,
    plan: PlanConfig,
    bindings: ResolvedBindings,
    gateway: YnabGateway,
    selected_accounts: Sequence[AccountConfig],
    items: list[tuple[AccountConfig, RemoteTransaction]],
) -> list[tuple[AccountConfig, RemoteTransaction]]:
    selected_ids = {bindings.account_ids[account.alias] for account in selected_accounts}
    tracked_account_ids = {
        bindings.account_ids[account.alias]
        for account in plan.accounts
        if account.track_local_balance
    }
    transactions_by_id = {transaction.id: transaction for _, transaction in items}
    detail_cache: dict[str, RemoteTransactionDetail] = {}
    enriched: list[tuple[AccountConfig, RemoteTransaction]] = []
    for account, transaction in items:
        paired_counted = _paired_transfer_counted_state(
            gateway=gateway,
            plan_id=bindings.plan_id,
            transaction=transaction,
            tracked_account_ids=tracked_account_ids,
            selected_ids=selected_ids,
            transactions_by_id=transactions_by_id,
            detail_cache=detail_cache,
        )
        if paired_counted == transaction.paired_transfer_counted:
            enriched.append((account, transaction))
            continue
        enriched.append(
            (
                account,
                replace(transaction, paired_transfer_counted=paired_counted),
            )
        )
    return enriched


def _paired_transfer_counted_state(
    *,
    gateway: YnabGateway,
    plan_id: str,
    transaction: RemoteTransaction,
    tracked_account_ids: set[str],
    selected_ids: set[str],
    transactions_by_id: Mapping[str, RemoteTransaction],
    detail_cache: dict[str, RemoteTransactionDetail],
) -> bool | None:
    paired_account_id = transaction.transfer_account_id
    paired_transaction_id = transaction.transfer_transaction_id
    if paired_account_id is None or paired_transaction_id is None:
        return None
    if paired_account_id not in tracked_account_ids:
        return False
    if paired_account_id not in selected_ids:
        # The memo is shared, but this run won't update the other sentinel.
        # Preserve that side's existing marker until it gets its own turn.
        return marker_counts_transaction(
            transaction.memo,
            direction_sign=-1 if transaction.amount_milliunits > 0 else 1,
            is_transfer=True,
        )

    paired_transaction = transactions_by_id.get(paired_transaction_id)
    if paired_transaction is not None:
        return _should_count_remote_transaction(paired_transaction)

    paired_detail = detail_cache.get(paired_transaction_id)
    if paired_detail is None:
        try:
            paired_detail = gateway.get_transaction_detail(plan_id, paired_transaction_id)
        except ApiError as exc:
            if _is_not_found_api_error(exc):
                return False
            raise
        detail_cache[paired_transaction_id] = paired_detail
    return _should_count_remote_detail(paired_detail)


def _should_count_remote_transaction(transaction: RemoteTransaction) -> bool:
    return transaction.cleared in ("cleared", "reconciled") and not transaction.deleted


def _should_count_remote_detail(transaction: RemoteTransactionDetail) -> bool:
    return transaction.cleared in ("cleared", "reconciled") and not transaction.deleted
