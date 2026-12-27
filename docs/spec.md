# YMCA Specification

## 1. Overview

`ymca` is a typed Python CLI for converting foreign-currency YNAB transactions into a configured base currency and updating those transactions in place.

The product is intentionally local-first:

- secrets stay out of tracked source
- YNAB UUIDs stay out of tracked config
- sync state is stored locally
- the core conversion engine is separate from the CLI

## 2. Scope

### 2.1 Goals

- Use the official YNAB Python SDK.
- Use `uv` for project management.
- Keep the codebase strongly typed.
- Keep config human-edited and identifier-free.
- Persist YNAB delta sync state locally.
- Round uploaded converted amounts to cent precision so the displayed account balance matches the stored transaction sum.
- Append a deterministic FX memo marker for idempotency.
- Keep the conversion engine reusable for a later web application.

### 2.2 Non-Goals

- Automatic FX-rate fetching
- Historical FX rates
- Split-transaction conversion in the main CLI
- A web UI in v1

## 3. Supported CLI Surface

### 3.1 `ymca config init [--path PATH] [--force]`

Creates a placeholder config file with no secrets and no YNAB IDs.

Does not contact the YNAB API.

### 3.2 `ymca config check [--path PATH]`

Performs an online validation pass:

- validates config schema
- confirms an API key is available
- verifies YNAB authentication
- resolves the configured budget name
- resolves configured account names

Prints `YNAB API requests: N this run; M / 200 in the rolling hour`. `N` is this process; `M` is local timestamps still inside the trailing hour (including this run). YNAB caps each API key at 200 requests per rolling hour. The rolling total is stored in the runtime state file (`YMCA_STATE_PATH` / default state path), not the `--path` config file.

### 3.3 `ymca discover`

Lists visible YNAB budgets and open accounts to help the user fill in the config file.

Closed and deleted accounts are not shown.

Prints the same this-run and rolling-hour YNAB request counters as `config check`, using the runtime state file.

### 3.4 `ymca sync [--account ALIAS]... [--apply] [--bootstrap-since YYYY-MM-DD] [--rebuild-balance]`

- shows a dry-run preview by default. When input and output are terminals, asks `Apply these changes and save sync state? [y/N]` after the preview, even when only local state would change
- accepts `y` or `yes` case-insensitively to apply the prepared changes in the same client session. Confirmation adds no API calls. Enter, `n`, `no` or EOF leave the run dry. Other answers repeat the prompt
- skips confirmation with `--apply`. Redirected input or output keeps the default run dry
- uses the saved checkpoint for each account (§6). An explicit `--bootstrap-since` overrides all selected checkpoints for this run
- asks once for a bootstrap date for selected accounts that have no checkpoint and need a start date
- saves sync progress only for the accounts included in a successful apply
- if `--rebuild-balance` is supplied, switches tracked accounts into full-scan mode (see §12); mutually exclusive with `--bootstrap-since`
- prints prepared updates, skipped rows, and local-currency tracking in aligned tables
- prints `YNAB API requests: N this run; M / 200 in the rolling hour` for HTTP calls made during the run (reads, writes, and the post-apply knowledge refresh). Empty batch updates are not counted. `M` includes earlier runs still inside the trailing hour.

## 4. Runtime Path Resolution

Path handling is intentionally split between config-management commands and runtime commands.

### 4.1 Config-Management Commands

`ymca config init --path ...` and `ymca config check --path ...` operate on the explicit path supplied by the user.

They do not change the runtime config path used by later `discover` or `sync` commands.

### 4.2 Runtime Commands

`ymca discover` and `ymca sync` resolve the config path in this order:

1. `YMCA_CONFIG_PATH`
2. `~/.config/ymca/config.yaml`

They resolve the state path in this order:

1. `YMCA_STATE_PATH`
2. `~/.local/state/ymca/state.yaml`

API key resolution order:

1. `YNAB_API_KEY`
2. `secrets.api_key_file`
3. interactive prompt

## 5. Local Files

### 5.1 Config File

Default path:

```text
~/.config/ymca/config.yaml
```

Example:

```yaml
version: 1
secrets:
  api_key_file: ~/.config/ymca/ynab_api_key

plan:
  alias: personal
  name: Example YNAB Budget Name
  base_currency: USD

accounts:
  hkd_wallet:
    name: Example HKD Account
    currency: HKD
    enabled: true

fx_rates:
  HKD:
    rate: "7.8"
    divide_to_base: true
```

In the config schema, `plan` refers to the YNAB budget.

Validation rules:

- `version` must be `1`
- `plan.alias`, `plan.name`, and account aliases must be non-empty strings
- `plan.name` must exactly match the YNAB budget name
- Each configured account `name` must exactly match the YNAB account name
- `plan.base_currency` and account `currency` values must be 3-letter uppercase currency codes
- at least one account must be configured
- at least one account must be enabled
- enabled accounts must not use the base currency
- every enabled account currency must have an `fx_rates` entry
- every FX `rate` must be greater than `1`
- `divide_to_base` must be a boolean

FX semantics:

- `divide_to_base: true` means `base = source / rate`
- `divide_to_base: false` means `base = source * rate`
- if base is `USD` and source is `HKD`, store `7.8` with `divide_to_base: true`
- if base is `USD` and source is `GBP`, store `1.35` with `divide_to_base: false`
- conversion math uses the configured `rate` value at full `Decimal` precision (whatever you type in YAML)
- the rate string embedded in new `[FX]` markers from the main converter is the same value rounded to three decimal places (`ROUND_HALF_UP`), then normalized (trailing fractional zeros dropped when possible), matching memo formatting for long rates such as GBP

### 5.2 State File

Default path:

```text
~/.local/state/ymca/state.yaml
```

Example:

```yaml
version: 1
api_request_times:
  - "2026-08-22T04:12:03.001000Z"
plans:
  personal:
    plan_id: 00000000-0000-0000-0000-000000000000
    account_ids:
      hkd_wallet: 11111111-1111-1111-1111-111111111111
    server_knowledge: 42
    account_server_knowledge:
      hkd_wallet: 47
    sentinel_ids:
      hkd_wallet: 22222222-2222-2222-2222-222222222222
```

The state file is local-only and must not be committed.

It stores:

- resolved YNAB budget IDs
- resolved YNAB account IDs
- `server_knowledge`, the shared checkpoint for each plan. It can be null before the first full apply
- `account_server_knowledge`, an optional map of account aliases to integer checkpoints that differ from the shared value. Older state files use the shared value for every account
- `sentinel_ids`, an optional map of account aliases to tracked balance transaction IDs (§12). These allow a direct lookup when a delta omits an unchanged sentinel
- `api_request_times`: UTC timestamps of YNAB HTTP calls made by this CLI on this machine. Used to estimate usage against YNAB's **200 requests per rolling hour** cap. The list is local-only, omitted when empty, and pruned to the trailing hour on every write. It is not YNAB's server-side remaining quota.

## 6. Sync Model

- YNAB delta sync is the default model.
- For each account, YMCA sends its `account_server_knowledge` value as `last_knowledge_of_server` if present, otherwise the plan's `server_knowledge`. If both are absent, that account needs a bootstrap date. The CLI shows each alias's starting point when they differ.
- Dry runs save only `api_request_times`. Applying saves checkpoints, sentinel IDs and API usage, even on runs with no remote writes.
- A partial apply leaves the shared checkpoint unchanged and records progress for each selected alias. This keeps pending changes in omitted accounts visible and avoids applying a deleted row's balance reversal twice. The same rule applies to filtered bootstraps and rebuilds.
- An apply covering every enabled account refreshes the shared checkpoint to the latest observed value. Each account retains its own checkpoint if it differs. Matching overrides are removed. Repeating the same alias selects it only once.
- After writes, YMCA requests a delta for each selected account from its own preview snapshot. If that delta includes a deletion or an unrelated transaction, YMCA keeps that account's preview checkpoint so the next sync can process the change. Otherwise it saves the post-write value. The preview does not lock transactions against simultaneous edits.
- **Every transaction list request carries an explicit `since_date`.** YNAB otherwise limits results to roughly the trailing 12 months, even with `last_knowledge_of_server`. Delta requests, rebuild scans and the post-write refresh use `FULL_HISTORY_SINCE_DATE` (`2000-01-01`) to include older rows (E32). Bootstrap requests use the chosen start date. The register lookup for matched imports starts at the earliest affected date (§7.1).

