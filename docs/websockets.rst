Rotki Websockets API
##################################################
.. toctree::
  :maxdepth: 2


Introduction
*************

When the rotki backend runs it exposes a websockets API that can be easily subscribed to. Through that API rotki backend pushes data to the subscribed clients (mainly the rotki frontend) in a continuous manner and as soon as they are available.


Subscribe
***********

In order to subscribe to the websockets api open a socket to the host/port combination that you have set for websockets in the backend and send an empty message.

Messages Format
*****************

All messages sent by the backend via websockets are stringified json and they have the following format.

::

    {
        "type": "user_message",
        "data": {"some": 1, "data": 2}
    }


The ``"type"`` attribute determines what kind of message it is and what to expect in ``"data"``.

Messages
************


User messages
====================

The errors and warnings sent by rotki via the ``MessagesAggregator`` can be found in this type. The format is


::

    {
        "type": "user_message",
        "data": {
            "verbosity": "error",
            "value": "Failed to deserialize a kucoin balance. Ignoring it.",
            "key": "bad_data",
            "subject": "kucoin",
            "fields": {"record": "balance", "error": "Missing key: amount"},
            "group": ["error", "bad_data", "kucoin", "balance"]
        }
    }


- ``verbosity``: The verbosity of the message. Can be one of ``"warning"`` or ``"error"``.
- ``value``: A string with the contents of the message.
- ``key``: Why the message happened. One of ``"bad_data"``, ``"network"``, ``"auth"``, ``"unknown_asset"``, ``"local_db"``, ``"price"``, ``"unsupported"`` or ``"internal"``. Always present.
- ``subject``: The location the message is about, e.g. ``"kucoin"``. ``null`` for a message about no single location, such as a broken row in the local database.
- ``fields``: The data specific to ``key``, e.g. ``record`` and ``error`` for ``"bad_data"`` or ``entry`` for ``"local_db"``. Always present. See below for the fields of every ``key``.
- ``group``: The message's identity: ``verbosity``, ``key`` and ``subject``, followed by the fields that ``key`` declares identify one problem (``record`` for ``"bad_data"`` and ``"network"``, ``service`` and ``account`` for ``"auth"``, ``identifier`` for ``"unknown_asset"``, ``entry`` for ``"local_db"``, ``feature`` for ``"unsupported"``, ``operation`` for ``"internal"``, ``asset`` for ``"price"``). Messages with the same ``group`` are repeats of one problem, whatever their ``value``. Always present.

The ``fields`` of each ``key`` are:

- ``"bad_data"`` and ``"network"``: ``record`` and ``error``. ``record`` is what was being read: ``"balance"``, ``"trade"``, ``"asset_movement"``, ``"history_event"``, ``"market"``, ``"wallet"``, ``"transaction"``, ``"position"``, ``"validator"``, ``"node"``, ``"protocol_cache"``, ``"asset_update"``, ``"data_update"``, ``"premium_limits"`` or ``"premium_backup"``.
- ``"auth"``: ``service`` and ``account``. ``account`` is ``null`` when the service has only one.
- ``"unknown_asset"``: ``identifier``.
- ``"local_db"``: ``entry``, one of ``"db_upgrade"``, ``"blockchain_account"``, ``"market"``, ``"token_list"``, ``"manually_tracked_balance"``, ``"balance_snapshot"``, ``"exchange_credentials"``, ``"margin_position"``, ``"transaction"``, ``"asset"``, ``"tag"``, ``"history_event"``, ``"accounting_event"``, ``"setting"``, ``"addressbook_entry"`` or ``"asset_update"``.
- ``"price"``: ``asset`` and ``timestamp``. ``asset`` is ``null`` when the query of several assets failed as a whole, and ``timestamp`` is ``null`` for a current price.
- ``"unsupported"``: ``feature``, one of ``"asset"``, ``"multi_trade"``, ``"vault_collateral_type"``, ``"exchange_strategy"``, ``"asset_update_schema"`` or ``"ledger_entry_type"``.
- ``"internal"``: ``operation``, one of ``"data_migration"``, ``"decoder_initialization"``, ``"transaction_decoding"``, ``"module_activation"`` or ``"balance_query"``.


Balance snapshot errors
=========================

