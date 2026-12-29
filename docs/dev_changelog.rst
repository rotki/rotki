===================
Developer Changelog
===================

This changelog documents API changes, schema modifications, and other developer-relevant changes that may affect integrations with rotki.

Unreleased
==========

NFT metadata retries
--------------------

``GET /api/1/nfts`` and ``GET /api/1/nfts/balances`` now include ``metadata_status`` on each NFT.
Neither endpoint bypasses metadata backoff with ``ignore_cache=true``.
Missing metadata and metadata that failed three consecutive times require an explicit
``POST /api/1/nfts/metadata`` with the gallery identifier in ``identifier``.

Event-based net value
---------------------

After liquidation, ``POST /api/1/balances/historical/current`` now returns HTTP 200
with ``entries: []`` and ``has_history: true``. An account without processed history
still returns HTTP 404 when no processing is pending.

``POST /api/1/balances/historical/netvalue`` now includes the entire final second
and returns ``liability_assets``, ``processing_stops`` and ``stale``. Set
``changes_only: true`` to receive daily changes in absolute balances, with
explicit zeros when holdings close. This mode excludes spam and collectible
NFTs and preserves liquidity positions. Full balance maps remain the default.
When present, ``debts`` contains outstanding principal from loans without debt tokens.
Subtract it independently of the debt tokens in ``liability_assets``. The two
balance series share timestamps and use the same full or changes-only format.
The debt token classifier now covers Aave V2 and bridged Spark assets such as USDC.e.

Daily cached prices
-------------------

``POST /api/1/assets/prices/historical`` accepts ``same_day: true`` with
``only_cache_period`` to keep prices within each requested UTC day. This mode
resolves special prices from cached components, including inverse fiat rates
for crypto valuations, and omits unknown source assets.
``POST /api/1/balances/historical/asset/prices`` accepts the same flag for
cache-only reads and backfills, including conversions and underlying assets.
With a daily interval it preserves the requested end time. Uniswap V2, Uniswap
V3 and Slipstream use the closing block up to that cutoff, with prices keyed by
UTC midnight. Both endpoints reuse cached position amounts for daily prices.

Solana transaction refetches
----------------------------

A refetch for one Solana wallet now returns ``needs_decoding: true`` when it adds
no new signatures but transactions for the wallet or its token accounts still
need decoding in the requested interval. This also covers cached transactions
discovered outside that interval when Solana pagination has no boundary.

Bulk refetches count Solana transactions saved before a failure and list
affected wallets under ``incomplete_addresses.solana`` in the response.

EVM RPC timeout recovery
------------------------

EVM RPC nodes that time out now appear in ``cooling_down_nodes`` in periodic data.
The node list reports ``last_error_kind`` as ``timeout``. Rotki keeps existing connections
and retries the node on subsequent queries after a 30-second cooldown. Consecutive
timeouts increase the cooldown up to five minutes. A successful query resets it.

Kraken credential validation
----------------------------

``PUT`` and ``PATCH /api/1/exchanges`` return HTTP 409 with cause ``invalid_input``
for empty or malformed base64 secrets for Kraken or Kraken Futures. Omit
credentials that should remain unchanged. A rejected edit leaves both the
active connection and its saved settings unchanged.

Optional capital gains by holding period
----------------------------------------

Added ``holding_period_enabled`` (off by default), ``holding_period_length`` and
``holding_period_unit`` to user settings. With the tax-free period disabled, users
can split gains by acquisition date. The PnL summary adds ``breakdowns.by_holding_period``
and the cost basis endpoint labels disposal lots. The corresponding CSV exports include
the split only when enabled. Changing the threshold leaves existing cost basis intact.

Matched bridge transfers of equivalent assets now carry the original acquisition
dates and cost basis even when the split is off. Existing profiles recalculate from
the first affected event. A transfer receipt without a known acquisition date is
reported as ``unclassified`` when the split is on.

Realized PnL spending
---------------------

Added ``spending`` to ``POST /api/1/history/events/pnl/summary``. Reports can now show
asset quantities and historical values for filtered spends and fees separately from
realized PnL. The ``priced`` and ``unpriced`` counts describe price coverage. Repayment
quantities reflect the expense portion of the payment. Spending includes capitalized
fiat and crypto swap fees at their value before fee adjustments.

Realized PnL queries, summaries and exports require nonnegative validator indices that
fit a signed 64-bit integer. They reject validator filters combined with
transaction references, addresses or protocols other than ETH2. Data Issues accepts
``pnl_event_filters`` with ``pnl_report_scope=true`` to trace issues for a filtered report.

Lending balance reconciliation
------------------------------

Wallet reconciliation checks and current balance mismatch payloads can include
``accrued_interest`` for Aave v3 and Spark Lend. The difference excludes this interest.
The bucket field ``accrues_interest`` identifies these positions even before a check is saved.
The wallet observation stores the reserve index from the balance query. Checks store the
adjustment separately from the historical balance.

EVM explorer CSV imports
------------------------

Added ``POST /api/1/import/evm`` for one tracked ``address``, an ``evm_chain`` and repeated
multipart ``files``. The result separates per-file row counts from parent lookups and
reports failed, pending and protected transaction hashes. The ``evm_csv_import`` progress
update reports the fetching and decoding phases. If the selected account is no longer
tracked, the error message omits its address so it can be shown in privacy mode.

When new EVM payments arrive, rotki preserves events with event-specific accounting
rules and lists their transactions in ``protected_hashes`` on CSV import. It rejects a
trace correction that would delete those events as part of removing a delegate call.

Imported internal transactions use the existing ``evm_internal_transactions`` table with
``InternalTxSource.CSV`` (4). Negative trace IDs distinguish individual imported rows
within a parent. Transaction diagnostics expose the source and report a null ``trace_id``
for CSV rows. An import leaves the parent trace and account history range incomplete.

Price validation
----------------

Current and historical price writes return HTTP 400 for non-finite prices,
including ``Infinity``, ``-Infinity`` and ``NaN``. Zero remains valid.

Annual close revisions
----------------------

Annual close requires a per-profile opt-in. Login and ``GET /api/1/settings`` return ``annual_close_enabled``, which
defaults to false even for profiles with saved revisions. Enable it with
``PUT /api/1/settings`` and ``{"settings":{"annual_close_enabled":true}}``.
When the setting is off, annual endpoints return HTTP 404 after authentication
and before input validation. Disabling preserves all revisions for later access
and leaves daily PnL and accounting caches unchanged. Disabling the setting
invalidates pending calculations and approvals that have yet to acquire the
database writer, even after re-enabling. It also revokes unread annual task
results. The owner's next poll of a completed task returns HTTP 200 with
``status_code: 404`` and ``Annual close is disabled``, withholding both report
data and original errors.
Partial settings updates also preserve an omitted ``address_name_priority``.

Authenticated clients can calculate a UTC year in EUR with
``PUT /api/1/annual-close``, optionally as a task. Each calculation
creates a revision with its own opening, mappings, prices, classification rules,
overrides, invoice settlements, adjustments and memo. As in cost basis replay,
same-chain EVM transaction groups with matching timestamps use the verified
block order when available. Verified EigenPod withdrawals and queued claims use the
same ownership checks as historical balances. Changes to the journal, including
its order, require a fresh draft.

Annual close history version 8 requires recalculation of older drafts.
Saved reports remain readable. Refresh payment previews and reconfirm receipts
when notes, classification or payer evidence changes. Revision comparisons
and exports include closing quote sources and transit arrival changes.
Mapped opening rows retain their native identifiers in both CSV formats.
Approval reuses verified ancestor metadata only while the database is unchanged.
Saved CSV schedules now reject
unknown columns. Pooled exports identify pooled quantities explicitly.
Non-unit vault activity needs opening shares for existing principal.
Derived yield participates in duplicate adjustment checks. Disposal prices
use the same received consideration as proceeds, retaining observed quotes
in the source. Comparisons flag changes in evidence even when totals agree.
Recalculate older linked approvals or provide a reconciled replacement
opening. Refunds require review. Split credits and manual adjustments are
checked for duplicate postings, including under pooled custody. Mirrored
pre-split Bitcoin payments count once. Redemptions use the principal of
the specific receipt token. A Kusama block on one network cannot span
multiple linked years. Excluded validator consolidations need no opening
principal. Exported asset names retain their original spelling on reimport.

