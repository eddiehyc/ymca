# YMCA Edge Cases

Every edge case is listed here with the tests that cover it. When a new edge case is discovered it must be added here **before** shipping test coverage, per `AGENTS.md`.

Legend:

- **Unit**: file/test under `tests/unit/`.
- **Offline workflow**: file/test under `tests/workflows/`.
- **Integration**: file/test under `tests/integration/`.

The "Required by AGENTS.md" section covers the edge cases explicitly called out in `AGENTS.md §Testing Requirements`. The "Additional" section covers cases discovered in the codebase that extend beyond that list.

## Required by AGENTS.md

### E1. Zero-amount transactions (pre- and post-conversion)

A transaction with amount `0` must not be skipped; the FX marker is still appended (`0 <CCY>`), and the uploaded amount remains `0` regardless of the configured rate.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_keeps_zero_amount_transactions`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — seed includes a zero-amount transaction on a foreign account.

### E2. Transfer transactions

A transfer pair (one "out" side in the source account, one "in" side in the target account) must be converted **once**, not twice. The surviving side uses a `+/-` literal prefix in the memo. Processing must not depend on the order accounts are fetched.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_processes_transfer_once_with_plus_minus_prefix`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — when `HKD Integration 2` exists, seeds an HKD↔HKD transfer; `PreparedConversion` asserts exactly one transfer update and at least one `paired-transfer` skip.

### E3. Transactions with split categories

Transactions whose `subtransaction_count > 0` are skipped by the main `sync` path. (The legacy migration helper handles split parents specifically; see E9.)

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_skips_deleted_and_split_transactions`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — seed includes a split transaction; integration asserts the main converter produced `skipped(reason="split")` and the YNAB record is untouched.

### E4. Transfer transactions with split categories

A split on the outflow leg of a transfer is still skipped by the main conversion pass (split rule wins over transfer handling), and the corresponding inflow leg in the paired account is also left untouched there. Already-marked split transfer parents can still be read during tracked-balance delta/rebuild runs, but if YMCA would need to rewrite their memo, the run now fails with a manual-action message because YNAB's API does not support updating transfer transactions with split categories reliably. The user must paste the suggested memo into the YNAB web UI and rerun the sync.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_split_transfer_is_skipped_not_converted`, `test_build_prepared_conversion_deduplicates_transfer_pairs`, `test_build_prepared_conversion_rebuild_balance_errors_for_split_transfer_memo_flip`, `test_build_prepared_conversion_allows_split_transfer_when_no_memo_flip_is_needed`; [`tests/unit/test_balance.py`](../tests/unit/test_balance.py) — `test_rebuild_transfer_memo_flip_preserves_payee_id`.
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_rebuild_tracking_errors_for_split_transfer_parent_workflow`.
- Integration: not exercised live (split transfer parents are unreliable via the YNAB API); offline workflow above covers the expectation.

## Additional edge cases discovered in the codebase

### E5. Transaction already carrying the current `[FX]` marker

Skipped with reason `already-converted`; the amount is not double-converted.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_uses_milliunit_precision_and_skips_marked_transactions`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — seed includes an already-marked HKD row; `PreparedConversion` skips it with `already-converted`.

### E6. Transaction carrying the legacy `(FX rate: ...)` marker

Skipped by the main CLI with reason `legacy-marker`; handled only by the migration helper.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_skips_legacy_marked_transactions`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — verifies the main CLI skips legacy-marked rows in live YNAB data.

### E7. Deleted transactions

Transactions with `deleted: true` are skipped. They must not contribute to `writes_performed`.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_skips_deleted_and_split_transactions`.
- Integration: covered implicitly by the leftover-sweep teardown; deleted transactions in the test plan never appear in subsequent runs' work set.

### E8. Cent-precision conversion (HKD divide)