The messages sent by rotki when there is a snapshot balance error. There can be multiple of these errors for one balance snapshot. The format is the following.


::

    {
        "type": "balance_snapshot_error",
        "data": {"location": "poloniex", "error": "Could not connect to poloniex"}
    }


- ``location``: An approximate location name for where in the balance snapshot the error happened.
- ``error``: A string with details of the error


DB Upgrade status
=========================

The messages sent by rotki when a user is logging in and a db upgrade is happening. The format is the following.
A message having ``total_steps`` and ``current_step`` being ``0`` is sent at the start for the frontend to
switch to the progress screen from the login screen.

::

    {
        "type": "db_upgrade_status",
        "data": {
            "start_version": 26,
            "target_version": 35,
            "current_upgrade": {
                "to_version": 30,
                "total_steps": 8,
                "current_step": 5
            }
        }
    }


- ``start_version``: DB version that user's database had before any upgrades began. This is the version of the DB when rotki first starts.
- ``current_upgrade``: Structure that holds information about currently running upgrade. Contains: ``to_version`` - version of the database upgrade that is currently being applied; ``total_steps`` - total number of steps that currently running upgrade consists of; ``current_step`` - step that the upgrade is at as of this websocket message.
- ``target_version``: The target version of the DB. When this is reached, the upgrade process will have finished.


Data migration status
=========================

The messages sent by rotki when a user is logging in and a db upgrade is happening. The format is the following.
A message having ``total_steps`` and ``current_step`` being ``0`` is sent at the start for the frontend to
switch to the progress screen from the login screen.


::

    {
        "type": "data_migration_status",
        "data": {
            "start_version": 1,
            "target_version": 8,
            "current_migration": {
                "version": 8,
                "total_steps": 20,
                "current_step": 3,
                "description": "Checking 0xbd96cDCc6Ae1ffB73ace84E16601E1CF909D5749 EVM chain activity"
            }
        }
    }


- ``start_version``: Last data migration version when the migration process started
- ``current_migration``: Structure that holds information about currently running migration. Contains: ``version`` - The migration that is being applied; ``total_steps`` - total number of steps that currently running migration consists of; ``current_step`` - step that the migration is at as of this websocket message; ``description`` - An optional string (can be null) that explains what is the migration doing at this step.
- ``target_version``: The target migration version. When this will have been reached and finished, the migrations will end.


EVM/EVMLke Accounts Detection
==========================================

If there are new evm / evmlike accounts detected (due to a data migration, user-initiated detection, periodic detection, etc.) then the frontend will be notified of any new EVM accounts that were detected. This is done via the following message.

::

    {
        "type": "evmlike_accounts_detection",
        "data": [
            {
                "address": "0x4bBa290826C253BD854121346c370a9886d1bC26",
                "chain": "optimism"
            },
            {
                "address": "0x4bBa290826C253BD854121346c370a9886d1bC26",
                "chain": "zksync_lite"
            }
        ]
    }


- ``address``: Address of an account.
- ``chain``: Chain of an account.


Token Detection
=======================

While we are processing transactions new tokens may be detected and added to the database. Some of them can be spam tokens. Using this message we can let the frontend know which tokens are detected. Then they can in turn allow the user to see an aggregated list of all detected tokens and using that list, easily mark spam assets if any.

When the EVM transfer decoder discovers an ERC20 token, it sends this message only if a tracked account participates in a transfer or approval of that token in the same transaction. The decoder still records intermediate tokens for swaps.

Gnosis POAP (ERC721) and Circles Hub (ERC1155) tokens never send this message. For accounts tracked at the v54 database upgrade, decoding an NFT transfer or approval dated before the upgrade also skips this message. The tokens and their history are still recorded.

The `seen_tx_reference` and `seen_description` keys are optional, but mutually exclusive. If one exists the other should not. But also both can be missing.

::

    {
        "type": "new_token_detected",
        "data": {
            "token_kind": "evm",
            "token_identifier": "eip155:1/erc20:0x76dc5F01A1977F37b483F2C5b06618ed8FcA898C",
            "seen_tx_reference": "0x06a8b9f758b0471886186c2a48dea189b3044916c7f94ee7f559026fefd91c39"
        }
    }

