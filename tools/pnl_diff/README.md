# Compare realized PnL locally

Use this developer tool for [#12356](https://github.com/rotki/rotki/issues/12356) and
for later accounting regressions. It measures differences between implementations.
Either result can be incomplete or incorrect. A match only establishes agreement on
the available inputs.

## Capture a tax year

Capture on a revision with both accountants that supports your database schema.
[2041399f63](https://github.com/rotki/rotki/commit/2041399f631bfe058f1c2528758a1106fc66c4ed)
is the dual-engine revision used to verify the cutover. Run the command from that
checkout's root and choose a new private directory outside it. For a standard rotki profile the
tool finds `global/global.db` beside `users/`. Pass `--global-db` explicitly when
the files are laid out differently. Use the global database from the same installation.

```sh
RUN="$HOME/private/rotki-pnl-2025"
uv run python -m tools.pnl_diff run \
  --db "$ROTKI_DATA/users/$ROTKI_USER/rotkehlchen.db" \
  --year 2025 --timezone Europe/Madrid --out "$RUN" --check-replay
```

The password prompt hides input. For a password manager, pipe one line to
`--password-stdin`. Never put the password on the command line.

- `--year` uses UTC by default. Alternatively pass `--from-ts` and `--to-ts` as
  inclusive Unix seconds. Both sides include the last millisecond of the ending
  second. The report notes any rows the original legacy time filter could omit.
- The profile supplies the currency, method, ignored assets and actions, rules and
  accounting settings. To isolate a policy change, make a separate capture with
  `--method fifo`, `lifo`, `hifo` or `acb`.
- `--tolerance` is an absolute amount in the profile's profit currency, default
  `0`. Values exactly at the threshold pass. `--limit` controls how many groups
  print, default 10. JSON retains every difference.
- `--check-replay` also processes a separate copy incrementally, marking the last
  event through the report end stale. It finishes pending work and seeds missing
  materializations first, so an older pending edit cannot widen the replay window.
  Small histories may have no earlier checkpoint. Check `checkpoint.json` for
  `details.seeded` and `details.replay_from_ms`. The latest candidate at that
  boundary is `details.checkpoint_available`. The timestamp the incremental pass
  actually restored is `details.checkpoint_used`. Both are Unix milliseconds.
  A transfer can force the engine to step back to an earlier checkpoint or to
  proceed without one (`null`). The summary reports which path ran. Equal results
  without a restore do not exercise checkpoint recovery. Older runs without
  `checkpoint_used` only record availability.

**Keep the entire run private.** It contains an encrypted copy of the user database,
a global database, plaintext financial data, group identifiers, prices and possibly
logs. Terminal output is sensitive too. The tool requests owner-only permissions on
Unix. Use a private disk with room for both snapshots, a working copy, transient
reports and JSON. Delete the run when the review is complete. Never upload captures
to GitHub or CI.

The original profile can be open. The CLI uses read-only connections and
`VACUUM INTO` to include committed WAL pages. A commit detected during capture
aborts the run. Pause syncing and retry. Each worker gets its own disposable clone.
Schema upgrades, generated profit events, settings overrides and accounting writes
stay on those clones. When the user schema needs an upgrade, allow room for an
additional encrypted copy named `review.db` in each affected run.

The time range filters reported PnL. Historical processing can read the entire
profile. A later bad event can therefore block a report for an earlier year.

## Replay a change

Return to the candidate revision. After the cutover, `replay` and `review` use the
saved legacy results. Only the history engine runs on this revision.

```sh
uv run python -m tools.pnl_diff replay --run "$RUN" --label candidate --check-replay
uv run python -m tools.pnl_diff replay --run "$RUN" --label fix --against candidate
```

Each label creates a new subdirectory. Replay verifies the original snapshots,
price ledger and reports against their recorded digests. It reuses the captured
period and method. The tolerance can be overridden and is applied to both the
previous and current comparisons. By default the reference is the history result
from capture. `--against` selects a reviewed replay of the same capture. It also
reuses that replay's additional price requests.
User and global schema versions are recorded for context. Changes to accounting
settings, rules, asset data version or other compared inputs still make a replay
inconclusive.

## Decide which result is supported

Start with a difference, then reconstruct the amount from the transaction legs,
the applicable rules and the price evidence. A change toward the old number can
reintroduce a legacy bug. Both engines can also agree on a bad input.

```sh
uv run python -m tools.pnl_diff review --run "$RUN/candidate" --change new
uv run python -m tools.pnl_diff review --run "$RUN" --unreviewed --kind trade/spend
uv run python -m tools.pnl_diff review --run "$RUN" --legacy-price-failures --limit 20
uv run python -m tools.pnl_diff review --run "$RUN" --provisional --limit 20
uv run python -m tools.pnl_diff review --run "$RUN" --case 1
uv run python -m tools.pnl_diff review --run "$RUN" --case 1 --record
uv run python -m tools.pnl_diff review --run "$RUN/candidate" --check
```

Listing shows the group numbers from that run's legacy versus history comparison.
Filter by `--asset`, `--counterparty`, `--kind`, `--change` or `--unreviewed`.
Numbers stay fixed when filtering but can change between runs. For a selected case,
the tool opens the encrypted source data read-only. When an upgrade ran, it uses
the copy taken after migration and before profit processing, so migrated settlements
and locations match the report. It shows the original legs, earlier transactions,
recorded quotes, event overrides, accounting contributions, generated profit
changes and relevant gaps. It lists related rules for every leg in the original
group, including the other side of a redemption and rewards with no realized row.
Compare the outgoing leg's treatment and cost flags as well as taxability.
A related rule does not establish that the engine paired two legs. Protocol
callbacks can apply their own logic. Older reports show `treatment=not recorded`
when they saved only taxability. Earlier rows provide context and do not establish
which acquisition lots were used. Increase `--prior` or supply `--context-asset ETH`
when investigating inherited ETC basis. A recorded quote can come from either
worker. The legacy report can also use prices implied by a swap.

Use `--legacy-price-failures` to find missing quotes that interrupted legacy
processing, even when a trade broke even or the first difference appears later.
Each line identifies the starting event of a group dispatch. It shows whether
that call produced no rows or stopped after writing some rows. The missing
quote may belong to a different leg, such as a fee. Filter by `--asset` to match
the starting asset or either side of the quote. Earlier events can change opening
inventory and are marked separately. The same quote can affect several groups.
This list leaves coverage counts, totals and exit codes unchanged. Replays use
the original capture's legacy report. Older captures lack this diagnostic.

Use `--provisional` to find numeric history results that depend on an unpriced
receipt, even when both engines agree. Filter by `--asset` if needed. Each link
shows the disposal, amount consumed in the disposed asset and original receipt.
For FIFO, LIFO and HIFO, this follows direct lot IDs through transfers and across
the start of the report. It requires a zero-cost receipt with an open missing-price
issue. A known zero price or absent acquisition alone does not qualify.

For mixed validator and delegation withdrawals, only the reward creates a new
lot at the withdrawal price. If uncovered principal and reward share a lot ID,
the stored spend cannot distinguish their quantities. The review lists those
spends separately as ambiguous. Each `details.ambiguous_provisional_disposals`
row contains the disposal ID, asset identifier and receipt ID. It omits the
unverifiable quantity.

The standalone list checks the digest of `history.json` in the capture or replay
manifest. It needs no database snapshots or password. A failed worker, saved
processing failures or a changed report makes the review inconclusive (exit 2).
Keep the original snapshots for replay and the other review modes.

The coverage count is per disposal. Each row of `details.provisional_disposals`
in `history.json` or `checkpoint.json` contains the disposal event ID, disposed
asset identifier, receipt event ID and quantity. A disposal can have multiple
links. The trace leaves all amounts unchanged. It does not cover indirect swap
pricing dependencies or average-cost pools. ACB spreads the missing basis over
the pool and an individual lot quantity would be misleading. Replay older FIFO,
LIFO or HIFO captures to populate the trace.

With `--record`, enter the **independently expected** taxable and tax-free amounts
for this asset in this group, in the profit currency, then explain the calculation.
Enter `?` for the first amount if the evidence is insufficient and explain why.
Private decisions are appended to `expectations.jsonl` in the capture directory.
The latest entry for the same asset, location and group wins. Decisions are bound
to the captured files. Only counts go into future summaries.

For example, consider 1,000 DAI deposited and 1,050 DAI withdrawn with automatic
profit recognition enabled and a recorded 1 USD price. The withdrawal contributes
50 USD. Selling the 1,050 DAI for 1,155 USD then contributes 105 USD. A calculation
putting all 155 USD on the sale agrees over the entire history, but can move 50 USD
to the wrong year. Review the withdrawal and sale separately.

`review --check` compares each side with the saved expectations, even when both
sides agree or a group has disappeared. Its exit code covers **reviewed history
groups only**. It returns 0 when they all match, 1 for mismatches or missing
nonzero contributions, and 2 when inconclusive or undecided. An unpriced event
and an absent zero-value group cannot establish a match. The wider run can still
have coverage gaps or unreviewed differences. Future replays save `reviewed.json`
and flag a history mismatch even if the two implementations now agree.

## Read the results

For `run` and `replay`, use the following exit codes.

| Exit | Meaning |
| --- | --- |
| 0 | Within tolerance with no detected gaps |
| 1 | A monetary difference or a mismatch with an independent expectation exceeds tolerance, possibly alongside gaps |
| 2 | Failed, stale, truncated or incompatible calculation, invalid input, or incomplete coverage with no monetary difference |

A failed calculation takes precedence. A successful fix can still return 1 because
the history result changed compared with its previous revision. Inspect the
individual comparisons.

- `legacy_vs_history.json` compares the original report with the current history
  query. On replay each group is marked `new`, `unchanged`, `changed` or `now_matches`
  relative to the selected history reference. The last label only means the
  discrepancy has disappeared. Correctness requires independent evidence.
- `baseline_vs_history.json` on replay compares the two history results directly.
  `history_vs_checkpoint.json` compares clean and incremental processing when requested.
- JSON amounts are decimal strings. Long numbers print with ten significant digits
  in the terminal. Deltas are **after minus before**. Portfolio, asset,
  group and identifiable source event differences are checked independently for
  taxable, tax-free and combined PnL. An asterisk marks monetary differences.
  For example, 50 in additional reward income and 50 less on a sale still flag two
  groups when both portfolio totals equal 155.
- Groups use asset identifier, location and source group. A swap or a protocol
  callback can produce several rows. Source event IDs are compared only where
  attribution is possible. If a generated profit split changes the participating
  event IDs, the group amount captures both principal and income. Inspect
  `changed_profit_groups` for these splits. `one_sided_groups` also lists groups with no monetary
  impact. An empty side, an unpriced entry (`pnl: null`) and a priced zero differ.
  Aggregate amounts sum the priced contributions. Start with `first_difference_index`,
  which points into the ranked `groups` array by asset, event kind and counterparty.
- `coverage` reports gaps separately from `different`. Price requests, unpriced
  events, skipped rules and open issues measure different things. Review missing
  acquisitions and issues before the period as well. A stopped balance or missing
  input can affect a later sale. A period with no input events is flagged.
  Non-taxable acquisitions still contribute to inventory. A missing quote for
  one can affect future basis without counting as an unpriced realized event.
  LP gaps are compared only when both passes ran LP profit processing.
- `legacy.json`, `history.json` and optional `checkpoint.json` contain the rows,
  totals, settings and diagnostics, including missing margin legs and changed
  profit groups. `manifest.json` identifies the revisions, inputs and files.
  A worker crash leaves `failure.json` with each failed stage, status and private
  log name. A legacy crash still allows the independent history run. If a requested
  worker crashes, including the checkpoint worker, the run has no usable manifest.
  A missing report is never treated as a zero result.

## What is held constant

Both engines start from the persisted history, including earlier events for basis.
Legacy uses the report accountant with full history and protocol callbacks. It runs
before any new balance processing on an independent copy. History rebuilds balances
and cost basis, runs applicable liquidity pool profit processing and calls
`query_realized_pnl` grouped by asset. Legacy contributions reconcile by accounting
type, matching the order used in the report. If the history query and event
export sum the same rows in different orders, the tool checks the stored decimals
again at higher precision. This never changes the reported values or the comparison
tolerance. The tool skips account sync, decoding and external
price requests. Profit events already present at capture remain in the input.

`prices.json` freezes hits and misses by asset, profit currency and second. For
new requests the worker uses the same global snapshot, including manual prices
and cached special assets. It looks up point-in-time quotes within one hour
and daily quotes at UTC midnight. Fiat rates, including the conversion of a
cached USD quote, use the event's UTC day. A live report might obtain more prices.
Start a fresh capture to reassess misses after a price cache or lookup change.
If coverage is poor, populate the profile normally and make a new capture.

## Record the verification

For the cutover, each of the three developers, including Lefteris, should review at
least one full tax year from their own profile. Review `summary.md` before copying
its counts and revisions into the PR description. Replace the pending section with
an explanation for each material difference and loss of coverage. Record deliberate
changes and old-engine defects, link fixes or follow-ups for regressions, and flag
anything unresolved. Reproduce defects with synthetic events before adding tests.
Keep personal data out of descriptions and fixtures.

Run the developer tool tests with

```sh
uv run pytest -q \
  rotkehlchen/tests/unit/test_pnl_diff.py rotkehlchen/tests/unit/test_pnl_diff_cli.py
```