YNAB amounts are milliunits, but FX-converted uploads are rounded to the nearest cent (10 milliunits) so the displayed account balance equals the sum of stored transaction amounts. `12340` at `7.8 HKD/USD` uploads `1580`, not `1582`. See §7.3 of [`spec.md`](spec.md).

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_convert_amount_milliunits_stores_cent_aligned_amounts` parametrically asserts cent alignment; the HKD round-trip test asserts `converted_amount_milliunits == 1580`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — HKD seed uses an amount sensitive to rounding direction (`-12340 HKD / 7.8`) and asserts the post-apply amount is `-1580` and cent-aligned (`% 10 == 0`).

### E9. Multiply FX path (`divide_to_base: false`, GBP)

For GBP with `divide_to_base: false`, `base = source * rate`. Conversion math and memo pair label (`USD/GBP`) must reflect this direction.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_multiply_path_when_divide_false`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — GBP seed covers this direction.

### E10. Long-rate memo rounding

The `rate_text` embedded in new `[FX]` memos is rounded to three decimal places (`ROUND_HALF_UP`) and normalized (trailing zeros trimmed), even when the configured `rate` has more precision. Conversion math still uses full precision.

- Unit: [`tests/unit/test_config.py`](../tests/unit/test_config.py) — `test_parse_rate_rounds_to_three_decimal_places`.
- Integration: not duplicated live (integration `rate_text` values are short); the unit test above is canonical for multi-decimal `rate` → three-decimal memo behavior.

### E11. Double-converted transactions (legacy repair pattern)

A transaction whose memo contains **both** a legacy marker and a current marker, where the amount equals the once-converted amount rather than the original. Requires `fix_double_converted_transactions.py` to repair (amount reset to the legacy substring, legacy segment stripped from memo).

- Unit: [`tests/unit/test_fix_double_converted_transactions.py`](../tests/unit/test_fix_double_converted_transactions.py).
- Integration: not applicable (`deprecated/one_off_scripts/` stays unit-tested only).

### E12. Unresolved legacy marker (no pair label configured)

If the legacy-memo helper encounters a legacy marker whose currency has no configured `fx_rates` entry, the transaction is skipped with reason `unconfigured-legacy-marker`, not rewritten.

- Unit: [`tests/unit/test_migrate_legacy_fx_memos.py`](../tests/unit/test_migrate_legacy_fx_memos.py) — `test_migrate_legacy_fx_memos_script_skips_unconfigured_currency`.
- Integration: not required (pure memo-parsing behavior).

### E13. Empty YNAB plan list

`ymca discover` prints `No YNAB plans found.` and exits `0` when the authenticated user has no plans.