## 7. Conversion Semantics

### 7.1 Selection Rules

- process enabled configured accounts only
- fetch transactions account-by-account
- process linked transfers only once per pair

Before pairing transfers, converting amounts or tracking balances, YMCA checks active delta rows linked by `matched_transaction_id`, including any active partner present in the delta. It reads the register once per affected account from the earliest active match date, omitting `last_knowledge_of_server`. YMCA skips linked rows absent from the active register. The lookup supplies no additional transactions or sync checkpoint. Bootstrap and rebuild scans already read the register and need no extra match lookup.

### 7.2 Skip Rules

The main CLI skips:

- deleted transactions
- hidden matched imports (`hidden-import`), identified by register membership before detail requests (E38)
- transactions that disappear between listing and detail lookup (`missing` on HTTP 404, E33)
- split transactions
- transactions already containing the current `[FX]` marker
- transactions containing the legacy `(... FX rate: ...)` marker

### 7.3 Amount Precision

- YNAB amounts are treated as milliunits
- conversion uses `Decimal`
- uploads are rounded to the nearest **cent** (10 milliunits) using `ROUND_HALF_UP`
- FX `rate` values from config are not rounded for conversion math; memo markers use a shorter display form for the same rate (see Memo Format)

Cent-precision uploads keep YNAB's displayed account balance (which cent-rounds each transaction for display) equal to the raw sum of stored milliunit transaction amounts. The source-currency memo payload preserves the original precision (typically two decimal places) so local-currency tracking still computes from the exact figure.

Example:

- YNAB amount `12340` means `12.34`
- with `7.8 HKD/USD`, the exact conversion is `1582.05…`
- YMCA uploads `1580` (the nearest cent), not `1582` (the nearest milliunit)
- the memo still records the exact source amount `12.34 HKD`

### 7.4 Transfer Handling

- transfer transactions are converted
- transfer memo amounts use a literal `+/-` prefix
- when both sides appear, YMCA converts the pair once
- when `--account` leaves a tracked account out, the shared memo preserves that account's previous counted state. A newly converted nonzero transfer can have just one counted side even if both sides have cleared

## 8. Memo Format

The current FX marker is appended to the end of the memo. It uses one of four bracket forms:

- `[FX]`  — converted but **not** counted toward a tracked local-currency balance.
- `[FX+]` — converted **and** already counted toward the tracked balance. For transfers, this means both sides are counted.
- `[FX→]` — transfer marker meaning only the outflow side is currently counted.
- `[FX←]` — transfer marker meaning only the inflow side is currently counted.

Non-transfer rows only use `[FX]` and `[FX+]`. The directional variants exist because transfer pairs share one memo in YNAB, so a partially cleared tracked transfer needs a way to preserve which side has already contributed to the running balance.

Examples:

- `Dinner | [FX] -123.45 HKD (rate: 7.8 HKD/USD)`
- `Dinner | [FX+] -123.45 HKD (rate: 7.8 HKD/USD)`
- `[FX] 500 HKD (rate: 0.128 USD/HKD)`
- `[FX+] +/-78 HKD (rate: 0.128 USD/HKD)`
- `[FX→] +/-78 HKD (rate: 7.8 HKD/USD)`
- `[FX←] +/-78 HKD (rate: 7.8 HKD/USD)`

The marker state is consumed by the local-currency tracking engine (see §12) to avoid double-counting on benign transitions like `cleared → reconciled` and to preserve partial-clear transfer state across both transfer legs. Accounts without `track_local_balance: true` always use the `[FX]` form.

Formatting rules:

- source amounts are rounded to 2 decimal places for memo display
- FX rates in new markers from the main converter are rounded to 3 decimal places for memo display (`ROUND_HALF_UP`)
- trailing fractional zeros after the decimal point are trimmed when possible (for both source amounts and rates)
- thousands separators are used when applicable
- non-transfer positives show no sign
- non-transfer negatives show `-`
- transfers show a literal `+/-`

Detection rule:

- any memo containing the structured `[FX] ... (rate: ...)`, `[FX+] ... (rate: ...)`, `[FX→] ... (rate: ...)`, or `[FX←] ... (rate: ...)` marker is treated as already converted; the FX conversion path is idempotent and never re-writes the amount or the source-currency payload.

## 9. Legacy Memo Compatibility

Legacy memo text may look like:

- `12.34 HKD (FX rate: 7.8)`
- `78 HKD (FX rate: 0.12821)`
- `-45,586.69 HKD (FX rate: 0.12821)`
- `-45,586.69 HKD (FX rate: 0.12821) · FPS`
- `-/+78 HKD (FX rate: 0.12821)`
- `+/-78 HKD (FX rate: 0.12821)`

The main CLI does not migrate this format. It skips those transactions so current conversion logic stays simple and idempotent.

## 10. Deprecated Standalone Scripts

Deprecated scripts are retained only for manual migration, repair, and debugging work.

Preferred path:

- `deprecated/one_off_scripts/migrate_legacy_fx_memos.py`
- `deprecated/one_off_scripts/get_account_delta.py`
- `deprecated/one_off_scripts/fix_double_converted_transactions.py`

Compatibility note:

- these scripts are not part of the supported `ymca` CLI surface
- they are standalone direct-invocation tools, not installed CLI commands
- they are no longer maintained alongside the main runtime
- any deprecated-only helper logic should stay under `deprecated/one_off_scripts/` rather than adding compatibility code to `src/ymca`

### 10.1 Legacy Memo Migration

The migration helper rewrites legacy memo text into the current `[FX]` structure. It copies the legacy `(FX rate: ...)` numeric substring into the new marker without re-rounding, so migrated memos can still show more than three fractional digits if the old text did.

Examples:

- `12.34 HKD (FX rate: 7.8)` becomes `[FX] 12.34 HKD (rate: 7.8 USD/HKD)`
- `-45,586.69 HKD (FX rate: 0.12821) · FPS` becomes `FPS | [FX] -45,586.69 HKD (rate: 0.12821 USD/HKD)`

Behavior:

- dry-run by default
- uses one bulk `update_transactions` call per account during apply runs where possible
- fetches transaction detail before preparing writes
- cannot reliably rewrite transfer transactions with split categories through the YNAB API; those rows require a manual memo edit in the YNAB web UI
- preserves the legacy rate direction already encoded in the old memo

### 10.2 Account Delta Inspection

The account delta helper:

- reads configured account aliases from the config file
- fetches `get_transactions_by_account` per account using a supplied `last_knowledge_of_server`
- prints changed transactions per account
- prints requested and returned server knowledge values

### 10.3 Double Conversion Repair

The repair helper targets transactions previously converted twice by older tooling.

Example broken record:

- amount: `78.52`
- memo: `612.49 HKD (FX rate: 0.12821) · [FX] 4,777.44 HKD (rate: 0.12821 USD/HKD)`

Repaired result:

- amount: `612.49`
- memo: `[FX] 4,777.44 HKD (rate: 0.12821 USD/HKD)` (the existing `[FX]` substring is kept; only the legacy segment is removed)

Behavior:

- dry-run by default
- fixes only transactions whose amount pattern matches a double conversion
- allows a small milliunit tolerance for older cent-rounded data
- uses one bulk `update_transactions` call per account during apply runs

## 11. Quality Gates

Canonical local check flow:

```bash
uv sync --dev
uv run ruff check .
uv run mypy src tests
uv run pytest
```

## 12. Local Currency Tracking

Local currency tracking is an **opt-in**, per-account feature layered on top of the FX conversion pipeline. When enabled, `ymca sync` maintains a running source-currency balance (e.g. HKD for an HKD account) for the tracked account and surfaces it through a dedicated YNAB **sentinel transaction** inside that account.