For same-pool swaps, ``same_pool_swap=carry`` retains the basis and defers PnL
by default. With ``market``, the difference between the receipt value and the
outgoing basis is realized on the swap. Aave gateway movements use the same
reserve identity as daily cost basis. Duplicate checks include principal, yield,
mapped interest and delayed split credits. The split plan is part of the approval
digest. Keep ``deferred_for=BSV`` rows when reopening a 2017 schedule with ignored
BCH. A pair of empty exported schedules can replace an opening with zero inventory.
Kusama extrinsic indexes participate in review and the same transaction cannot
supply different legs to separate years.

Partial invoice receipts accept a positive ``allocated_eur``. Omission uses
the full booked value. Each invoice must have consistent details across linked
years and the sum of incoming allocations cannot exceed its booked value.
The settlement difference uses the allocated amount. Bank notes are omitted
from both journal export layouts.

Clients can combine ``prices_csv`` with individual quotes, opt into bounded
CSV opening differences with ``allow_opening_rounding`` and select counterparties
in ``principal_protocols`` for supported paired and direct deposits and redemptions.
Use ``pool_custody`` to group equivalent assets within each account and protocol.
Bulk decisions use ``overrides_csv``. Corrections support transfers, explicitly paired
trades and same-second anchors. Journal entries expose applicable review actions.
Cancelling an annual close task rolls back its draft. Once the commit starts,
task cancellation returns HTTP 409 and clients can continue polling.

``overrides`` and ``overrides_csv`` accept ``receipt_units`` for a one-sided event
that adjusts an existing receipt token balance without changing principal or PnL.
Reusable rules, invoice settlements and paired principal movements cannot use
this treatment. Affected journal rows retain the original token and account
and add ``receipt_protocol``, ``receipt_underlying`` and signed ``receipt_delta``.
``main.csv`` includes these columns only when at least one such row exists.
With ``pool_custody``, multiple receipt tokens can share principal during the year
while retaining separate unit balances. Approval requires at most one outstanding
non-unit-equivalent receipt type per custody position for rollover.

``POST /api/1/annual-close/preview`` synchronously previews either a payments CSV
or Kusama staking and activity files for one year. Preview saves no uploads,
history entries or revisions. Require explicit review and confirmation before
sending the selected ``payments`` and ``kusama`` records with a calculation.
Confirmed receipts are invoiced and their transaction references are checked
again at approval. Imports never book duplicate movements. A correction that
matches an imported movement must identify that exact row in ``after_ref``.
Exclude the original for a replacement. Set the optional adjustment CSV column
``additional`` to ``true`` only for a separate, identical posting.
The revision ZIP adds ``payments.csv`` and ``kusama.csv`` when the respective
confirmed lists are nonempty. These lists apply only to the selected year.

The selected payments header must appear exactly once after trimming whitespace.
Other column names may repeat. The optional Kusama preview list ``senders`` gives
the sender's ``address`` for each incoming receipt, keyed by its transaction hash
in ``reference``. Keep these details out of PUT requests. Saved revisions and
ZIP files exclude them. Journal references retain the full
``kusama:<network>:<kind>:<reference>`` format.

Keep the exact payment candidate ``ref`` and ``address``, including whitespace.
For Kusama fees, grants, receipts and sends, preserve the transaction hash in
``reference`` and send the required ``extrinsic_index`` string, for example
``"120-3"``. Repeat preview for older selections missing that field. Rewards
derive their order from ``reference`` and omit ``extrinsic_index``. Same-second
movements follow numeric chain order with fees last within each extrinsic.
``kusama.csv`` includes the index as its last column, blank for rewards.
The annual close API redacts uploads even on routing errors and marks responses
``Cache-Control: no-store``. Authentication and both access checks precede
input validation. SQL traces redact bindings throughout annual requests
and their background calculations.

For cached conversions via USD, both the asset price and the exchange rate
must be within 12 hours of the requested time. The exchange rate must also
fall on the requested UTC day. The frozen ``price_source`` includes both
observations and their sources and timestamps.

The default valuation policy is ``cost``. ``lower_of_cost`` tracks remaining recoverable
losses on held units. ``annual_reset`` carries forward only current-year write-downs.
Opening from an approved close or its exported CSVs retains exact carrying values,
outstanding losses and known lending receipts. Both paths preserve fully disposed
pools in the opening cost schedule without creating positions. PnL CSV rows
distinguish event categories from annual totals.
Set ``compare_to`` to an earlier revision of the same year to freeze the first
journal change and the differences by asset, category and custody position.

To correct a rollover, send ``parent_id``, both nonempty opening CSVs and a
nonblank ``opening_change_reason`` of at most 2,000 characters together. The
files replace all opening positions, costs and receipt evidence for this
revision without changing the approved parent or generating PnL. The latest
approved parent requirement still applies. CSV rounding and a separate
same-year comparison remain available. Only this mode returns
``report.opening_changes``, with signed pool deltas from the parent, total
EUR carry change and before and after custody positions. The ZIP adds
``opening_changes.csv`` and ``opening_position_changes.csv``. Its manifest
records ``opening`` as ``adjusted_parent``, the ``opening_change_reason`` and
the ``opening_changes`` summary. Raw CSV inputs stay out of the ZIP.

``GET`` lists summaries or returns the frozen detail for ``?identifier=<id>``.
``POST`` permanently approves a draft after checking its totals, blocking issues,
history digest and selected parent. Corrections require a new revision.
``DELETE /api/1/annual-close`` accepts an ``identifier`` and removes an unapproved
draft. Approved revisions and comparison baselines return HTTP 409.
Large journals are compressed in the user database. The API response format
and support for reading uncompressed reports are unchanged.
``GET /api/1/annual-close/<identifier>/export`` downloads the saved revision as a ZIP.

The default ``main.csv`` retains the affected pool's running balance and cost.
To append columns for all pools, request ``?wide=true``. This returns HTTP 400
above 4,096 pools or 1,000,000 journal rows times pools. New reports include
``effective_mappings`` and journal fields ``source_ids``, ``pair``, ``original_category``
and ``original_treatment``. Cross-pool proceeds and PnL belong to the outgoing
trade leg. Changed settlements appear in ``comparison.settlements`` and
``settlement_changes.csv``. Preserve exact ``ref`` and ``after_ref`` strings.

Annual close checks for duplicate postings within a year and across linked
years. Kusama reward identity uses the network and event index. Linked transit
positions retain the verified ``arrival_timestamp``. Adjusted openings record
``reconciled_history`` so later edits to earlier years still require review.
Ignored opening and closing assets block approval. Chain splits inherit the
parent pool's moving average before same-time events. A partial redemption of
a single known vault share balance releases proportional principal. Bank
custody uses stable account fingerprints. A change to the payer's account
requires another settlement review. Generated profit adjustments require
individual review. Each component of a converted cached quote must be finite,
positive and within the supported magnitude.

Copied decisions and settlements are checked against the latest approval even
without ``compare_to``. Reconfirm changed payment selections from a fresh
preview. Provide a new ``review_reason`` to reconfirm an invoice after its
source changes. The settlement CSVs include this optional field. Native
counterparty evidence is included in ``source_details`` and the history digest.
A correction overlapping a native movement requires exclusion of one entry
or an explicit ``after_ref`` with ``additional=true``. Conflicting Kusama transfer
and extrinsic outcomes fail preview. Payment CSV clients should place links
with query strings or fragments last in the cell. The remainder of the cell
after ``?`` or ``#`` is private URL metadata.