- Unit: [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_discover_reports_when_no_plans_are_returned`.
- Integration: not exercised (the live user always has ≥1 plan).

### E14. Duplicate / missing plan or account name

`resolve_bindings` raises `ApiError` when the configured plan name matches zero or multiple YNAB plans, or when a configured account name matches zero or multiple accounts in the resolved plan.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_resolve_bindings_raises_when_plan_not_found`, `test_resolve_bindings_raises_when_multiple_plans_match`, `test_resolve_bindings_raises_when_account_missing`, `test_resolve_bindings_raises_when_account_matches_multiple`, `test_resolve_bindings_skips_deleted_remote_accounts`.
- Integration: not exercised (would require non-deterministic changes to the user's YNAB).

### E15. Bootstrap with no saved server knowledge

If selected accounts lack both an individual and a shared checkpoint, the CLI asks once for their bootstrap date. Accounts with a checkpoint continue from it. An explicit `--bootstrap-since` overrides all selected accounts' checkpoints for that run.

- Unit: [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_prompt_for_start_date_retries_until_valid_input`; [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_prompts_when_no_bootstrap_or_state`.
- Integration: not exercised (the test plan always has server knowledge after the first seed).

### E16. Invalid `--bootstrap-since` argument

An unparseable date on the CLI raises `argparse.ArgumentTypeError` and exits non-zero.

- Unit: [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_parse_date_argument_rejects_invalid_iso_date`.

### E17. `YmcaError` → exit 1; `KeyboardInterrupt` → exit 130

`main()` wraps dispatch in a handler that returns these exit codes for the two expected exception classes.

- Unit: [`tests/unit/test_cli.py`](../tests/unit/test_cli.py) — `test_main_translates_ymca_error_to_exit_code_one`, `test_main_translates_keyboard_interrupt_to_one_thirty`.

### E18. Soft-delete preservation in integration test plan

YNAB `DELETE /transactions/{id}` is soft; cleaned transactions remain in the plan with `deleted: true`. The harness relies on this being a no-op for active-state assertions and wipes every active transaction in the dedicated test plan before the session and after the session unless `YNAB_INTEGRATION_LEAVE_DIRTY` is set.

- Integration: [`tests/integration/conftest.py`](../tests/integration/conftest.py) — plan wipe + session teardown.

### E19. Rate-limit (429) handling

A `429 Too Many Requests` from YNAB triggers one retry after honoring `Retry-After`; a subsequent 429 fails the session with an actionable message rather than cascading into every remaining test.

- Integration: [`tests/integration/helpers.py`](../tests/integration/helpers.py) — `CountingYnabClient._invoke_with_backoff`.

### E20. Per-session budget cap

After 150 SDK calls, setup and workflow tests stop with `BudgetExceededError`. The final cleanup can use up to 20 additional calls to delete remaining rows and verify the dedicated plan is empty. The same plan guard applies throughout.

The [cleanup tests](../tests/unit/test_integration_helpers.py) exercise the reserve and plan guard in [the integration harness](../tests/integration/helpers.py).

### E21. Zero-amount non-transfer contributing to tracked balance

A cleared or reconciled transaction whose YNAB base-currency amount is `0` may still carry a signed memo amount (e.g. FX conversion rounded `0.499 HKD` to `0`). Sign inference falls back to the memo sign when the YNAB amount is `0` and the transaction is not a transfer.

- Unit: [`tests/unit/test_balance.py`](../tests/unit/test_balance.py).
- Integration: not covered live (needs a contrived zero-amount cleared row); unit tests above cover the branch.

### E22. Zero-amount transfer — interactive direction prompt

A transfer transaction whose YNAB amount is `0` carries a `+/-` literal prefix in the memo; direction cannot be inferred from either source. During `ymca sync --rebuild-balance`, the CLI prompts interactively per offending row (`(i)n/(o)ut/(s)kip`). Non-TTY with `--apply` fails fast. Dry-run without a TTY surfaces the ambiguous rows in the summary and skips them.

- Unit: [`tests/unit/test_balance.py`](../tests/unit/test_balance.py), [`tests/unit/test_cli.py`](../tests/unit/test_cli.py).
- Integration: not covered by the live suite (interactive prompt); asserted via unit tests.

### E23. Balance transitions under the dual-marker rule

The delta classifier compares the counted bit in the FX marker (`[FX+]` vs. `[FX]`) against the current cleared/deleted state, and acts on the 2×2:

| `was_counted` | `should_be_counted` | Balance | Memo flip |
|---------------|---------------------|---------|-----------|
| False | False | — | migrate legacy → `[FX]` on first touch |
| False | True  | add | flip to `[FX+]` |
| True  | False | subtract | flip active rows to `[FX]`, leave deleted rows unchanged |
| True  | True  | — | — |

All user-visible status transitions reduce to one cell:

- `uncleared → cleared/reconciled` on a `[FX]` row → add, flip to `[FX+]`.
- `cleared → reconciled` on `[FX+]` → no-op (the fix for the former double-count bug).
- `cleared → uncleared` on `[FX+]` → subtract, flip to `[FX]`.
- `cleared → deleted` on `[FX+]` → subtract once. YNAB leaves the deleted row's marker unchanged (see E35).
- `uncleared → deleted` on `[FX]` → no-op.
- `cleared → uncleared → cleared` (flip-flop): subtract then add ⇒ net zero.

Coverage:

- Unit: [`tests/unit/test_balance.py`](../tests/unit/test_balance.py) — one test per cell of the matrix plus dedicated regressions (`test_delta_cleared_to_reconciled_is_noop_on_counted_row`, `test_delta_counted_to_uncleared_subtracts_and_flips_back`, `test_delta_migrates_legacy_marker_to_counted_and_contributes`, `test_build_tracking_update_subtracts_counted_then_deleted`).
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — the full-lifecycle test drives cleared → deleted and asserts the sentinel memo reflects the subtracted balance.

### E24. Legacy `(FX rate: ...)` markers on tracked accounts

Legacy markers are treated as `was_counted=False`. On their first appearance in a tracked account's delta:

- Currently cleared + not deleted → add source amount, migrate memo to `[FX+]`.
- Currently uncleared or deleted → no balance change, migrate memo to `[FX]` so the row doesn't need re-examination on subsequent runs.

Coverage:

- Unit: [`tests/unit/test_balance.py`](../tests/unit/test_balance.py) — `test_delta_migrates_legacy_marker_to_counted_and_contributes`, `test_delta_migrates_legacy_marker_to_uncounted_on_uncleared_row`.

### E25. Editing a cleared/reconciled transaction that YMCA has already FX-converted — unsupported

The marker records the source-currency amount at FX-conversion time. Any subsequent edit to the YNAB amount (alone, with the memo wiped, or alongside a hand-edited memo) cannot be reconciled automatically — see `docs/spec.md` §12.8 for the breakdown of the three sub-scenarios.

Delete the row in YNAB and enter a replacement. Sync subtracts the deleted row's contribution and adds the new entry with a fresh `[FX+]` marker.

**Recovery from drift caused by prior hand-edits**: `ymca sync --rebuild-balance --apply`. Rebuild re-derives the balance from all active cleared FX-marked rows and re-normalizes every marker bracket to match its current cleared/deleted state.

- Unit: (intentionally not exercised — the bad states are user-created; the model simply has no safe action to take).
- Integration: (not a supported workflow).

### E26. First-time tracking on this device

When tracking starts, YMCA looks for an existing sentinel before creating one (see E29). If none exists, it computes the initial balance from the transactions in scope. Run `ymca sync --rebuild-balance` to include older history.

- Unit: [`tests/unit/test_balance.py`](../tests/unit/test_balance.py).
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — asserts the sentinel appears on first apply run.

### E27. Tolerance check ≤ 0.02 stronger currency

At the end of every sync run (delta or rebuild), YMCA compares the tracked source-currency balance to YNAB's reported `cleared_balance` in base currency. Drift is reported in the "stronger currency" (base when `divide_to_base: true`; source otherwise). Drift beyond `0.02` of that unit prints a warning and suggests `ymca sync --rebuild-balance`; the run itself still exits `0`.

- Unit: [`tests/unit/test_balance.py`](../tests/unit/test_balance.py) — exact-boundary, under, and over cases for both FX directions.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — drift-free path under live data.

### E28. Sentinel transaction detection and exclusion

The sentinel is identified by exact payee-name match against `[YMCA] Tracked Balance`. The sentinel row:

- is never FX-converted,
- is never counted towards the tracked balance,
- is created only when missing and updated when its memo or amount needs correction,
- gets a green `flag_color` on each write.

Applying saves the ID under `plans.<alias>.sentinel_ids.<account_alias>` even when the sentinel needs no write. A quiet delta can then fetch it by ID.

### E29. Missing or stale sentinel ID on this device

Another device may have created the sentinel before this device's latest checkpoint or bootstrap date. If the current fetch and saved ID yield no active sentinel in the right account, YMCA searches that account's full history once. It skips this extra request when the original fetch already covered all history. Only the active sentinel enters the sync from that search, so older transactions stay outside the conversion and balance calculations.

A missing, deleted, renamed or wrong-account row cannot serve as the sentinel. YMCA reuses an active replacement when available and creates one only if the search finds none.

- [Conversion tests](../tests/unit/test_conversion.py) cover direct lookup and creation. [Offline discovery tests](../tests/workflows/test_sentinel_discovery.py) cover stale IDs, date boundaries and request counts.
- The [live session](../tests/integration/test_z_integration_session_workflow.py) drops the local ID and verifies that applying recovers it without writing another sentinel.

### E30. Partial-clear transfer pairs on tracked accounts

When `--account` selects only one side, YMCA preserves the other side's counted state in the shared memo. For a new nonzero transfer with both sides cleared, only the selected side gets counted. Syncing the other account later adds its contribution and promotes the marker to `[FX+]`.

Transfer pairs share one YNAB memo, but local-currency tracking needs to know whether neither side, one side, or both sides have already been counted. YMCA therefore uses four transfer-aware marker states: `[FX]` for neither side counted, `[FX+]` for both, `[FX→]` when only the outflow side is counted, and `[FX←]` when only the inflow side is counted. When the second side clears, the marker promotes to `[FX+]`; when one side is un-cleared later, it demotes back to the directional form without losing the paired side's counted state.

- Unit: [`tests/unit/test_memo.py`](../tests/unit/test_memo.py), [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py), [`tests/unit/test_balance.py`](../tests/unit/test_balance.py).
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_transfer_tracking_partial_clear_workflow`.
- Integration: [`tests/integration/test_z_integration_session_workflow.py`](../tests/integration/test_z_integration_session_workflow.py) — optional HKD↔HKD transfer with one leg cleared first, then both.

### E31. Legacy memo migration for split transfer parents

The deprecated `migrate_legacy_fx_memos.py` helper cannot safely migrate split transfer parents through the YNAB API. Even a memo-only update on that row shape is not reliably supported, so those transactions remain manual-only in the YNAB web UI.

- Historical local-only coverage still exists in [`tests/unit/test_migrate_legacy_fx_memos.py`](../tests/unit/test_migrate_legacy_fx_memos.py) and [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py), but those fakes do not prove live YNAB API support for this row shape.

### E32. YNAB windows transaction fetches to ~12 months when `since_date` is omitted

YNAB's transactions endpoints (`GET .../accounts/{id}/transactions` and the budget-wide variant) silently limit results to roughly the trailing 12 months when no `since_date` is passed. Crucially, supplying `last_knowledge_of_server` does **not** bypass the window: a knowledge-only delta omits changed rows whose *date* is older than the window, and a `since_date`-less "full scan" omits old rows entirely.

Observed consequences before the fix:

- `--rebuild-balance` full scans silently dropped every row older than 12 months, undercounting the tracked balance by exactly the sum of the aged-out cleared rows (discovered live: a rebuild missed an account's first two months — including its Starting Balance — once the account crossed the 12-month mark, while the drift check correctly compared against YNAB's full-history `cleared_balance` header).
- Delta runs could never see edits (e.g. un-clearing) made to rows older than the window, so the memo ledger would drift silently.

Every transaction list request sends an explicit `since_date`. Full scans and deltas use `FULL_HISTORY_SINCE_DATE` (`2000-01-01`, defined in `ymca.conversion`) because YNAB allows transactions backdated before plan creation. A bootstrap uses the chosen start date and a match lookup uses the earliest affected date (E38). The integration cleanup sweep passes the full-history floor so backdated seed rows cannot survive the plan wipe.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_delta_fetch_carries_since_date_floor`, `test_build_prepared_conversion_rebuild_balance_full_scans_only_tracked_accounts` (floor on full scans), `test_execute_conversion_saves_follow_up_server_knowledge` (floor on the post-write knowledge refresh).
- Integration: [`tests/integration/test_sync_full_history_window.py`](../tests/integration/test_sync_full_history_window.py) — seeds a cleared row backdated ~14 months and asserts a rebuild full scan against the live API still fetches, converts, and counts it.

### E33. A transaction disappears after the list request

An active conversion candidate can disappear between the list and detail requests. As a fallback, YMCA excludes the stale row from conversion and tracking if the detail request returns 404 (`missing`) or reports deletion (`deleted`). Other detail errors abort the run. A row already marked deleted in the delta still reverses any previous contribution (E23). A missing sentinel triggers discovery (E29).

The adapter includes `transaction_id=` in detail errors for diagnosis. The live API cannot reliably reproduce a deletion between requests, so the unit tests simulate this race.

- Unit: [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_skips_missing_detail_404`, `test_build_prepared_conversion_reraises_non_404_detail_errors`; [`tests/unit/test_ynab_client.py`](../tests/unit/test_ynab_client.py) — `test_ynab_client_get_transaction_detail_wraps_exception`.

### E34. Row entered as cleared drifts against the pre-conversion `cleared_balance`

`cleared_balance` is read from the account snapshot at the start of the run, before any FX write lands. A row the user entered as *cleared* is therefore still counted there at its **source-currency** amount, while the tracked balance already counts it as source currency destined for conversion. Comparing the two directly reports the entire FX spread of that row as drift.

Observed: an HKD account holding 780.00 HKD (100.00 USD in YNAB) plus a newly entered cleared 78 HKD row was reported as `-68.00 USD (DRIFT)` and told the user to run `ymca sync --rebuild-balance`. Nothing was wrong: the run's own write brings the account to 110.00 USD, matching the 858.00 HKD tracked balance. Re-running the sync after the apply reported no drift, so the warning was a one-run artifact of comparing a post-write figure against a pre-write one.

Fix: the tolerance check rebases onto the balance YNAB will report *after* this run's writes (`docs/spec.md` §12.6). Only cleared/reconciled rows join the projection — rewriting an uncleared row moves `uncleared_balance`, not `cleared_balance` — and a transfer write is mirrored onto the paired account with the opposite sign when that leg is cleared too.

This does not weaken the check. The projection cancels exactly the FX spread of rows this run converts, and never touches rows YMCA skips, so E25's hand-edit drift (`already-converted`, so never converted again), split rows, and legacy-marker rows all still surface.

- Unit: [`tests/unit/test_balance.py`](../tests/unit/test_balance.py) — `test_pending_conversion_delta_rebases_the_drift_check`, `test_pending_conversion_delta_does_not_mask_unrelated_drift`; [`tests/unit/test_conversion.py`](../tests/unit/test_conversion.py) — `test_build_prepared_conversion_populates_tracking_for_tracked_account`, `test_build_prepared_conversion_leaves_drift_baseline_alone_for_uncleared_rows`, `test_build_prepared_conversion_rebases_paired_transfer_leg_drift_baseline`.
- Offline workflow: [`tests/workflows/test_offline_workflows.py`](../tests/workflows/test_offline_workflows.py) — `test_new_cleared_transaction_does_not_report_drift_workflow`, `test_hand_edited_converted_row_still_reports_drift_workflow`.
- Integration: [`tests/integration/test_sync_cleared_conversion_drift.py`](../tests/integration/test_sync_cleared_conversion_drift.py) — seeds and converts a cleared row, enters a second cleared row, and asserts the next sync prepares the conversion while staying within tolerance.

### E35. Pending changes in accounts omitted by `--account`

If accounts A and B both changed, applying only A must leave B's changes available for the next sync. YMCA preserves the shared `server_knowledge` and saves A's checkpoint in `account_server_knowledge`. Advancing A separately also prevents a deleted `[FX+]` row in A from reducing its balance twice. A full apply clears overrides when the checkpoints align.

The [offline workflows](../tests/workflows/test_offline_workflows.py) and [live session](../tests/integration/test_z_integration_session_workflow.py) exercise filtered sync followed by a full sync.

### E36. Confirmation with no conversions

A preview with zero conversions can still include tracking writes or a new local checkpoint. Confirmation applies those changes. Declining or reaching EOF preserves the existing sync state and records only API usage.

The [CLI tests](../tests/unit/test_cli.py) cover state-only confirmation, invalid answers, EOF and non-interactive input.

### E37. Other changes arrive during confirmation

The post-write refresh can include a transaction that changed while the preview was open. If a row is unrelated to the writes or was deleted, YMCA keeps the affected account's preview checkpoint. The next sync picks up the change. Avoid editing the same transactions or running a second sync while a preview is open, since applying uses the prepared amounts and memos.

The [offline workflows](../tests/workflows/test_offline_workflows.py) add a transaction during confirmation. The [live session](../tests/integration/test_z_integration_session_workflow.py) clears a different transaction during confirmation and verifies the next delta counts it.

### E38. A matched bank import appears twice in a delta

When a posted import matches an uncleared register entry, the delta can show both rows as active and cleared. YMCA checks active rows linked by `matched_transaction_id` against the account's regular register (§7.1 of [the spec](spec.md)). It skips a linked row absent from the register as `hidden-import` before any detail request, transfer pairing, conversion or balance calculation. A visible entry can move from `[FX]` to `[FX+]` and contribute its source amount once.

The [live regression](../tests/integration/test_sync_matched_import.py) matches a $13.50 import to a £10 purchase already converted to $13.50. Counting both rows used to record £23.50 of spending. The correct sentinel shows `-10.00 GBP [YMCA-BAL]`. The [unit tests](../tests/unit/test_matched_imports.py) cover the register lookup and skip decisions.

If an earlier sync saved an incorrect balance, preview `ymca sync --account ALIAS --rebuild-balance` and review the result before confirming.