### 12.1 Why a Sentinel Transaction

The YNAB public REST API (OpenAPI 1.79.0 at time of writing) does not expose an endpoint to rename an existing account: `AccountsApi` only supports `create_account`, `get_accounts`, and `get_account_by_id`. Writing the running balance into the account name is therefore not feasible. YMCA instead maintains a single zero-amount sentinel transaction per tracked account whose memo encodes the running local-currency balance. YNAB users can read the balance by viewing that transaction in the register.

### 12.2 Config Toggle

Each account may set `track_local_balance: true` in the config file. Defaults to `false`. The toggle is rejected by schema validation if the account uses the base currency.

```yaml
accounts:
  hsbc_hkd:
    name: HSBC HK [HKD]
    currency: HKD
    enabled: true
    track_local_balance: true
```

### 12.3 Sentinel Transaction Shape

- **Payee name**: `[YMCA] Tracked Balance` (constant; used as the detection key).
- **Amount**: `0` milliunits.
- **Cleared status**: `reconciled` (keeps it out of the "needs clearing" UI bucket).
- **Flag color**: `green`. Makes the sentinel visually distinct in the YNAB register and is re-applied whenever YMCA writes the sentinel.
- **Date**: the date of the last update in the account's local timezone.
- **Memo** (single-line):

```text
<amount> <CCY> [YMCA-BAL]
```

Example:

```text
1,234.56 HKD [YMCA-BAL]
```

The amount is rounded to two decimal places, with thousands separators, matching the existing `[FX]` memo style. Older compact (`[YMCA-BAL] HKD 1,234.56`) and verbose sentinel memos remain readable and are normalized to the simplified form on the next write.

The sentinel transaction itself is always excluded from FX conversion and from the running-balance computation (detected by exact payee-name match).

### 12.4 Per-Run Algorithm (Delta Mode)

The classifier is driven by a memo-ledger rule. Every FX-converted row carries a bracket that records whether the **current side** has already been counted; transfer rows may additionally record whether only the paired side is counted (`[FX→]` / `[FX←]`). The bracket IS the per-transaction ledger, so the engine needs no local per-transaction storage. For each row in the delta the engine computes two booleans and consults a 2×2:

- `was_counted` — the memo already counts this side (`[FX+]` for both sides, or the matching directional bracket for a transfer side). Legacy `(FX rate: ...)` markers count as `was_counted=False`.
- `should_be_counted` — YNAB currently reports `cleared` or `reconciled` **and** `deleted == false`.

| `was_counted` | `should_be_counted` | Balance | Memo |
|---------------|---------------------|---------|------|
| False | False | — | stay as-is (migrate legacy to the bracket implied by the pair state when touched) |
| False | True  | **add** source amount | flip to the bracket that marks this side counted |
| True  | False | **subtract** same source amount | flip active rows to uncounted. Deleted rows retain their old marker |
| True  | True  | — | — |

Concretely, for every tracked account on a normal (non-rebuild) `ymca sync` run:

1. Fetch the account's delta or bootstrap window (§6) and exclude hidden matched imports (§7.1).
2. **Locate the prior sentinel.** Use the active sentinel in the fetched rows. If a limited fetch omitted it, try the saved transaction ID. Reject a missing, deleted, renamed or wrong-account row. When there is no usable ID, search this account's history from `FULL_HISTORY_SINCE_DATE` with no knowledge filter. Skip that extra request if the original fetch already covered all history. Only the active sentinel from this search contributes to the prior balance. Other rows and the search's checkpoint stay outside the sync.
3. For each returned transaction:
   - **Exclude stale conversion candidates** if the detail request returns 404 or reports deletion (E33). Rows already marked deleted in the delta still follow the reversal rule above.
   - **Sentinel transaction** (payee matches `[YMCA] Tracked Balance`): skip.
   - **Split transaction**: skip (already skipped from the FX path).
   - **Unmarked, not deleted**: goes through the normal FX conversion path. The marker written at convert time is the bracket that matches the current counted state: non-transfers use `[FX+]` when `should_be_counted` is true and `[FX]` otherwise; tracked transfers may instead use `[FX→]` or `[FX←]` when only one side is currently counted. Balance contribution is the YNAB `amount_milliunits` (still in source currency at this point) when `should_be_counted` is true, zero otherwise.
   - **Marked (current or legacy)**: apply the 2×2 above. The memo flip happens as a batched `update_transactions` call right before the sentinel upsert. Exception: if the row is a transfer with split categories and the memo would need to change, YMCA aborts the run and tells the user to edit the memo manually in the YNAB web UI because the API update endpoint does not support that workflow.