Provisional streams require individual review. Both endpoints of manual transfers
are checked for duplicate postings. Outgoing settlements must match the invoice
details but do not consume its receivable balance. Unused mappings no longer
block an unpooled close when the mapped asset is ignored.

Recalculate drafts created before ``history_version`` 9 or before an intervening
same-year approval. Approval retries concurrent writes outside the writer
and returns HTTP 409 after three unstable attempts. Disabling annual close
revokes pending downloads and task outcomes even after re-enabling it.

The cost schedule can include mapping rows populated only in ``asset`` and
``mapped to``. Retain them for CSV rollover. Adjusted openings inherit parent
mappings. Comparisons report mapping changes and per-pool ``event_pnl`` changes
even for closed positions. Pool comparisons and ``changes.csv`` include changes
to opening, acquired and disposed amounts and costs. Journal entries with a
different quote asset expose ``price_asset`` for price edits.
The journal skips redundant market queries for
basis-only postings while retaining manual quotes and invoice valuations.

User DB v54 adds ``annual_close_revisions``. It stores snapshots independently
of live history. Each linked opening must use the latest approved revision
of its year at calculation and approval. Replacing an earlier close leaves
existing records readable and requires rebuilding the affected chain before
rolling forward. A cancelled save rolls back the draft.

EigenPod withdrawals
--------------------

Balance diagnostics now use the ``eigenpod_queue`` rule for verified delayed withdrawals.
EigenLayer request events remain informational and now carry the actual ETH amount,
``extra_data.recipient`` and the zero-based ``extra_data.delayed_withdrawal_index``.
The matching transfer records the cumulative ``extra_data.delayed_withdrawals_completed``.
Re-decode the affected router calls to populate these fields on older events. Preserve
customizations and rebuild balances and cost basis from the earliest affected withdrawal.

Uniswap V3 position detection
-----------------------------

Added ``POST /api/1/blockchains/<blockchain>/uniswap/v3/positions/detect`` with a required
``address`` and optional ``async_query``. Returns the number of directly held position NFTs
in ``result.count`` and updates the account's detected positions without importing history.

Customized event duplicates
---------------------------

The automatic cleanup endpoint now preserves every event in a group listed in
``manual_review_group_ids``, including exact matches in that group. The request
and response formats are unchanged.

Wallet-based cost tracking
--------------------------

``GET /settings`` and ``PUT /settings`` support the boolean ``wallet_based_cost_tracking``
(default ``false``). The history-based PnL summary and ``rules_and_settings.csv`` include
this setting. Changing it rebuilds cost basis while preserving historical balances.
The summary API and CSV include a ``by_account`` breakdown. In the API, each account
includes an ``assets`` list with disposed quantities, proceeds, basis removed, total
PnL and an indicator for unpriced events.

For Bitcoin Cash wallet history before the BTC/BCH split, missing price issues keep
the BCH wallet and return ``BTC`` as ``price_asset``. Editing a historical BTC price
also triggers recalculation of the affected pre-fork BCH transactions.

The Graph delegation accounting
-------------------------------

Historical balance diagnostics now report ``delegation_migration`` for GRT transferred from
Ethereum to Arbitrum. Migrations recognize rewards above known principal and skip the Ethereum
debit when the delegation is unknown. The PnL summary and CSV exports attribute inferred delegation rewards
to the applicable ``receive/reward`` rule.

Automatic balance investigations
--------------------------------

Historical balance queries now set ``processing_required`` while balances are partially
rebuilt, including after an interruption. Empty grouped snapshots and series return HTTP 200
with that flag during this interval. A completed rebuild restores the usual empty-result behavior.

Data issues can now include a ``balance_divergence`` attempt with the saved on-chain comparison.
The latest comparison for each strategy is retained independently. The on-chain divergence
endpoint accepts an optional ``issue_id`` for an exact comparison through the issue cutoff,
including for resolved and dismissed issues. The ``data_issue_remediation`` progress message
includes ``strategy`` and ``issue_id`` for these checks. A batch that saves attempts sends
one final ``completed`` message without an issue ID to refresh the inbox. Issue searches
return HTTP 409 while balance metrics are partially rebuilt.

Bounded searches ending at a negative balance stop now include the stopping event when
earlier checkpoints exist. Dismiss, resolve and reopen responses omit stale comparisons
just like the issue detail endpoint.

Balance reconciliation
----------------------

Reconciliation reports include ``check_blocker``, ``pending_reasons`` and per-chain
``recovery`` instructions for decoding, balance refresh and token detection. Missing NFT observations
do not trigger a balance refresh or token detection. The
``current_balance_detection`` task now returns an object with the integer ``compared``
instead of a boolean. Balance mismatch issues include the linked event group when available.

Snapshot net worth
------------------

``GET /api/(version)/snapshots/(timestamp)`` can also return ``ignored_nft_tokens`` so the
editor can apply the same NFT exclusions as the net value graph. The stored balances,
CSV files and PATCH payload are unchanged.

NFT price sources
-----------------

The NFT gallery and balances return ``price_source`` in place of the unreleased ``is_floor_price`` flag.
Values are ``opensea_last_sale``, ``opensea_floor``, ``opensea`` for older quotes, or ``floor`` for CoinGecko.
Manual prices, cached oracle prices and missing prices have a null source.

``GET /api/1/nfts`` now respects valuation exclusions in the gallery, collection totals and free plan selection, matching NFT balances.

Failing premium backups
-----------------------

* **Changed endpoint**: ``GET /api/(version)/periodic`` returns an optional ``premium_backup_failure`` object while automatic premium backups keep failing and the local database has writes that no backup holds. It has ``since``, when the streak of failures began, and ``reason``: ``server_error``, ``authentication_failed``, ``local_db_corrupt``, ``export_failed``, ``backup_too_large`` or ``size_discrepancy``. It is reported only after this session attempted an upload, and only while ``premium_should_sync`` is on.
* **WebSocket**: ``database_upload_result`` is also sent, with ``uploaded`` and ``actionable`` both false, when an automatic upload can't start because the premium plan could not be queried from the rotki server.

Historical price sources
------------------------

* ``PUT /api/(version)/settings`` rejects internal fiat sources ``ecb`` and ``xratescom`` in ``historical_price_oracles``. Colibri's ``GET /prices/oracle`` returns and accepts ``ecb`` as a source filter.
* The historical asset and balance price endpoints can now use a cached USD price and a same-day exchange rate for ``only_cache_period`` requests. Current exchange rates are cached separately from historical prices.

MCP accounting guidance
-----------------------

* MCP initialization now guides assistants through accounting diagnostics, supported repairs and verification using only rotki MCP tools.
* The ``get_realized_pnl`` tool description clarifies that ``total_realized_pnl`` and each breakdown row's ``realized_pnl`` are taxable only. Add the corresponding tax-free amount to get overall PnL.
* Added read-only MCP tools ``find_balance_divergence`` and ``compare_onchain_balance_changes`` for EVM wallet investigations using configured archive nodes.
* Added ``POST /balances/historical/onchain/changes`` and structured archive availability errors for both balance diagnostics. Both bypass the balance cache. Divergence rejects ERC721 assets and retains per-token ERC1155 support.
* Transaction diagnostics now include unverified local EVM metadata. Eligible issue explanations suggest an archive check.
* MCP ``info`` reports the active ``privacy_mode``, or null when unavailable. Accounting responses are withheld when the session changes during a request.
* In strict mode, use ``block_ref`` from transaction inspection or divergence search for block comparisons. Block references expire on user or mode changes. Diagnostics omit log, trace and sequence indexes. Strict analytics reports relative sequence order within each loaded group.
* Block comparisons include wallet events without a transaction reference, such as validator withdrawals, at the block timestamp.
* ERC20 block comparisons keep the old and new contracts of an upgraded token separate to match the archive node's balance reads.
* MCP accounting requests that time out return ``backend_timeout`` with the verified privacy mode.
* Running and completed remediation tasks can be retrieved by ID after a temporary privacy settings failure. Changing users or privacy modes discards pending and completed tasks from the previous session.

