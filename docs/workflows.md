# YMCA Workflows

Every user-facing workflow is listed here with the tests that cover it. When a new workflow is added or discovered, it must be documented here before merging.

Legend:

- **Unit**: file under `tests/unit/` that covers the workflow in isolation with a `FakeGateway`.
- **Offline workflow**: file under `tests/workflows/` that exercises the workflow end-to-end against a stateful in-memory YNAB gateway.
- **Integration**: file under `tests/integration/` that exercises the workflow through the real YNAB adapter against the `_Intergration Test_ USE ONLY` plan.

## W1. `ymca config init`

Create a placeholder config file at the supplied (or default) path. Optional `--force` overwrites an existing file.

- Unit: [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_config_init_writes_template`; [`tests/unit/test_config.py`](../tests/unit/test_config.py) — `test_write_config_template_overwrites_with_force`, `test_write_config_template_refuses_existing_file_without_force`, `test_write_config_template_creates_parent_directories`.
- Integration: not applicable (offline; writes to a local path only).

## W2. `ymca config check`

Validate a config file, confirm API-key access, authenticate against YNAB, resolve plan and account names.

- Unit: [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_config_check_reports_success`.
- Integration: [`tests/integration/test_config_check_workflow.py`](../tests/integration/test_config_check_workflow.py) — resolves the test plan and accounts live.

## W3. `ymca discover`

List visible YNAB plans and their open accounts. Closed and deleted accounts are hidden.

- Unit: [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_discover_hides_closed_accounts`, `test_discover_reports_when_no_plans_are_returned`, `test_discover_reports_when_plan_has_no_accounts`.
- Integration: [`tests/integration/test_discover_workflow.py`](../tests/integration/test_discover_workflow.py).

## W4. `ymca sync` (preview and confirm)

On a terminal, review the proposed conversions and tracking changes. Type `y` or `yes` to apply them without repeating the reads. Press Enter or answer `n` or `no` to stop after the preview. EOF at confirmation and redirected input or output also leave the run as a preview. A preview alone records only API usage.

- [CLI tests](../tests/unit/test_cli.py) cover confirmation, cancellation, request counts and saving a checkpoint with no remote writes. [Conversion tests](../tests/unit/test_conversion.py) verify dry runs perform no writes.
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_sync_apply_then_quiet_delta_workflow`.
- The [live session](../tests/integration/test_z_integration_session_workflow.py) confirms a preview and checks that plan discovery runs once.

## W5. `ymca sync --apply`

Skip confirmation, apply the changes to YNAB and save the resulting sync checkpoints locally.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_execute_conversion_saves_follow_up_server_knowledge`, `test_execute_conversion_batches_writes_per_account`; [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_sync_apply_updates_state_file`.
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_sync_apply_then_quiet_delta_workflow`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — executes `execute_conversion` against the live test plan with a shared seed dataset.

## W6. `ymca sync --bootstrap-since YYYY-MM-DD`

Ignore saved checkpoints for this run and sync transactions from the given date.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_bootstrap_since_overrides_saved_server_knowledge`; [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_parse_date_argument_rejects_invalid_iso_date`, `test_parse_date_argument_accepts_iso_date`, `test_prompt_for_start_date_retries_until_valid_input`.
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_sync_bootstrap_and_account_filter_workflow`.
- Integration: [`tests/integration/test_sync_bootstrap_and_filter.py`](../tests/integration/test_sync_bootstrap_and_filter.py).

## W7. `ymca sync --account ALIAS`

Limit the sync to one or more configured account aliases. Unknown or disabled aliases raise `UserInputError`.

Applying a subset leaves the shared checkpoint unchanged and saves each selected account's progress separately. A subsequent sync resumes each account from its own checkpoint or the shared fallback. When all enabled accounts are in sync, a full apply updates the shared checkpoint and clears redundant overrides.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_raises_for_unknown_account_alias`.
- [Offline workflows](../tests/workflows/test_offline_workflows.py) and the [live session](../tests/integration/test_z_integration_session_workflow.py) cover filtered applies and subsequent syncs. The [bootstrap integration test](../tests/integration/test_sync_bootstrap_and_filter.py) checks account selection.

## W8. Legacy memo migration (deprecated helper)

Rewrite legacy `(FX rate: ...)` memos into the current `[FX] ... (rate: ... PAIR)` format. Non-split rows are batched. Transfer transactions with split categories remain manual-only because YNAB's API does not reliably update that row shape.

Script: [`deprecated/one_off_scripts/migrate_legacy_fx_memos.py`](../deprecated/one_off_scripts/migrate_legacy_fx_memos.py).

- Unit: [`tests/unit/test_migrate_legacy_fx_memos.py`](../tests/unit/test_migrate_legacy_fx_memos.py).
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_migrate_legacy_memo_workflow`, `test_migrate_legacy_split_transfer_workflow`.
- Integration: not applicable (`deprecated/one_off_scripts/` stays unit-tested only).

## W9. Double-conversion repair (deprecated helper)

Fix transactions that were converted twice: both a legacy and a current marker are present; the amount is the already-converted value rather than the original.

Script: [`deprecated/one_off_scripts/fix_double_converted_transactions.py`](../deprecated/one_off_scripts/fix_double_converted_transactions.py).

- Unit: [`tests/unit/test_fix_double_converted_transactions.py`](../tests/unit/test_fix_double_converted_transactions.py).
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_fix_double_converted_transaction_workflow`.
- Integration: not applicable (`deprecated/one_off_scripts/` stays unit-tested only).

## W10. Account delta inspection (deprecated helper)

Query YNAB for transactions changed since a given `last_knowledge_of_server`, account by account.

Script: [`deprecated/one_off_scripts/get_account_delta.py`](../deprecated/one_off_scripts/get_account_delta.py).

- Unit: [`tests/unit/test_get_account_delta.py`](../tests/unit/test_get_account_delta.py).
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_get_account_delta_workflow`.
- Integration: not applicable (`deprecated/one_off_scripts/` stays unit-tested only).

## W11. `ymca sync` with local currency tracking

Enable `track_local_balance: true` to maintain a source-currency balance on a zero-amount, reconciled transaction with payee `[YMCA] Tracked Balance`. Clearing a transaction adds its value. Deleting or unclearing it reverses that contribution (E23). Quiet deltas leave the sentinel untouched.

When a posted import matches an uncleared entry, the delta can contain both records. Sync checks the account register once for all matches in that delta and counts only the visible entry (E38). The [matched-import test](../tests/integration/test_sync_matched_import.py) exercises YNAB's matching and checks the saved balance.

An account added on another device can already have a sentinel outside the current delta. YMCA reuses that row and caches its ID on apply, even when the memo needs no update. The [sentinel discovery workflows](../tests/workflows/test_sentinel_discovery.py) and [live session](../tests/integration/test_z_integration_session_workflow.py) cover this case.

Transfers share one memo. Directional markers (`[FX→]` / `[FX←]`) identify the counted side when only one has cleared. If a split transfer needs a memo change, YMCA stops and asks for a manual edit in YNAB. The drift check warns when the tracked balance differs from the projected cleared balance by over `0.02` stronger-currency units (E34).

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) and [`tests/unit/test_balance.py`](../tests/unit/test_balance.py) — covers the transition matrix, transfer marker states, sentinel upsert, tolerance math.
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_tracking_uncleared_then_cleared_updates_sentinel`, `test_local_currency_tracking_lifecycle_workflow`, `test_transfer_tracking_partial_clear_workflow`, `test_new_cleared_transaction_does_not_report_drift_workflow`, `test_hand_edited_converted_row_still_reports_drift_workflow`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — tracking, uncleared→cleared, delete/reversal, optional HKD transfer legs, rebuild; [`tests/integration/test_sync_cleared_conversion_drift.py`](../tests/integration/test_sync_cleared_conversion_drift.py) — newly entered cleared row stays within tolerance.

## W12. `ymca sync --rebuild-balance`

Recovery mode for a tracked account whose sentinel has drifted (e.g. a cleared transaction was edited, un-cleared, or the sentinel was edited by hand). Ignores saved `server_knowledge` for the selected accounts, re-fetches every active transaction (sending the explicit `since_date` floor so YNAB's default 12-month window cannot truncate the scan — see E32), parses both legacy `(FX rate: ...)` and current `[FX] ...` markers to derive the source amount per row, and recomputes the sentinel from scratch. Requires at least one account in scope with `track_local_balance: true`; mutually exclusive with `--bootstrap-since`. Prompts interactively for the direction of any zero-amount transfer encountered (see E22). If rebuild would need to rewrite the memo on a split transfer parent, YMCA errors and prints the manual web-UI memo update the user needs to make first.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py), [`tests/unit/test_balance.py`](../tests/unit/test_balance.py), [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — covers full-scan parsing, split exclusion, argparse wiring, mutex enforcement.
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_local_currency_tracking_lifecycle_workflow`, `test_rebuild_tracking_errors_for_split_transfer_parent_workflow`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — rebuild after hand-edited sentinel memo; [`tests/integration/test_sync_full_history_window.py`](../tests/integration/test_sync_full_history_window.py) — rebuild fetches rows older than YNAB's default 12-month window (E32).

## Path Resolution Workflows

These are cross-cutting behaviors exercised by several commands:

- `YMCA_CONFIG_PATH` / `YMCA_STATE_PATH` env overrides, XDG defaults — unit: [`tests/unit/test_paths.py`](../tests/unit/test_paths.py).
- API-key resolution order (`YNAB_API_KEY` → `secrets.api_key_file` → prompt) — unit: [`tests/unit/test_secrets.py`](../tests/unit/test_secrets.py).