4. Run the tolerance check (§12.6). Emit a warning if drift exceeds the threshold; do not block the run.
5. Create a sentinel only if step 2 found none. Update an existing sentinel if its memo or amount needs correction. Applying always saves the ID in `state.yaml`, including when another device created the sentinel and no write was needed.

Because the counted state is recorded in the memo itself, the engine correctly handles every status transition the user can make through the YNAB UI: `uncleared → cleared`, `cleared → uncleared`, `cleared → reconciled` (no double-count), `cleared → deleted`, `cleared → uncleared → cleared` (net zero). For transfer pairs on tracked accounts, partial-clear states stay stable because the shared memo can move between `[FX→]`, `[FX←]`, `[FX+]`, and `[FX]` as each side clears or unclears. There is exactly one class of user action the engine cannot absorb: see §12.8.

### 12.5 Rebuild Mode (`--rebuild-balance`)

`ymca sync --rebuild-balance` switches all selected tracked accounts into full-scan mode:

- Saved `server_knowledge` is not consulted. The run fetches every active transaction in each tracked account since the earliest available date, sending `since_date=FULL_HISTORY_SINCE_DATE` explicitly so YNAB's default 12-month window cannot truncate the scan (§6, edge case E32).
- Each account's running balance is recomputed from scratch:
  - Every non-sentinel, non-deleted, non-split transaction that is `cleared` or `reconciled` **and** carries either the current `[FX]` marker or the legacy `(FX rate: ...)` marker contributes its parsed local-currency amount to the new balance.
  - Unmarked transactions encountered during rebuild are FX-converted by the normal rules; their contribution to the balance follows §12.4.
- If rebuild would need to rewrite the memo on a transfer transaction that also has split categories, the command errors and instructs the user to update that memo manually in the YNAB web UI, then rerun `ymca sync`.
- The sentinel is upserted with the newly computed balance.
- `--rebuild-balance` is mutually exclusive with `--bootstrap-since`.
- `--rebuild-balance` requires at least one tracked account in scope after the `--account` filter; otherwise the command errors out before contacting YNAB.
- After a successful apply, the same checkpoint rules as in §6 apply.

### 12.6 Tolerance Check

For each tracked account, at the end of every sync run, YMCA compares the running balance against YNAB's `cleared_balance` (which is in the base currency):

- Start from the reported `cleared_balance`, then **add this run's pending conversion delta** to get the balance YNAB will report once the run's writes land (see below).
- Determine the **stronger currency**: the base currency when `divide_to_base: true`, the source currency when `divide_to_base: false`.
- Convert both values to the stronger currency.
- If `|tracked − projected cleared_balance| > 0.02` stronger-currency units, print a warning suggesting `ymca sync --rebuild-balance`.

The warning is informational only. The sync run does not fail.

**Why the projection is needed.** `cleared_balance` comes from the account snapshot taken at the start of the run, before any FX write. A row the user entered as *cleared* is therefore still counted there at its source-currency amount, while the tracked balance already counts it as source currency awaiting conversion. Comparing directly would report that row's entire FX spread as drift on every sync that converts a cleared row (edge case E34).

The pending conversion delta is the sum of `converted_amount − source_amount` over this run's prepared FX writes, subject to two rules:

- Only **cleared or reconciled** rows count. Rewriting an uncleared row moves YNAB's `uncleared_balance`, not `cleared_balance`.
- A transfer write lands on both legs with opposite signs, so the paired account absorbs the negated delta whenever its own leg is cleared as well.