Solana transaction sync
-----------------------

* ``POST /api/(version)/blockchains/transactions`` now reports incomplete Solana queries through the existing HTTP 503 failure response. Sync logs and skips a signature after five null RPC responses or deserialization failures per account. Network errors and rate limits do not count toward this limit.

History-based accounting
------------------------

* Historical balances, cost basis, liquidity pools, data issues and PnL no longer require a feature flag.
* Use ``POST /api/(version)/history/events/pnl/summary`` and ``POST /api/(version)/history/events/pnl/export`` for reports. The saved-report endpoints under ``/reports`` and the old ``/history``, ``/history/status``, ``/history/actionable_items`` and ``/history/debug`` endpoints have been removed.
* Event mappings no longer include the saved report field ``accounting_events_icons``.
* Removed the ``calculate_past_cost_basis``, ``use_asset_collections_in_cost_basis``, ``pnl_csv_with_formulas`` and ``pnl_csv_have_summary`` settings and the ``pnl_events_limit`` and ``reports_lookup_limit`` premium capability fields.

Liquidity Pool Accounting
-------------------------

* **New setting**: ``lp_profit_calculation_method`` accepts ``value`` (default), ``token`` and ``hybrid``. Accounting rules accept ``liquidity_pool`` as an ``accounting_treatment``.
* **New endpoints**: ``GET/PUT/DELETE /api/(version)/accounting/liquidity_pools`` manage user-marked EVM pools.
* **Changed endpoint**: ``POST /api/(version)/tasks/trigger`` accepts ``liquidity_pool_profit_processing`` for all pools, a ``protocol`` or a ``chain_id`` and ``pool_address`` pair. Generated events carry ``extra_data.lp_profit`` and do not affect historical wallet balances.
* **Uniswap**: LP processing separates V2 pairs and tracks changes to V3 and V4 position NFTs. For collections without an NFT burn, ``extra_data.lp_profit.exit_event_id`` references a withdrawal event. Cost basis recalculation refreshes uncustomized adjustments for affected exits.

File exports
------------

* Snapshot CSV exports require an absolute directory path without ``..`` components. Invalid paths return ``400``.
* Asset ZIPs, accounting rules and CSV exports now replace each file only after writing it successfully.
* ``PUT /api/(version)/history/skipped_external_events`` now replaces a previous export with an empty file when there are no skipped events.
* ``PUT /api/(version)/history/skipped_external_events`` returns ``409`` when the file can't be replaced, for example if the directory is read-only. The previous file is kept.

Asset icons
-----------

* ``POST``, ``PUT`` and ``PATCH`` on ``/api/(version)/assets/icon/modify`` now require a logged-in user and return ``401`` otherwise.
* ``POST`` and ``PUT`` on ``/api/(version)/assets/icon/modify`` validate the file contents and reject invalid icons with ``400`` while preserving the previous icon. The file limit is 2 MiB. Raster icons must be static and at most 2048 × 2048 pixels.

Transaction refetch
-------------------

* **New Endpoint**: ``GET /api/(version)/blockchains/transactions/refetch`` checks whether an EVM account still has pending transactions in the requested interval after decoding.
* **Changed Endpoint**: ``POST /api/(version)/blockchains/transactions/refetch`` reports indexer failures for a specific chain and address. The optional ``needs_decoding`` flag signals pending EVM transactions in that window even when no new hashes were inserted.

Google Calendar
---------------

* **Changed Endpoint**: ``POST /api/(version)/calendar/google`` returns ``409`` with cause ``conflict`` when a sync is already running. Unchanged events are skipped, and shared or recurring matches are reported in the optional ``errors`` list.
* **User DB v54**: Existing calendar entries receive a persistent unique sync ID to reconcile changes across syncs, preserving existing IDs on edits.

Custom Location API
-------------------

* **New Endpoints**: ``GET/POST /api/(version)/locations``, ``PATCH/DELETE /api/(version)/locations/(identifier)``, and ``GET /api/(version)/locations/(identifier)/usage``.

  - List the complete location tree, create custom locations, and rename, move, archive, restore or delete them. Built-in locations remain immutable.
  - A PATCH with ``dry_run: true`` validates the edit and returns the old and new display paths without persisting it. Omitting ``icon`` preserves it; ``icon: null`` removes it.
  - Locations with children or data cannot be deleted. Archiving requires all children to be archived first.

* **New Endpoints**: ``GET/POST/DELETE /api/(version)/locations/(identifier)/image``.

  - Upload, retrieve or remove a custom location image. Uploads accept only multipart image files; client filenames are never used as filesystem paths.
  - Uploaded images are stored per user outside the database and are not included in database backups or premium sync. GET supports conditional requests with ``ETag`` and ``If-None-Match``.

Location Subtrees and CSV Imports
---------------------------------

* **Changed Endpoints**: History-event queries, exports, deletion and group positioning, data-issue queries, and historical-balance queries accept ``location_scope``: ``exact`` (the default) or ``subtree``. The latter includes the selected location and all descendants. A scope without a location is not a filter and cannot authorize bulk event deletion.
* **Changed Endpoint**: ``GET /api/(version)/locations/associated`` now returns ``{"locations": [...], "ancestors": [...]}`` instead of a flat list. ``ancestors`` contains the ancestors not already listed as directly used locations.
* **Changed Output**: Balance snapshots and balance location totals separate blockchains by chain instead of combining them under ``blockchain``. History-event, PnL and snapshot CSV exports include ``location_path``.
* **New Endpoints**: ``GET/PUT/DELETE /api/(version)/locations/aliases`` manage case-insensitive aliases for location values in CSV imports.
* **New Endpoint**: ``PUT/POST /api/(version)/import/preflight`` reports resolved, unresolved and ambiguous location values without importing data.
* **New Endpoint**: ``GET/DELETE /api/(version)/history/events/imported`` lists CSV-imported event counts by location and atomically purges those events, optionally for one location. API-synchronized events and exchange query ranges remain untouched.
* **Changed Endpoint**: ``PUT/POST /api/(version)/import`` accepts ``location_mappings`` and returns ``409`` without importing while any location value remains unresolved or ambiguous. Mappings override identifier, alias and unique-name resolution. Empty or whitespace-only CSV locations can be mapped with the empty-string key; multipart uploads encode mappings as JSON.
* **Frontend**: Custom CSV imports run location preflight and ask users to map unknown or ambiguous CSV values before submitting the import. Both browser uploads and packaged file imports pass the selected mappings. Only a boolean success result marks an import as complete.
* **User DB v54**: The unreleased v53-to-v54 upgrade and fresh database schema now include ``location_aliases``. No additional database version is introduced.

Failure Causes
--------------

* **Changed Response**: every failed API response now carries ``cause`` next to ``result`` and ``message``, saying why it failed: ``network``, ``rate_limited``, ``auth``, ``remote_rejected``, ``bad_data``, ``invalid_input``, ``not_found``, ``conflict``, ``forbidden``, ``unsupported``, ``local_db``, ``internal`` or ``cancelled``. Status codes are unchanged. Successful responses carry no ``cause``.
* **Changed Response**: a finished async task's outcome carries the same ``cause``, and its entry now always includes ``status_code``. A cancelled task finishes with the ``cancelled`` cause instead of an empty message.
* **Changed Response**: request validation errors (400) now go through the same response object, so they carry ``cause``: ``invalid_input``. The exception is a remote failing while a request is validated, such as resolving an ENS name or checking an oracle identifier, which answers the same ``400`` with the remote's cause.
* **Changed Response**: each entry of ``failed_accounts`` in the exchange balances response is now an object with ``message`` and ``cause`` instead of a message string. A ``409`` from that endpoint carries the failed connections' cause, or ``not_found`` with a message when no exchange is connected.
* **Changed Response**: a failed exchange setup or edit now carries the true ``cause``, such as ``auth`` for a rejected key or ``network`` for an unreachable exchange, instead of always ``conflict``. Status codes are unchanged.
* **Changed Response**: a failed eth2 validator request over the staking limit no longer carries a top level ``limit_info`` key. The ``message`` states the same numbers.

