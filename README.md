# YMCA

`ymca` is a small CLI for converting foreign-currency YNAB transactions into a configured base currency while keeping the original foreign amount in a structured memo marker.

It is designed for a local, privacy-friendly workflow:

- YNAB API keys never need to live in tracked source.
- YNAB UUIDs and sync state live in a local state file, not in your config.
- Normal runs use YNAB delta sync via `last_knowledge_of_server`.
- Core conversion logic is kept separate from the CLI so the project can later grow into a small web app.

## What It Does

- Discovers visible YNAB budgets and open accounts.
- Converts enabled foreign-currency accounts into the configured base currency.
- Rounds the uploaded base-currency amount to the nearest cent so YNAB's displayed account balance equals the sum of stored transaction amounts.
- Appends a deterministic FX memo marker like `[FX] -123.45 HKD (rate: 7.8 HKD/USD)` (the `rate:` value is rounded to three decimal places for the memo; conversion still uses your full configured rate).
- Previews changes and asks for confirmation in a terminal. Use `--apply` to skip confirmation.
- Stores YNAB `server_knowledge` locally after successful apply runs.
- Optionally maintains a running **source-currency balance** per account on a dedicated sentinel transaction, so you can see at a glance that your HKD-denominated account is sitting at `1,234.56 HKD [YMCA-BAL]` even though YNAB only shows the USD-converted figure.

## Install

Install `uv` first. On macOS, Homebrew is the simplest option:

```bash
brew install uv
```

Then sync the project:

```bash
uv sync --dev
```

## First-Time Setup

1. Create a config file:

```bash
uv run ymca config init
```

2. Edit the generated config at `~/.config/ymca/config.yaml`, or use `ymca config init --path ...` and `ymca config check --path ...` for a different config file. For runtime commands, use `YMCA_CONFIG_PATH` if you want YMCA to read that non-default file.

3. Provide your YNAB API key in one of these ways:

- Set `YNAB_API_KEY`
- Point `secrets.api_key_file` at a local file that contains only the token
- Let YMCA prompt you for the token when needed

4. Validate the config and YNAB access:

```bash
uv run ymca config check
```

5. Discover the exact YNAB budget and account names you should put into the config:

```bash
uv run ymca discover
```

6. Preview the sync and review the proposed changes.

```bash
uv run ymca sync
```

7. Enter `y` to apply the preview in the same run. Press Enter to leave it as a dry run.

## Config File

Default config path:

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
  hsbc_hk_hkd:
    name: HSBC HK HKD
    currency: HKD
    enabled: true
    track_local_balance: true  # optional; opts this account in to local currency tracking
  hsbc_uk_gbp:
    name: HSBC UK GBP
    currency: GBP
    enabled: true

fx_rates:
  HKD:
    rate: "7.8"
    divide_to_base: true
  GBP:
    rate: "1.35"
    divide_to_base: false