::

   {
        "type": "new_token_detected",
        "data": {
            "token_kind": "evm",
            "token_identifier": "eip155:1/erc20:0x87Dd56068Af560B0D8472C4EF41CB902FCbF5ebE",
            "seen_description": "Querying curve pools"
        }
    }

::

   {
        "type": "new_token_detected",
        "data": {
            "token_kind": "solana",
            "token_identifier": "solana/token:EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        }
    }


- ``token_kind`` Indicates what kind of token was detected. Either `evm` or `solana`.
- ``seen_tx_reference``: A transaction hash in the same chain as the token in which the token was first seen.
- ``seen_description``: A description of the action in which the token was first seen and added to the DB. For example, querying curve pools, querying yearn pools etc.
- ``is_ignored`` (Optional): If it is set the backend has marked automatically the asset as ignored for the user.


Missing API Key
=======================

Having API keys for some services (such as etherscan) is crucial for rotki to work. So sometimes we might specifically prompt the user to add an API key for a service. In that case we send a websocket message to the frontend.

::

    {
        "type": "missing_api_key",
        "data": {
            "service": "etherscan",
            "location": "optimism"
        }
    }


- ``service``: Service for which an API key is needed.
- ``location``: For services like etherscan that require different API keys for different locations this is the location for which the API key is needed. If a service does not require a location then this key will be missing.
- ``reason`` (Optional): ``key_not_usable`` if a key is configured but the service rejected it. Missing if there is no key.


Gnosis Pay and Monerium sign in
===============================

Sent when the user has to sign in to Gnosis Pay (``gnosispay_sessionkey_expired``) or Monerium (``monerium_sessionkey_expired``) for their data to be queried.

::

    {
        "type": "gnosispay_sessionkey_expired",
        "data": {
            "error": "Please sign in with GnosisPay again to refresh your data",
            "reason": "expired",
            "reminder": false
        }
    }


- ``error``: The message to show to the user
- ``reason``: ``expired`` if the session stopped working, ``not_connected`` if the user never signed in
- ``reminder``: Whether this repeats something the user may already know


No available indexers
=======================

Sent once per chain and session when no transaction indexer can serve a chain, so the transaction queries for it are skipped.

::

    {
        "type": "no_available_indexers",
        "data": {
            "chain": "base",
            "reason": "etherscan_paid_key_required"
        }
    }


- ``chain``: The chain for which no indexer is available.
- ``reason`` (Optional): Present when the cause is known. ``etherscan_paid_key_required`` means etherscan refused the chain for the configured key, which happens on the chains its free tier does not cover, and the other indexers could not serve it either. A paid etherscan API key resolves it. ``blockscout_or_paid_etherscan_key_required`` means the same, but a blockscout API key resolves it too. ``blockscout_incomplete_response`` means that blockscout returned incomplete data for the query.


Query transactions
=========================

While querying transactions the backend sends ws messages giving status updates. There are different schemas depending on the type of transactions being queried. This is specified by the `subtype` key which can have a value of `evm`, `bitcoin` or `solana`.

For EVM transactions:

::

    {
        "type": "transaction_status",
        "data": {
            "address": "0x123...",
            "chain": "optimism",
            "subtype": "evm",
            "period": [1600000000, 1700000000],
            "status": "querying_transactions"
        }
    }


- ``address``: The EVM address being queried for transactions.
- ``chain``: The EVM chain for which transactions are being queried.
- ``subtype``: Labels which type of transaction status message this is. Will be `evm` for EVM transactions.
- ``period``: The time range that is being queried.
- ``status``: Either `querying_transactions_started`, `querying_transactions`, `querying_internal_transactions`, `querying_evm_tokens_transactions`, `querying_transactions_finished`, or `querying_transactions_failed`. Every query ends with either `querying_transactions_finished` or `querying_transactions_failed`. The latter is sent when not everything could be queried, for example because every indexer failed, and the address is then retried by the next query.

For Bitcoin transactions:

::

    {
        "type": "transaction_status",
        "data": {
            "addresses": ["bc1q...", "bc1q..."],
            "chain": "btc",
            "subtype": "bitcoin",
            "status": "querying_transactions_started"
        }
    }


- ``addresses``: The list of Bitcoin addresses being queried for transactions.
- ``chain``: The chain for which transactions are being queried. Will be `btc` for Bitcoin transactions.
- ``subtype``: Labels which type of transaction status message this is. Will be `bitcoin` for Bitcoin transactions.
- ``status``: Either `querying_transactions_started`, `querying_transactions_finished`, `decoding_transactions_started`, or `decoding_transactions_finished`.

For Solana transactions:

::

    {
        "type": "transaction_status",
        "data": {
            "address": "updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM",
            "chain": "solana",
            "subtype": "solana",
            "period": [1600000000, 1700000000],
            "status": "querying_transactions_started"
        }
    }


- ``address``: The Solana address being queried for transactions.
- ``chain``: Always `solana`.
- ``subtype``: Labels which type of transaction status message this is. Will be `solana` for Solana transactions.
- ``period``: The time range that is being queried.
- ``status``: Either `querying_transactions_started` or `querying_transactions_finished`.


Query new history events
=========================

In addition to history from evm transactions we need to query events from exchanges, eth staking events etc. The backend will emit a ws message as the following when such a query starts.

::

    {
        "type": "history_events_status",
        "data": {
            "status": "querying_events_started",
            "location": "kraken",
            "event_type": "history_query",
            "name": "My kraken exchange"
        }
    }


- ``status``: Can be either `querying_events_started`, `querying_events_finished`, `querying_events_status_update`. Each pair of events is triggered per exchange instance if the location is an exchange.
- ``event_type``: Labels the type of events being queried. Valid values are: ``history_query``.
- ``location`` (Optional): When the same ``event_type`` can be queried in multiple locations this helps to differentiate them.
- ``name`` (Optional): If multiple appearances of the same location are possible it will differentiate each one of them.

Finally the backend provides more granular information to know what interval of time is getting queried for certain locations.

::

    {
        "type": "history_events_status",
        "data": {
            "status": "querying_events_status_update",
            "location": "kraken",
            "event_type": "history_query",
            "name": "My kraken exchange",
            "period": [0, 1682100570]
        }
    }


- ``event_type``: Labels the type of events being queried. Valid values are: ``history_query``.
- ``location``(Optional): When the same ``event_type`` can be queried in multiple locations this helps to differentiate them.
- ``name`` (Optional): If multiple appearances of the same location are possible it will differentiate each one of them.
- ``period``: Time range that is being queried.


Request a refresh of balances
=============================

If at some point backend detects that balances need to be refreshed, it will send this message to the frontend.

::

    {
        "type": "refresh_balances",
        "data": {
            "type": "blockchain_balances",
            "blockchain": "optimism"
        }
    }


- ``type``: Balances section that needs a refresh. Valid values are: ``blockchain_balances``.
- ``blockchain``: Returned only for section: ``blockchain_balances``. The blockchain for which balances need to be refreshed. Valid values are: ``optimism``, ``eth``.


Historical balance processing completed
=======================================

When a historical balance processing run finishes, the backend sends this message so the frontend can reload anything derived from the historical balances, such as the balance overlay on the history events page and the data issues list. It is sent after the run's bridge issue detection and cache finalization, and also when the run had no events to process. It is not sent when a run is skipped because another one is already in progress.

::

    {
        "type": "historical_balance_processing_completed",
        "data": {}
    }


Current balance detection completed
===================================

When a run comparing the balances derived from history events with the cached chain balances ends, the backend sends this message so the frontend can reload the data issues list, which the run may have added mismatches to or resolved them in. It is sent whether the run finished, failed or was cancelled, since it may have changed issues before stopping.

::

    {
        "type": "current_balance_detection_completed",
        "data": {}
    }


Premium Database Upload Progress
========================================

When the backend uploads a premium user DB messages of this type are sent to notify the frontend of the progress.

::

    {
        "type": "database_upload_progress",
        "data": {
            "type": "uploading",
            "current_chunk": 1,
            "total_chunks": 4
        }
    }


- ``type``: Which part of the upload process is currently in progress. Valid values are: ``compressing``, ``encrypting``, and ``uploading``. Only ``uploading`` has any other data included.
- ``current_chunk``: The index of the current chunk being uploaded.
- ``total_chunks``: The total number of chunks to be uploaded.


Premium Database Upload result
========================================

Whenever the backend attempts to upload a premium user DB there can be various reasons it did not upload. Either errors (non-actionable) or safety limits (actionable -- can be force pushed).  We use this websocket message to communicate to the frontend.

::

    {
        "type": "database_upload_result",
        "data": {
            "uploaded": false,
            "actionable": true,
            "message": "Remote database bigger than the local one"
        }
    }


- ``uploaded``: A boolean, denoting if the premium database upload happened or not.
- ``actionable``: If ``uploaded`` is false, then this explains if the reason it did not upload is something actionable that could be solved by force pushing. If True, then
  that means it failed to upload for something like remote database being more recent than local or bigger than local etc. If false it's a bad error like "could not contact the server" in which case force pushing won't help.
- ``message``: If ``uploaded`` is false, then this is a user facing message to explain why. IF ``uploaded`` is true this will be ``null``.

An automatic upload that cannot start because the premium plan could not be queried from the rotki server is reported too, with ``actionable`` false. Such an attempt is retried hourly, like any other.


New accounting rule conflict
============================

When we pull new rules from the remote repository and there are conflicts in the accounting rules we emit one ws message per conflict with

::

    {
        "type":"accounting_rule_conflict",
        "data":{"num_of_conflicts": 1}
    }


- ``num_of_conflicts``: Number of conflicts found during the processing of accounting rules.


Transaction decoding process
============================

When the endpoint to start the task for decoding undecoded transactions is queried we send ws messages to inform about the progress.

::

    {
        "type": "progress_updates",
        "data": {"chain":"ethereum", "total":2, "processed":0, "subtype":"undecoded_transactions"}
    }


- ``subtype``: Set to "undecoded_transactions" to identify transaction decoding progress
- ``chain``: Chain where the task is decoding transactions.
- ``total``: Total number of transactions that will be decoded.
- ``processed``: The total number of transactions that have already been decoded.

The backend will send a ws message at the beginning before decoding any transaction and another at the end of the task. Every 10 decoded transactions it will also update the status.


Calendar reminders
============================

When a reminder for a calendar event is processed we emit a message with the following format. The reminder is then deleted.

::

    {
        "data":{
            "identifier":2,
            "name":"CRV unlock",
            "description":"Unlock date for CRV",
            "timestamp":1713621899,
            "auto_delete":false,
            "reminder": {"identifier": 1, "event_id": 2, "secs_before": 900, "acknowledged": false}
        },
        "type":"calendar_reminder"
    }


- ``data``: Contains the information of the calendar event, that is: identifier, name, description, timestamp, address, blockchain, counterparty, color and auto_delete, plus the ``reminder`` that was triggered.


Protocol cache updates
============================

Whenever a protocol cache is being updated for protocols like Curve, Convex, Gearbox, [Velo/Aero]drome, etc., Messages are emitted every 5 seconds to notify the progress of it.

::

    {
        "data": {
            "subtype":"protocol_cache_updates",
            "protocol":"curve",
            "chain":"ethereum",
            "processed": 324,
            "total":3042
        },
        "type":"progress_updates"
    }


- ``subtype``: Set to "protocol_cache_updates" to identify protocol cache update progress
- ``protocol``: The protocol being updated (e.g., "curve", "convex", "gearbox")
- ``chain``: The blockchain on which the protocol cache is being updated
- ``processed``: Number of items processed so far
- ``total``: Total number of items to process


Unknown asset on exchange
============================

If an unknown asset is encountered on an exchange we emit a message with the following format.

::

    {
        "type": "exchange_unknown_asset",
        "data": {
            "location": "bybit",
            "name": "Bybit 1",
            "identifier": "ENA",
            "details": "balance query"
        }
    }


- ``location``: Exchange where the asset was found.
- ``name``: Differentiates between multiple instances of the same exchange.
- ``identifier``: Asset identifier of the unknown asset.
- ``details``: Details about what type of event was being processed when the unknown asset was encountered.


CSV Import Results
=======================

When importing CSV data from various sources, progress updates are sent to inform about the import status and any issues encountered. The format is as follows:

::

    {
        "type": "progress_updates",
        "data": {
            "source_name": "Cointracking",
            "subtype": "csv_import_result",
            "total": 12,
            "processed": 7,
            "messages": [
                {
                    "msg": "Not importing ETH Transactions from Cointracking.",
                    "rows": [1, 2],
                    "is_error": true
                },
                {
                    "msg": "Unknown asset ADS.",
                    "rows": [9],
                    "is_error": true
                }
            ]
        }
    }


- ``subtype``: Set to "csv_import_result" to identify CSV import progress
- ``source_name``: Name of the source from which the CSV is being imported
- ``total``: Total number of rows to be processed in the CSV
- ``processed``: Number of rows that have been processed so far
- ``messages``: Array of message objects containing:
  - ``msg``: Description of the import status or error
  - ``rows``: Array of row numbers affected by this message
  - ``is_error``: Boolean indicating if this message represents an error condition


EVM CSV import progress
=======================

An explorer import reports the number of unique transactions checked before each batch.
The ``fetching`` phase covers cache checks and RPC lookups. The ``decoding`` phase covers
accepted parents and starts its own count. These messages contain no address or file names.
Use the import task result for final row counts and failed hashes.

.. code-block:: json

    {
        "type": "progress_updates",
        "data": {
            "subtype": "evm_csv_import",
            "phase": "fetching",
            "processed": 25,
            "total": 40
        }
    }

Historical Price Query Status
=================================

During historical price queries, progress updates are sent to track the status of the price data retrieval. The format is:

::

    {
        "type": "progress_updates",
        "data": {
            "total": 100,
            "processed": 45,
            "subtype": "historical_price_query_status"
        }
    }


- ``total``: Total number of time intervals to query
- ``processed``: Number of intervals that have been processed so far
- ``subtype``: Set to "historical_price_query_status" to identify historical price query progress


Liquity staking status
=======================

Liquity staking has several products whose price needs to be remotely queried. The progress of these queries can be followed by

::

    {
        "type": "progress_updates",
        "data": {
            "total": 4,
            "processed": 1,
            "subtype": "liquity_staking_query"
        }
    }


- ``total``: Total number of products that the staking logic has to check.
- ``processed``: Number of products queried.
- ``subtype``: Set to "liquity_staking_query" to identify liquity staking queries.


Staking events query status
============================

The ETH withdrawals and block productions queries report their progress, and any beaconcha.in rate limit they are waiting out, with:

::

    {
        "type": "progress_updates",
        "data": {
            "total": 15,
            "processed": 4,
            "query_type": "block_productions",
            "waiting_seconds": 2,
            "subtype": "staking_events_query"
        }
    }


- ``total``: Number of validators for block productions, or of withdrawal addresses for withdrawals.
- ``processed``: How many of them have been processed.
- ``query_type``: Either "block_productions" or "eth_withdrawals", as given to the online events query.
- ``waiting_seconds``: Seconds the query waits for beaconcha.in's rate limit before its next request. ``null`` when it is not waiting, including the frame sent once a wait is over.
- ``subtype``: Set to "staking_events_query" to identify staking events queries.


Async prices queries
======================

Kraken and Liquity query prices for historical events and they report the status using the following structure sent after processing some number of events:

::

    {
        "type": "progress_updates",
        "data": {
            "total": 220,
            "processed": 190,
            "subtype": "stats_price_query",
            "counterparty": "liquity"
        }
    }


- ``total``: Total number of history events that need their price queried.
- ``processed``: Number of events processed.
- ``subtype``: Set to "stats_price_query" to identify prices queries for statistics.
- ``counterparty``: What the events being priced belong to, `kraken` or `liquity`.


Multiple timestamp price queries
=================================

Track the progress for when we need to query prices at multiple timestamps.

::

    {
        "type": "progress_updates",
        "data": {
            "total": 6,
            "processed": 5,
            "subtype": "multiple_prices_query_status"
        }
    }


- ``total``: Total number of combinations asset-price that will be queried.
- ``processed``: Number of prices queried.
- ``subtype``: Set to "multiple_prices_query_status" to identify prices queries.


Solana Tokens Manual Migration
=================================

Solana tokens that require manual migration by the user.

::

    {
        "type": "solana_tokens_migration",
        "data": {
            "identifiers": ["HODL", "TRUMP"]
        }
    }


- ``identifiers``: Asset identifiers that need to manually migrated to solana tokens.


Binance Missing Market Pairs
=================================

Trades were queried from a binance exchange, but no market pairs are selected to query.

::

    {
        "type": "binance_pairs_missing",
        "data": {
            "identifier": "3f0c2b9e5d6a4c1b8e7f9a0d2c4b6e8f",
            "location": "binance",
            "name": "Binance 1"
        }
    }


- ``identifier``: The identifier of the exchange connection, as ``/exchanges`` addresses it.
- ``location``: Location of the binance exchange. Either ``binance`` or ``binanceus``
- ``name``: Name of the exchange.


Premium Status Update
=================================

Sent when the premium subscription status changes, such as activation, deactivation, or expiration.

::

    {
        "type": "premium_status_update",
        "data": {
            "is_premium_active": false,
            "expired": false,
            "reason": "Device limit of 4 exceeded"
        }
    }


- ``is_premium_active``: Whether premium features are currently active
- ``expired``: Whether the premium subscription has expired
- ``reason``: Only included when device limit is exceeded. Contains the device limit error message.


Unmatched Asset Movements
=================================

Sent when the periodic event processing task is unable to find corresponding events for some asset movements.

::

    {
        "type": "unmatched_asset_movements",
        "data": {"count": 2}
    }


- ``count``: Total number of asset movements that could not be matched.


Unmatched Bridge Transactions
=================================

Sent when the bridge matching task is unable to find the counterpart leg for some
cross-chain bridge events. The count includes both source chain deposits awaiting
their destination leg and destination chain withdrawals whose source leg is unknown.

::

    {
        "type": "unmatched_bridge_transactions",
        "data": {"count": 2}
    }


- ``count``: Total number of bridge events that could not be matched.


Internal Transaction Conflict Fixed
====================================

Sent when the internal transaction conflict repull task marks a conflict as fixed.

::

    {
        "type": "internal_tx_fixed",
        "data": {
            "chain": "ethereum",
            "tx_hash": "0xabc123..."
        }
    }


- ``chain``: EVM chain name where the fixed transaction belongs.
- ``tx_hash``: Transaction hash of the fixed internal transaction conflict.


Historical Balance Processing Progress
=========================================

Sent during historical balance processing to track progress. This runs as a periodic task that processes all history events chronologically to compute running balances.

::

    {
        "type": "progress_updates",
        "data": {
            "subtype": "historical_balance_processing",
            "total": 5000,
            "processed": 2500,
            "phase": "balances"
        }
    }


- ``subtype``: Set to "historical_balance_processing" to identify balance processing progress
- ``total``: Total number of events to process
- ``processed``: Number of events processed so far
- ``phase``: The pass being counted, ``balances`` or ``cost_basis``. Each pass counts from zero over its own events.


Data Issue Remediation
=================================

Sent when the periodic data-issue remediation job starts and when it ends.

The current strategy previews customized transactions associated with negative balances
and records diagnostic comparisons without changing the saved events. Completion refreshes
the issues inbox; it does not imply that an issue was resolved.

::

    {
        "type": "progress_updates",
        "data": {
            "subtype": "data_issue_remediation",
            "phase": "running"
        }
    }

::

    {
        "type": "progress_updates",
        "data": {
            "subtype": "data_issue_remediation",
            "phase": "completed"
        }
    }


- ``subtype``: Set to ``data_issue_remediation`` to indicate that automatic data-issue remediation is running.
- ``phase``: ``running`` once when the job starts, and ``completed`` once when it ends. ``completed`` is also sent when the run fails or is cancelled.
- ``strategy`` and ``issue_id`` are present for automatic balance checks. Each check sends
  ``running`` and ``completed`` with strategy ``balance_divergence`` and the numeric issue ID.
  When a batch saves at least one attempt, a final ``completed`` message with the same
  strategy and no ``issue_id`` signals that the inbox should refresh once for the batch.


Data Issues Removed
=================================

Sent when assets were detected as spam and ignored, and that removed their data issues, so the frontend can reload the data issues list.

::

    {
        "type": "data_issues_removed",
        "data": {
            "assets": ["eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"]
        }
    }


- ``assets``: Identifiers of the assets that were ignored.


Negative Balance Detected
=================================

Sent when historical balance processing detects a negative balance for an asset, which indicates missing or incorrect events.

::

    {
        "type": "negative_balance_detected",
        "data": {
            "event_identifier": 12345,
            "group_identifier": "0xabc123...",
            "asset": "eip155:1/erc20:0x6B175474E89094C44Da98b954EesdedfFE3F46F5D",
            "bucket": {
                "asset": "eip155:1/erc20:0x6B175474E89094C44Da98b954EesdedfFE3F46F5D",
                "protocol": "aave-v3",
                "location": "ethereum",
                "location_label": "0x1234..."
            },
            "balance_before": "100.5",
            "last_run_ts": 1672531200
        }
    }


- ``event_identifier``: Database identifier of the event that caused the negative balance
- ``group_identifier``: Group identifier (usually transaction hash) of the problematic event
- ``asset``: Asset identifier that went negative
- ``bucket``: Object identifying where the balance is tracked, containing:
    - ``asset``: The asset identifier
    - ``protocol``: The DeFi protocol if funds are deposited there (e.g., 'aave-v3'), or ``null`` for wallet balances
    - ``location``: The blockchain/exchange location (e.g., 'ethereum', 'kraken')
    - ``location_label``: The specific address or account label, or ``null``
- ``balance_before``: The balance before processing the event that caused it to go negative
- ``last_run_ts``: Unix timestamp of the last successful historical balance processing run, or ``null`` if this is the first run


Price Oracle Penalized
=================================

Sent when a price oracle is set aside for the oracle penalty duration. Price queries skip it until the penalty expires and a short probe shows it answers again.

::

    {
        "type": "oracle_penalized",
        "data": {
            "oracle": "coingecko",
            "reason": "timeout",
            "penalty_duration": 1800
        }
    }


- ``oracle``: Name of the penalized oracle, e.g. ``coingecko``, ``defillama``, ``cryptocompare``, ``alchemy``, ``moralis``
- ``reason``: ``timeout`` when the oracle stopped answering requests, ``errors`` when it failed as many times in a row as the oracle penalty threshold setting allows
- ``penalty_duration``: Seconds the oracle is skipped for, as set by the oracle penalty duration setting


Background task status
======================

Sent when a task of the background task manager starts or ends. Tasks started by an API request are not reported. Upkeep tasks, which have the kind ``other``, are only reported if they fail with an ``error``. The message is only sent to clients that are connected at that moment, so a client that reconnects should read the ``running_tasks`` of the periodic data endpoint to learn what is currently running. The exception is a failure with an ``error``, which is held for the next client, with repeats of a task name and subject held once with a count, whatever the ``count`` in their subject.

::

    {
        "type": "background_task_status",
        "data": {
            "id": 12,
            "kind": "evm_transactions",
            "name": "Query ethereum transactions for 0x...",
            "started_at": 1572345800,
            "status": "failed",
            "subject": {"chain": "eth", "address": "0x..."},
            "error": "Failed to query the indexer"
        }
    }


- ``id``: Identifies the task, since two tasks can share a name and start time. Restarts when the backend does and wraps around at 2**32.
- ``kind``: What the task works on. One of ``calendar_sync``, ``data_updates``, ``db_upload``, ``eth_staking``, ``evm_accounts_detection``, ``evm_receipts``, ``evm_transactions``, ``exchange_history``, ``gnosis_pay_events``, ``historical_balances``, ``monerium_orders``, ``snapshot_balances``, ``transaction_decoding``, ``xpub_derivation`` or ``other``.
- ``name``: The name of the task, in English and only meant for logs and tasks of kind ``other``
- ``started_at``: Unix timestamp at which the task was spawned
- ``status``: One of ``started``, ``finished``, ``failed`` or ``cancelled``
- ``subject``: The structured values of what the task works on, empty if the kind has none. ``chain`` and ``address`` for ``evm_transactions``, ``chain`` and ``count`` for ``evm_receipts`` and ``transaction_decoding``, ``location`` (for a bank, its connector) and ``name`` for ``exchange_history`` and ``chain`` for ``xpub_derivation``.
- ``error`` [Optional]: Why the task failed. Only set when ``status`` is ``failed`` and the failure is treated as an error.