Classified User Messages
------------------------

* **Renamed Message**: ``legacy`` is now ``user_message``. Consumers matching the old type name must migrate.
* **Changed Message**: ``user_message``

  - Besides ``verbosity`` and ``value``, ``data`` now always carries ``key`` and ``fields``, and carries ``subject``, which is ``null`` for a message about no single location.
  - ``key`` is why the message happened, one of ``bad_data``, ``network``, ``auth``, ``unknown_asset``, ``local_db``, ``price``, ``unsupported`` or ``internal``.
  - ``fields`` holds the unrendered data of that family, e.g. ``record`` and ``error`` for ``bad_data``. ``value`` keeps the rendered sentence.
  - ``group`` is the message's identity, ``[verbosity, key, subject, ...]`` followed by the fields that family groups by. Messages with the same ``group`` are repeats of one problem.

* **Changed Endpoint**: ``GET /api/(version)/messages``

  - The response is now ``{"messages": [...], "dropped": int}`` instead of ``{"errors": [...], "warnings": [...]}``. Each entry of ``messages`` is the same ``{"type": ..., "data": ...}`` object the websocket sends, instead of a string, plus ``count``, how many times it was sent while held, and ``last_sent``, the timestamp of its last send. ``dropped`` counts the messages discarded to stay within bounds, each of which is written to the backend log.
  - Every message type that could not be delivered over a websocket is now held here, whether the send failed, no client was connected, or the client disconnected before receiving it. Previously each of those three paths applied a different policy. Progress and status types are dropped, except a ``progress_updates`` message carrying a CSV import result. A state message is held only in its latest form per key (e.g. ``refresh_balances`` per chain), and a repeating failure once with a count: a ``user_message`` once per ``group``, keeping its newest ``value``.

* **Changed Message**: ``exchange_unknown_asset``

  - Now also sent for unknown assets in bit2me balances, deposits/withdrawals and trades, cryptocom deposits/withdrawals and trades, and kraken ledger events. These previously arrived as ``user_message`` errors.

No Available Indexers Websocket Message
---------------------------------------

* **Changed Message**: ``no_available_indexers``
* **Change**: The ``data`` object gained an optional ``reason`` key. When it is ``etherscan_paid_key_required`` the chain was refused by etherscan for the configured key and a paid etherscan API key is needed to query it.

Frontend Settings Moved To Their Own Resource
---------------------------------------------

``frontend_settings`` is now read and written on its own resource, as JSON, and only ever merged, so a client no longer deletes keys it does not know.

* **New Endpoint**: ``GET /api/(version)/settings/frontend``

  - Returns the frontend settings as a JSON object. A stored blob that is absent, empty, or not a JSON object reads as ``{}``.

* **New Endpoint**: ``PATCH /api/(version)/settings/frontend``

  - Takes ``patch`` (keys to set) and ``remove`` (keys to delete) and applies them server-side, leaving other keys untouched. A key is replaced wholesale, not merged recursively. Key names must match ``[A-Za-z_][A-Za-z0-9_]*``.
  - Answers ``true``. Read the result back with the GET above.

* **Changed Endpoint**: ``GET /api/(version)/settings``

  - ``frontend_settings`` is **no longer part of the response**. The same applies to the settings carried by ``PUT /settings``, by login and by account creation. Callers must read it from ``GET /settings/frontend``.

* **Changed Endpoint**: ``PUT /api/(version)/settings``

  - ``frontend_settings`` is **no longer accepted** and is rejected as an unknown field. ``PATCH /settings/frontend`` is the only way to write it.

ERC1155 Tokens
--------------

* Adding, editing or importing a Circles ERC1155 token on Gnosis preserves the 18 decimals used to decode its transfers. Other ERC1155 tokens still use whole units.
* **Changed Endpoints**: ``PUT/PATCH /api/(version)/assets/all`` accept ``"erc1155"`` as ``token_kind``, with the same required ``collectible_id`` as ``"erc721"``. ``collectible_id`` is also returned for these tokens. An underlying token can't be of this kind. New ``"erc721"`` and ``"erc1155"`` tokens are rejected if ``collectible_id`` has leading zeros or exceeds 2^256-1. Existing ``"erc721"`` tokens with such an id can still be edited and imported.
* **Not supported yet**: ``POST /api/(version)/wallet/transfer/token`` rejects ERC1155 tokens with a 400 error.
* **Identifier**: ``eip155:<chain id>/erc1155:<contract address>/<token id>``.
* **Global DB v19**: The unreleased v18-to-v19 upgrade and the fresh database schema now include the ``ERC1155`` token kind. A global DB data migration adds it to databases that were already upgraded to v19. No additional database version is introduced.

Connector Asset Mappings
------------------------

* **Renamed Endpoint**: ``/api/(version)/assets/locationmappings`` is now ``/api/(version)/assets/connectormappings``, for ``POST``, ``PUT``, ``PATCH`` and ``DELETE``. ``location`` is now ``connector`` and ``location_symbol`` is now ``connector_symbol``, in requests and responses.
* **New Endpoint**: ``POST /api/(version)/assets/connectormappings/resolve`` returns which of the given connector symbols now resolve to an asset.

Exchange Connection Identifiers
-------------------------------

Every exchange connection now has a stable ``identifier``, returned by ``GET /api/(version)/exchanges``. It replaces ``name`` and ``location`` for addressing a connection and survives renames.

* **Changed Endpoint**: ``PUT /api/(version)/exchanges`` takes ``connector`` instead of ``location``.
* **Changed Endpoints**: ``PATCH/DELETE /api/(version)/exchanges`` take ``identifier`` instead of ``name`` and ``location``.
* **Changed Endpoint**: ``GET /api/(version)/exchanges/binance/pairs/(identifier)`` takes the connection's identifier instead of its name, and no longer takes ``location``.
* **Changed Endpoint**: ``POST /api/(version)/history/events/query/exchange`` takes either ``identifier``, for one connection, or ``location``, for all connections of an exchange. ``name`` is no longer accepted.
* **Changed Endpoint**: ``POST /api/(version)/history/events/query/exchange/range`` takes ``identifier`` instead of ``name`` and ``location``.
* **Changed Setting**: ``non_syncing_exchanges`` is now a list of connection identifiers instead of objects with ``name`` and ``location``.
* **Changed Endpoints**: ``PUT/PATCH /api/(version)/exchanges`` accept ``region``, the regional entity of the account, for exchanges that have more than one. ``gate_location`` and ``okx_location`` are still accepted.
* **New Endpoint**: ``GET /api/(version)/exchanges/supported`` lists the supported exchanges with what each needs to be set up.

Asset Queries Moved To Colibri
------------------------------

* **Moved Endpoints**: ``POST /api/(version)/assets/all`` and ``POST /api/(version)/assets/search/levenshtein`` are now served only by colibri, as ``POST /assets/all`` and ``POST /assets/search/levenshtein``. ``PUT``, ``PATCH`` and ``DELETE`` on ``/api/(version)/assets/all`` stay where they were.
* **Removed Endpoint**: ``POST /api/(version)/assets/search``. Use colibri's ``POST /assets/search/levenshtein``.
* **New Endpoint**: ``POST /api/(version)/assets/details`` returns one entry per matching asset for the MCP server. It preserves fiat start dates, token forks and null token names and symbols.
* **New Endpoint**: ``POST /assets/spam/predict`` on colibri returns an advisory spam estimate for tokens.