```

Rules:

- In the YAML, `plan` refers to the YNAB budget.
- `plan.name` must exactly match the YNAB budget name.
- Each account `name` must exactly match the YNAB account name.
- Account aliases are your local labels; they do not need to match YNAB.
- `rate` must be greater than `1`.
- `divide_to_base: true` means `base = source / rate`, for example `7.8 HKD/USD`.
- `divide_to_base: false` means `base = source * rate`, for example `1.35 USD/GBP`.
- Only enabled foreign-currency accounts are converted.
- `track_local_balance` defaults to `false`. It may be set to `true` on any non-base-currency account; setting it on a base-currency account is rejected by `config check`.

## Runtime Paths And Environment Variables

YMCA has two different path behaviors, which is the main thing to keep in mind when you use a non-default config or state file.

`ymca config init --path ...` and `ymca config check --path ...` operate on the specific file path you give them.

`ymca discover` and `ymca sync` do not take a config `--path` flag. They use the runtime path resolution below:

- `YMCA_CONFIG_PATH`, if set
- otherwise `~/.config/ymca/config.yaml`

State uses:

- `YMCA_STATE_PATH`, if set
- otherwise `~/.local/state/ymca/state.yaml`

Secrets use:

- `YNAB_API_KEY`, if set
- otherwise `secrets.api_key_file` from the config
- otherwise an interactive prompt

Examples:

```bash
YMCA_CONFIG_PATH=~/work/ymca/config.yaml uv run ymca discover
YMCA_CONFIG_PATH=~/work/ymca/config.yaml YMCA_STATE_PATH=~/work/ymca/state.yaml uv run ymca sync --apply
uv run ymca config check --path ~/work/ymca/config.yaml
```

## Everyday Commands

Discover budgets and accounts:

```bash
uv run ymca discover
```

This lists visible YNAB budgets and open accounts only. Closed and deleted accounts are hidden.

Check config and credentials:

```bash
uv run ymca config check
```

Preview sync and choose whether to apply it.

```bash
uv run ymca sync
```

Confirmation reuses the preview. Only the writes and the usual post-write refresh remain. Redirecting input or output keeps the default run dry.

Apply immediately without the confirmation prompt.

```bash
uv run ymca sync --apply
```

Limit the sync to one or more configured account aliases:

```bash
uv run ymca sync --account hsbc_hk_hkd --account hsbc_uk_gbp
```

Bootstrap from a specific date:

```bash
uv run ymca sync --bootstrap-since 2025-01-01
```

The date overrides saved sync checkpoints for this run.

Rebuild the local-currency sentinel for every tracked account in scope:

```bash
uv run ymca sync --rebuild-balance --apply
```

Use this when the tolerance check at the end of a normal run warned about drift, or after you've made manual edits to cleared transactions. `--rebuild-balance` is mutually exclusive with `--bootstrap-since`; see the next section for what it does.

## Sync And State

Default state path:

```text
~/.local/state/ymca/state.yaml
```

State stores:

- resolved YNAB budget and account IDs
- a shared `server_knowledge` checkpoint and any `account_server_knowledge` overrides by account alias
- each tracked account's sentinel transaction ID in `sentinel_ids`

Applying a sync for a subset of enabled accounts advances only those accounts' checkpoints. The next full sync picks up changes in the other accounts and avoids processing deletions twice. If any accounts need an initial date, YMCA asks once unless you supply `--bootstrap-since`.

Confirming a preview and using `--apply` both save sync state. A dry run records only API usage.

## Conversion Behavior

- Conversion uses YNAB milliunits and rounds the uploaded base-currency amount to the nearest **cent** (10 milliunits) so YNAB's displayed account balance equals the sum of stored transaction amounts.
- Example: `12340` means `12.34`. With `7.8 HKD/USD`, YMCA uploads `1580` (the nearest cent), not `1582` (the nearest milliunit). The memo still records the source amount `12.34 HKD` at full precision.
- The current FX marker format is `[FX] -123.45 HKD (rate: 7.8 HKD/USD)`.
- The `rate:` in that marker is shown with up to three decimal places (half up), then trailing fractional zeros are dropped when possible; uploads still use the full-precision rate from config.
- Existing memos keep their text and get the FX marker appended at the end.
- Transfers are converted too, and transfer markers use a literal `+/-` amount prefix.
- Split transactions are skipped by the main converter.
- Transactions that already contain either the current FX marker or the old legacy FX marker are skipped.

## Local Currency Tracking

Opt-in, per-account. Adds `track_local_balance: true` to a foreign-currency account, and `ymca sync` will additionally maintain a running **source-currency** balance (HKD, GBP, etc.) for that account on a dedicated sentinel transaction inside the account.

Why a sentinel transaction? The YNAB public API does not expose an "update account name" endpoint, so we can't rewrite `HSBC HK [HKD]` to `HSBC HK [HKD 1,234.56]` the way you might expect. Instead YMCA creates one zero-amount sentinel transaction per tracked account with:

- Payee: `[YMCA] Tracked Balance`
- Cleared status: `reconciled` (to keep it out of the "needs clearing" bucket in the YNAB UI)
- The green flag makes the sentinel easy to spot in the register. YMCA sets it whenever it writes the sentinel.
- Amount: `0` (so it doesn't affect YNAB's cleared balance)
- Memo: `1,234.56 HKD [YMCA-BAL]`

Open the sentinel in the YNAB register to see the current source-currency balance. YMCA still reads older verbose memos and normalizes them on the next write.

If another device created the sentinel, YMCA looks for it in that account's history before creating one. Applying the sync saves the ID even when the balance is unchanged, so later runs can look it up directly.

Per-run behavior (delta mode, i.e. every normal `ymca sync`):

The FX marker carries a **counted bit** that doubles as a per-transaction ledger, so no local per-transaction database is needed:

- `[FX]`  — converted but NOT counted toward the tracked balance (uncleared rows, or rows in accounts without tracking).
- `[FX+]` — converted AND counted.

On every delta run the engine checks `was_counted` (derived from the bracket) against `should_be_counted` (derived from the current cleared/deleted state) and acts on the 2×2:

| `was_counted` | `should_be_counted` | Action |
|---------------|---------------------|--------|
| False | False | No-op. |
| False | True  | **Add** source amount, flip marker to `[FX+]`. |
| True  | False | **Subtract** source amount. Flip to `[FX]` if the row is still active. |
| True  | True  | No-op (prevents the `cleared → reconciled` double-count). |

In practice this handles every ordinary YNAB operation on a tracked row: `uncleared → cleared/reconciled`, `cleared → reconciled`, `cleared → uncleared`, `cleared → deleted`, even flip-flops like `cleared → uncleared → cleared` (net zero). Legacy `(FX rate: ...)` memos get migrated to the new form on first touch.

**Transfer transactions (known rough edge):** In YNAB, both legs of a transfer share the same memo, including the `[FX]` / `[FX+]` counted bit. YMCA tracks balance **per account**, but the ledger marker lives on **one** shared string. If the two sides are not cleared, deleted, or otherwise “in or out of the balance” in lockstep—typical when one leg clears before the other, or you delete one side while the other still shows an old marker—the shared memo can imply a counted state that does not match what that account’s balance should be. When that happens the sentinel can drift; use `ymca sync --rebuild-balance --apply` to recompute from all cleared rows. In practice, keep transfer legs aligned (same cleared state when possible) or run a rebuild after edits that leave the two sides out of sync.

Known limitation — editing a cleared, already-FX-converted row is **not** supported. The memo still holds the original source amount, so YMCA can't tell the amount changed. Three sub-scenarios all drift:

1. Amount-only edit → no-op, drift equal to the amount delta.
2. Amount edit + memo wipe → double-counts AND silently rewrites the YNAB amount on the next sync.
3. Amount edit + selective memo edit → double-counts or drifts depending on which edit you make.

**Always delete-and-re-enter** when a cleared transaction needs to change. The delete path subtracts the old contribution; the fresh entry adds the new one. Net effect: `−old + new` with no drift.

The tolerance check at the end of each run warns when the tracked balance drifts beyond `0.02` of the stronger currency versus YNAB's `cleared_balance`. Recovery is `ymca sync --rebuild-balance`.

Because YNAB reports `cleared_balance` from before the run's writes, a row you entered as *cleared* is still counted there at its foreign-currency amount. The check therefore compares against the balance the run's own conversions will produce, so entering a cleared 78 HKD row in an account holding 780 HKD no longer reports the FX spread as drift.

Rebuild mode (`ymca sync --rebuild-balance`):

- Ignores saved `server_knowledge`; fetches every active transaction in each tracked account in scope.
- Parses the FX marker (both the current `[FX] ...` form and the legacy `(FX rate: ...)` form) on every cleared/reconciled non-deleted non-sentinel row and sums the source-currency amounts to recompute the balance from scratch.
- Prompts interactively for any 0-amount transfer whose direction cannot be inferred from the YNAB amount (`(i)n / (o)ut / (s)kip`). Non-interactive contexts with `--apply` fail fast.

The rebuild respects `--account ALIAS` so you can recover a single account without rescanning the others. It is mutually exclusive with `--bootstrap-since`.

## Deprecated Standalone Scripts

These are frozen manual repair and investigation scripts. They are not part of the supported YMCA CLI surface, are no longer maintained, and should not drive `src/ymca` design.

They are invoked directly by file path and intentionally keep their own helper code under `deprecated/one_off_scripts/` so the main runtime stays decoupled from them.

Invoke them directly:

```bash
uv run python deprecated/one_off_scripts/get_account_delta.py --last-server-knowledge 123
uv run python deprecated/one_off_scripts/migrate_legacy_fx_memos.py
uv run python deprecated/one_off_scripts/migrate_legacy_fx_memos.py --apply
uv run python deprecated/one_off_scripts/fix_double_converted_transactions.py
uv run python deprecated/one_off_scripts/fix_double_converted_transactions.py --apply
```

## Local Checks

```bash
uv sync --dev
uv run ruff check .
uv run mypy src tests
uv run pytest
```