Both sides of the comparison are therefore post-run projections, which also makes a dry run's tolerance check agree with the apply run that follows it. The projection covers only rows this run converts; rows YMCA skips (`already-converted`, `split`, `legacy-marker`) never enter it, so the drift they cause — including the hand-edit drift in §12.8 — still surfaces.

### 12.7 Sign Inference Rules

- **Default**: use the sign of the YNAB transaction amount (positive = inflow, negative = outflow). When the YNAB amount is non-zero, its sign **overrides** any sign embedded in the memo. This protects the tracked balance from stale or hand-edited memos where, for example, a transfer outflow ended up stamped with a ``+`` in its FX marker: the YNAB-side sign still drives the contribution.
- **Zero-amount non-transfer**: the YNAB amount is `0`; the memo-embedded local amount still carries a sign. Use the memo sign.
- **Zero-amount transfer**: the memo shows `+/-` literal prefix and the YNAB amount is `0`. Direction is ambiguous. Under `--rebuild-balance` the CLI prompts interactively (`(i)n/(o)ut/(s)kip`). Non-TTY plus `--apply` fails fast; dry-run without a TTY surfaces the ambiguous rows in the summary and skips them. The delta-mode sync never encounters this case for a new transaction (it would be converted uncleared), but if one shows up cleared, it is treated like any other 0-amount row per §12.4 with direction coming from the memo sign.

### 12.8 Known Limitations

The memo-ledger model from §12.4 handles every user-driven **status change** on a tracked row without any local per-transaction storage. Two workflows remain unsupported:

- **Editing a cleared/reconciled transaction that YMCA has already FX-converted.** The memo still carries the old source amount in the counted FX marker (`[FX+]`, `[FX→]`, or `[FX←]`, depending on the current transfer state), so the engine reads the original contribution and the 2×2 stays at `was_counted=True, should_be_counted=True` → no-op. Meanwhile YNAB's `cleared_balance` reflects the new amount. Drift appears in the next run's tolerance check.

  Three sub-scenarios, all drift equally:
  1. **Amount-only edit** (memo untouched): YMCA sees the unchanged `[FX+]` marker and no-ops. Tracked balance stays at the old memo amount; YNAB reports the new amount.
  2. **Amount edit + memo wipe** (user clears the FX marker): the next sync sees an unmarked cleared row, re-FX-converts it, AND adds its **base-currency** amount into the tracked balance as if it were a source-currency amount. Double-counts plus silently rewrites the YNAB amount.
  3. **Amount edit + selective memo edit**: every hand-edit either keeps the `[FX+]` marker (no-op → drift) or flips it back to `[FX]` (double-count on the next sync).

When a cleared row needs to change, delete the old transaction in YNAB and enter a fresh one. The next delta subtracts the old contribution once. The deleted memo cannot be changed. The new entry adds its contribution and receives a fresh `[FX+]` marker.

- **Rewriting the memo on a transfer transaction with split categories.** YMCA can still read an existing FX marker on that row, but if delta/rebuild tracking would need to flip the marker bracket, the YNAB API cannot reliably save the update. In that case the run aborts before writing anything and prints the exact memo text that should be entered manually in the YNAB web UI. After saving that memo in the web UI, rerun `ymca sync`.

**Recovery from drift**: run `ymca sync --rebuild-balance --apply`. Rebuild re-derives the balance from every active FX-marked cleared row in the account and re-normalizes every marker bracket to match its current cleared/reconciled state. Drift from hand-edits reappears only if the user continues editing FX-marked rows after the rebuild.

### 12.9 Interaction With Existing Skip Rules

The top-level skip rules from §7.2 still apply to the FX conversion step:

- Sentinel transactions are skipped for FX conversion (they already have a special memo shape).
- Split transactions are still skipped; their local-currency amount does not contribute to the tracked balance.
- Already-marked transactions (current `[FX]` / `[FX+]` / `[FX→]` / `[FX←]` or legacy) still skip FX conversion but are inspected by the balance algorithm as described in §12.4 and §12.5. For split transfer parents, that inspection is read-only unless the memo already matches the desired state; any required memo rewrite is rejected per §12.8.