Assets Excluded From Valuation
------------------------------

* **New Endpoint**: ``GET/PUT/DELETE /api/(version)/assets/valuation_excluded`` lists, adds and removes the assets excluded from current valuation.

Bank Connections
----------------

* **New Endpoint**: ``GET /api/(version)/banks/supported`` lists the bank connectors and the credentials each needs.
* **New Endpoint**: ``GET/PUT/PATCH/DELETE /api/(version)/banks`` lists, adds, edits and removes bank connections.
* **New Endpoint**: ``POST/DELETE /api/(version)/banks/auth`` answers or drops the authentication a bank is waiting on, such as a TAN.
* **New Endpoint**: ``POST /api/(version)/banks/sync`` pulls new transactions into the history events.
* **New Endpoint**: ``GET /api/(version)/banks/balances`` returns the balances of all bank connections, or of one connector with ``/banks/balances/(connector)``.

Accounting Rules
----------------

* **Fixed Endpoint**: ``PUT /api/(version)/accounting/rules`` keeps event-specific overrides with different linked settings separate even when their stored flags match.

Realized PnL and Historical Balances
------------------------------------

* **New Endpoint**: ``POST /api/(version)/history/events/pnl`` returns the realized PnL of the events matching a filter.
* ``num_unruled_events`` and its copy in ``report_readiness`` now use the recorded swap and basis-transfer pairings. A treatment on one leg no longer hides unrelated events in the same transaction. Both counts exclude events awaiting reprocessing, matching the report summary.
* **New Endpoint**: ``POST /api/(version)/history/events/pnl/summary`` returns the totals, breakdowns, settings, rules and readiness shown in the PnL report. The ``unruled_event_groups`` list groups the events behind ``unruled_events_count`` by type, subtype and counterparty (up to 100 largest groups with up to 20 newest events each) and includes ``default_rule_count`` for the full type and subtype across counterparties before truncation.
* **New Endpoint**: ``POST /api/(version)/history/events/pnl/export`` exports the PnL report. The event and lot CSVs include ``basis_status`` for provisional gains. The event CSV also includes ``unpriced_basis_amount`` and ``unpriced_basis_event_ids``.
* **New Endpoint**: ``POST /api/(version)/history/events/cost_basis`` returns the cost basis saved for the given events.
* **New Endpoint**: ``POST /api/(version)/balances/historical/assets`` lists every asset an account ever had a positive balance in.
* **New Endpoint**: ``POST /api/(version)/balances/historical/events`` returns the balances after each of the given events.
* **New Endpoint**: ``GET /api/(version)/balances/historical/reconciliation`` reports which derived balances agree with the observed ones, and why the others don't.
* Historical balances and reconciliation now report ``rebasing_token`` and link to the corresponding data issue when a rebasing balance cannot be verified. Missing cost basis details also link to this issue when the stop explains a shortfall.
* **New Setting**: ``negative_balance_dust_threshold``, the largest shortfall that is treated as dust instead of a negative balance.
* **Changed Endpoints**: History-event queries, exports, deletion and group positioning accept ``inclusive_end_second``, which includes all of the second given in ``to_timestamp``.

Data Issue Diagnostics and Repairs
----------------------------------

* **New Endpoints**: ``/api/(version)/data_issues/diagnostics/``: ``GET health`` and ``issues``, ``POST bucket_trace``, ``transaction``, ``bridge_match`` and ``exchange_transfer_match``.
  The health response includes ``processing.cost_basis_pending`` even when the overall status reports a blocked or mismatched balance.
* **New Endpoint**: ``GET /api/(version)/data_issues/(issue_id)/explanation`` explains one issue.
* **New Endpoint**: ``PATCH /api/(version)/data_issues/(issue_id)/reopen`` reopens a resolved or dismissed issue.
* **New Endpoints**: ``POST /api/(version)/data_issues/remediation_plans`` previews a repair, ``GET .../(plan_id)`` returns it, ``POST .../(plan_id)/apply`` applies it, ``PATCH .../(plan_id)/reject`` declines it and ``GET .../(plan_id)/verification`` reports whether it worked.
* **Changed Endpoint**: ``GET /api/(version)/data_issues`` accepts ``event_identifiers``, ``manual_only``, and ``pnl_report_scope`` with ``pnl_from_timestamp`` and ``pnl_to_timestamp`` to list the open issues affecting a PnL report.
  Active ``missing_cost_basis`` issues include ``missing_cost_basis_context`` with the bucket's earliest shortfall, profile-wide open count, authoritative ``bucket_processing_stops`` negative-balance stop, and active ``current_balance_mismatch``. Filtering exclusively to active ``missing_cost_basis`` issues also returns ``missing_cost_basis_summary`` grouped by bucket before pagination. The stop's ``applies_to_first_shortfall`` flag indicates whether it occurred at or before the first shortfall in historical balance order (timestamp, sequence index, event identifier). The context is also returned on reopen and in explanation ``facts``. When a rebasing wallet has a verified balance adjustment at the shortfall timestamp, optional ``rebase_reconciliation`` compares that single adjustment with all active shortfalls at that time. Suggested actions may start with ``review_negative_balance``, ``review_first_shortfall`` or ``review_balance_mismatch``.
  Missing price entries and issue details include ``price_asset`` when the manual price belongs to a different asset from the bucket. In this case the suggested price action uses that asset and omits the option to ignore the bucket asset. Changes to ETH prices also invalidate ETH2 cost basis.
  Scoped results include ``num_unpriced_events`` for the whole report and ``missing_price_impact`` on price issues with identifiable PnL dependencies. Filtering to ``kind=missing_price`` in this scope prioritizes issues by the number of affected events before pagination.
* **Changed Endpoint** ``GET /api/(version)/data_issues/(issue_id)`` now returns ``404`` for issues removed when a history event is deleted or replaced during redecoding. This includes dismissed and resolved issues. Bucket-scoped issues are kept.
* **Changed Endpoint**: ``PATCH /api/(version)/data_issues/(issue_id)/resolve_manually`` accepts ``disposition``.

Other New Endpoints
-------------------

* **New Endpoint**: ``GET/DELETE /api/(version)/premium/sync`` returns or deletes the database backup stored on the rotki server.
* **New Endpoint**: ``GET /api/(version)/statistics/address_interactions`` returns the transactions that link tracked accounts to each other.
* **New Endpoint**: ``GET /api/(version)/blockchains/solana/stake/accounts`` returns the stake accounts of the tracked solana addresses.
* **New Endpoint**: ``GET /api/(version)/blockchains/hyperliquid/stake/summary`` returns the staked HYPE of the tracked hyperliquid addresses.
* **Changed Endpoint**: ``PUT /api/(version)/history/events/match/asset_movements`` accepts ``external``, which resolves the movement as going to or coming from an untracked address.
* **Changed Endpoint**: ``PUT /api/(version)/blockchains/transactions/decode`` rejects the request with ``409`` before refreshing any transactions if one has a match or, unless ``delete_custom`` is set, customized events.

New Websocket Messages
----------------------

* **New Message**: ``background_task_status`` is sent when a background task starts or ends.
* **New Message**: ``historical_balance_processing_completed`` is sent when historical balance processing ends.
* **New Message**: ``current_balance_detection_completed`` is sent when a comparison of derived and chain balances ends.
* **New Message**: ``data_issues_removed`` is sent when ignoring spam assets removed their data issues.
* **Changed Message**: ``progress_updates`` has the new subtypes ``data_issue_remediation`` and ``staking_events_query``. The ``historical_balance_processing`` subtype gained ``phase``, either ``balances`` or ``cost_basis``.

Asset Search NFT Handling
-------------------------

* **Changed Endpoint**: ``POST /assets/search/levenshtein`` on colibri

  - The boolean ``search_nfts`` is replaced by ``nft_handling``, which takes ``'exclude'`` (the default, matching ``search_nfts: false``), ``'include'`` (matching ``search_nfts: true``) and the new ``'show_only'``. Callers sending ``search_nfts`` must migrate; the field is no longer accepted.
  - ``'show_only'`` searches nfts alone. It cannot be reproduced by filtering an ``'include'`` response: assets and nfts are searched by separate queries whose results are merged and truncated to ``limit`` together, so the nfts can be cut off entirely when enough assets sort ahead of them.

Session Cookie Authentication (Docker)
--------------------------------------

When rotki is set up with the ``ROTKI_SESSION_KEY`` environment variable (the Docker/web deployment), the API enforces a single active session backed by an ``HttpOnly`` cookie. Requests without a valid session cookie are rejected with ``401`` and the websocket handshake is refused. Logging in a user establishes the session and revokes any previous one, so only one frontend is served at a time.

* **New Endpoint**: ``POST /api/(version)/users/(name)/authenticate``

  - Accepts the account ``password`` and issues the session cookie before the asynchronous unlock, so the gated task poll and websocket handshake are authorized.
  - Has no effect when ``ROTKI_SESSION_KEY`` is unset (desktop/Electron deployment), where the API stays session-less as before.

* **New Environment Variable**: ``ROTKI_SESSION_COOKIE_SECURE``

  - Opts the session cookie into the ``Secure`` attribute, which stays off by default because the image serves plain http on loopback or a LAN, where the flag would stop the cookie being sent at all. ``1``/``true`` always sets it; ``forwarded`` derives it per request from ``X-Forwarded-Proto``; an unrecognised value warns and is treated as off.
  - Starling now normalises ``X-Forwarded-Proto`` on every proxied request, keeping an inbound value only when the peer is a trusted hop (the ``--trusted-proxy`` set the access log already uses) and overwriting it with ``http`` otherwise. Previously the header was passed through untouched, so it must not be trusted by anything reading it on an older build. core cannot judge the hop itself, since it sits on loopback behind starling.

* **New Endpoint**: ``POST /api/(version)/mcp/token``

  - Issues an MCP-only bearer linked to the authenticated active session for the streamable HTTP transport exposed by Docker at ``/mcp``. It cannot be used as a REST API session cookie.
  - The MCP server validates the bearer token before protocol handling and checks the durable active-session record, so logout and session takeover revoke MCP access.

* **Changed Endpoint**: ``GET /api/(version)/info``

  - Gains ``session_auth``, ``true`` when the backend was given ``ROTKI_SESSION_KEY``. It is reported separately from the acknowledgement below: one says the operator acknowledged an unauthenticated API, the other says there is none. The frontend shows its Docker warning only when neither holds.
  - ``accept_docker_risk`` is replaced by ``accept_unauthenticated_api``, driven by the new ``ROTKI_ACCEPT_UNAUTHENTICATED_API`` environment variable. ``ROTKI_ACCEPT_DOCKER_RISK`` is no longer read at all. It acknowledged a generic "you are running in docker" warning, so honouring it would leave every operator who set it silently unaware that session authentication now exists. Anyone still relying on it sees the new warning once and can then set ``ROTKI_SESSION_KEY`` or the new variable.

* **New Endpoint**: ``GET /api/(version)/session/validate``

  - Returns ``true`` when the caller holds a valid, currently active session **cookie**, and ``401`` otherwise. Intended as an authorization subrequest: the Docker proxy forwards a caller's cookie here and only then dispatches a control operation, since core alone knows whether a newer login has retired that session.
  - An internal MCP bearer is rejected here even though it authorizes ordinary data routes, so MCP access never confers backend control.

Docker Control Endpoint
-----------------------

The Docker deployment gains ``/_control``, served by the starling proxy on the published port. It lets the frontend restart the backend, start or stop the MCP server, and choose whether MCP comes up with the backend tree, none of which had any path outside the desktop app (closes ``#2807``).

* **New Endpoint**: ``GET /_control``

  - Returns ``{"available": true, "methods": [...]}`` when the endpoint is mounted, and ``404`` when it is not. Unauthenticated, so the frontend can decide whether to offer the controls before a user has logged in.
  - Mounted **only** in Docker with ``ROTKI_SESSION_KEY`` set. A deployment with no session authentication serves no control surface at all.

* **New Endpoint**: ``POST /_control``

  - JSON-RPC 2.0, carrying ``status``, ``restart``, ``startService``, ``stopService`` and ``setServiceAutostart``. ``start`` and ``stop`` are refused: ``stop`` would exit PID 1 and take the container with it.
  - Authorized per request by forwarding the caller's session cookie to ``GET /api/1/session/validate``. ``401`` when core refuses, ``503`` when core cannot be reached.
  - ``restart`` accepts ``loglevel`` and nothing else. A caller-chosen ``data_directory``/``log_directory`` is refused rather than ignored, since in a container those are fixed mounts.
  - ``startService``/``stopService`` only address services that allow manual control, which today means ``mcp`` alone; core and colibri are not independently stoppable.
  - ``setServiceAutostart`` takes ``{"service": "mcp", "autostart": <bool>}`` and records whether MCP comes up with the backend tree from the next start on. It starts and stops nothing, and is refused for any other service. The preference is stored in ``<data_dir>/app.config.json`` as ``{"mcpAutoStart": <bool>}``, the same file name and key the desktop app uses, so it survives a container recreate; with no file MCP stays down, the same default the desktop app ships. Each service's current preference is reported as ``autostart`` in the ``status`` reply.

  A validation core granted within the last two minutes is honoured if core later becomes unreachable, so a ``restart`` whose bring-up fails can still be retried from the UI. It is dropped immediately on a ``401``, and never overrides a core that is answering.

Spam Token Endpoint Renamed
----------------------------

The spam token endpoint now supports both EVM and Solana tokens and has been renamed accordingly.

* **Renamed Endpoint**: ``/api/(version)/assets/evm/spam/`` is now ``/api/(version)/assets/spam/``

  - ``POST`` and ``DELETE`` methods now accept both EVM and Solana token identifiers.


:releasetag:`1.42.0`
====================

Event Group Position Endpoint
-----------------------------

A new endpoint to get the 0-based position of a history event group in the filtered and sorted list of groups. This is useful for navigating to a specific event in paginated views.

* **New Endpoint**: ``GET /api/(version)/history/events/position``

  - Required ``group_identifier`` parameter specifying the group identifier to find the position of.
  - Returns the 0-based position of the group in the filtered and sorted (timestamp DESC) list of groups.
  - Returns null if the group is not found.

ETH2 Staking Events Refetch Endpoint
------------------------------------

A new endpoint to refetch ETH2 staking events and return a breakdown of newly added events.

* **New Endpoint**: ``POST /api/(version)/blockchains/eth2/events/refetch``

  - Required ``entry_type`` parameter specifying which type of staking events to refetch. Valid values are ``"block_productions"`` and ``"eth_withdrawals"``.
  - Optional ``from_timestamp`` and ``to_timestamp`` parameters to restrict the time range of events to refetch.
  - Optional ``validator_indices`` parameter, a list of validator indices to refetch events for.
  - Optional ``addresses`` parameter, a list of EVM addresses (fee recipients for block productions, withdrawal addresses for withdrawals) to refetch events for.
  - ``validator_indices`` and ``addresses`` cannot both be specified in the same request. If neither is provided, events for all tracked validators are refetched.
  - Supports ``async_query`` for background execution.
  - ``result`` returns an object with ``total``, ``per_validator``, and ``per_address`` breakdowns of newly added event counts.
  - ``per_address`` maps fee recipient addresses for block productions or withdrawal addresses for withdrawals.

History Events Filter State Markers Parameter
---------------------------------------------

The history events filter now uses a ``state_markers`` list parameter instead of the ``customized_events_only`` boolean flag for filtering by event states.

* **Modified Endpoint**: ``POST /api/(version)/history/events``

  - Removed ``customized_events_only`` boolean parameter.
  - Added ``state_markers`` list parameter that accepts any combination of marker values: ``"customized"``, ``"profit adjustment"``, ``"matched"``, ``"imported from csv"``.
  - Events matching any of the specified markers are returned (OR logic).
  - If ``state_markers`` is not provided or is empty, no marker filtering is applied.
  - Example: ``{"state_markers": ["customized", "imported from csv"]}`` returns events with either marker.

CSV Import Marker for History Events
------------------------------------

All history events imported via CSV now have the ``imported_from_csv`` state marker automatically applied. This allows the frontend and API consumers to identify which events originated from CSV imports.

Changes on historical balances queries
---------------------------------------

Historical balances queries (ERC20 balanecOf and native token balances) are now cached in the db for future retrieval. `get_historical_balance` is now deleted from chain/evm/manager.py

Use now:

- `evm_manager.node_inquirer.get_historical_native_balance`
- `evm_manager.node_inquirer.get_historical_token_balance`

Mass Delete History Events by Filter
-------------------------------------

The history events DELETE endpoint now supports deleting events using filter parameters in addition to specific identifiers.

* **Modified Endpoint**: ``DELETE /api/(version)/history/events``

  - Now accepts filter parameters (asset, from_timestamp, to_timestamp, event_types, location, etc.) to delete matching events.
  - All provided filters are combined (intersection) to determine which events to delete.
  - At least one filter parameter must be provided to prevent accidental mass deletion.
  - The ``identifiers`` parameter is now optional when other filter parameters are provided.

Trigger Async Task
------------------

Bypasses the normal background task scheduling and runs a task immediately. Only supports triggering the historical balance processing and the asset movement matching tasks currently.

* **New Endpoint**: ``POST /api/(version)/tasks/trigger``

  - Required ``task`` parameter specifying which task to run. Valid values are ``historical_balance_processing`` and ``asset_movement_matching``.

Scheduler Control
-----------------

Enables or disables the periodic task scheduler. This should be called by the frontend once initial data loading is complete (transaction decoding, balances fetch, asset movement matching, historical balance processing). This ensures background tasks that require exclusive database write access (like backup sync) don't run during DB upgrades, migrations, and asset updates.

* **New Endpoint**: ``PUT /api/(version)/tasks/scheduler``

  - Required ``enabled`` parameter (boolean) specifying whether to enable or disable the scheduler.
  - Example: ``{"enabled": true}``

Matching Asset Movements With Onchain Events
--------------------------------------------

Exchange asset movement events may now be manually matched with specific onchain events via the API.

* **New Endpoint**: ``PUT /api/(version)/history/events/match/asset_movements``

  - Match asset movements with corresponding events or mark asset movements as having no match.
  - Required ``asset_movement`` parameter specifying the DB identifier of the asset movement.
  - Optional ``matched_events`` parameter specifying the list of DB identifiers of events to match with the asset movement. The asset movement is marked as having no match if this parameter is omitted or an empty list.
  - Example: ``{"asset_movement": 123, "matched_events": [124]}``

* **New Endpoint**: ``POST /api/(version)/history/events/match/asset_movements``

  - Finds possible matches for a given asset movement within the specified time range.
  - Required ``asset_movement`` parameter specifying the group identifier to find matches for.
  - Required ``time_range`` parameter specifying the time range in seconds to include.
  - Optional ``only_expected_assets`` parameter indicating whether to limit the possible matches to only events with assets in the same collection as the asset movement's asset. True by default.
  - Example: ``{"asset_movement": "ef2...69f", "time_range": 7200, "only_expected_assets": true}``

* **New Endpoint**: ``GET /api/(version)/history/events/match/asset_movements``

  - Optional ``only_ignored`` flag indicating whether to return a list of the movements that are marked as having no match, or the list of all movements that have not been matched or ignored yet.

* **New Endpoint**: ``DELETE /api/(version)/history/events/match/asset_movements``

  - Required ``identifier`` parameter specifying the DB identifier of an asset movement or an event matched with an asset movement to unlink.
  - Unlinks the asset movement from its matched event. This asset movement will now appear in the list of unmatched movements again.

* **Modified Endpoint**: ``POST /api/(version)/history/events``

  - New optional ``actual_group_identifier`` field in the response, containing the actual group identifier of the event as stored in the DB.
    This preserves the actual group identifier when asset movements are combined with the group of their matched event for display as a single unit in the frontend.
  - Replaced the ``customized`` flag with a ``states`` list. Valid states are ``customized``, ``profit adjustment``, ``matched``, ``imported from csv``.

* **New Settings** (new fields in both ``PUT`` and ``POST`` on ``/api/(version)/settings``)
  - ``asset_movement_amount_tolerance`` The tolerance value used when matching asset movement amounts with onchain events. Must be a positive decimal number. Default is ``"0.000001"``.
  - ``asset_movement_time_range`` The time range before/after the asset movement (depending on if its a deposit/withdrawal) in which to check for possible matching events. Default is 54000 (15 hours). Note: there is also a 1 hour tolerance on the other side of the asset movement, since some exchanges do not provide accurate timestamps.
  - ``suppress_missing_key_msg_services`` A list of services for which the missing api key WS message should be suppressed. Empty list by default.

Event/Group Identifier Renaming
-------------------------------

The common identifier for groups of events (i.e. all events from a given EVM tx) is renamed from ``event_identifier`` to ``group_identifier``.

* **Modified Endpoints**:

  - ``POST``, ``PUT``, and ``PATCH`` on ``/api/(version)/history/events`` - Renamed ``event_identifier`` to ``group_identifier``.
  - ``PUT /api/(version)/history/events/export`` - Renamed ``event_identifiers`` to ``group_identifiers``.
  - ``POST /api/(version)/history/debug`` - Renamed ``event_identifier`` to ``group_identifier``.
  - ``POST /api/(version)/balances/historical/asset`` - Renamed ``last_event_identifier`` to ``last_group_identifier``.
  - ``POST /api/(version)/balances/historical/netvalue`` - Renamed ``last_event_identifier`` to ``last_group_identifier``.

Historical Balance Metrics
--------------------------

Historical balance data is now computed via an API task and stored in the ``event_metrics`` table.

* **Modified Endpoint**: ``POST /api/(version)/balances/historical/asset``

  - Removed ``last_group_identifier`` from response. Negative balance detection is now handled by the periodic task.


:releasetag:`1.41.1`
====================

Runtime Log Level Modification
------------------------------

The backend log level may now be modified at runtime without restarting.

* **Modified Endpoint**: ``GET /api/(version)/settings/configuration``

  - Now includes a ``loglevel`` field in response
  - Example: ``{"loglevel": {"value": "DEBUG", "is_default": true}, ...}``

* **New Endpoint**: ``PUT /api/(version)/settings/configuration``

  - Currently only supports the ``loglevel`` parameter
  - Accepted values: ``TRACE``, ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR``, ``CRITICAL``
  - Returns the same format as the GET endpoint.

ERC-721 (NFT) Token IDs
----------------------------------------

ERC-721 token IDs may now be set when adding/editing assets.

* **Modified Endpoint**: ``PUT /api/(version)/assets/all``

  - Supports a new ``collectible_id`` field. Only valid when token_kind is ``"erc721"``.

* **Modified Endpoint**: ``GET /api/(version)/assets/all``

  - Now includes a ``collectible_id`` field in the response when token_kind is ``"erc721"``.
