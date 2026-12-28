rotki REST API
##################################################
.. toctree::
  :maxdepth: 2


Introduction
*************

When the rotki backend runs it exposes an HTTP Rest API that is accessed by either the electron front-end or a web browser. The endpoints accept and return JSON encoded objects. All queries have the following prefix: ``/api/<version>/`` where ``version`` is the current version. The current version at the moment is ``1``.


Request parameters
********************

All endpoints that take parameters accept a json body with said parameters. If the request is a ``GET`` request then it also accepts query parameters since for multiple implementations a JSON body will not work.

Response Format
*****************

All endpoints have their response wrapped in the following JSON object

::

    {
        "result": 42,
        "message": ""
    }


In the case of a successful response the ``"result"`` attribute is populated and is not ``null``. The message is almost always going to be empty but may in some cases also contain some informational message.

::

    {
        "result": null,
        "message": "An error happened",
        "cause": "network"
    }

In the case of a failed response the ``"result"`` attribute is usually ``null`` and the ``"message"`` attribute will optionally contain information about the error. A few failures hand data back in ``"result"`` next to the error, as documented on their endpoints.

A failed response also carries a ``"cause"``, which says why it failed and so whether retrying can help. The HTTP status code says how the request failed, but not that: a ``502`` is both an unreachable remote and a rejected API key. A successful response carries no ``"cause"``. The causes are:

- ``network``: a remote could not be reached, or did not answer in time. Retrying can help.
- ``rate_limited``: a remote asked rotki to slow down. Retrying after a wait can help.
- ``auth``: credentials are missing, rejected or expired.
- ``remote_rejected``: a remote was reached and refused the request.
- ``bad_data``: a remote answered with something rotki could not read.
- ``invalid_input``: the request was malformed or out of range.
- ``not_found``: the thing the request names does not exist.
- ``conflict``: the current state does not allow the request.
- ``forbidden``: the request needs premium, exceeds its limits, or comes from a foreign origin.
- ``unsupported``: rotki does not support this yet, or the configured services cannot serve it.
- ``local_db``: rotki's own stored data is inconsistent or could not be written.
- ``internal``: an invariant broke. Only a bug report can help.
- ``cancelled``: the task was stopped by the user or a logout. Not a failure to show.

Async Queries
==============

Some endpoint queries can accept the argument ``"async_query": true``. When that is done the query is no longer synchronous but will instead immediately return a task id in the following format::

  {
      "result": {"task_id": 10},
      "message": ""
  }

The consumer of the API can later query the `ongoing backend task endpoint <#query-the-result-of-an-ongoing-backend-task>`_ with that id and obtain the outcome of the task when it's ready.
Please remember that if you send the ``"async_query": true`` parameter as the body of a ``GET`` request you also have to set the content type header to ``Content-Type: application/json;charset=UTF-8``.

Endpoints
***********

In this section we will see the information about the individual endpoints of the API and a detailed explanation of how each one can be used to interact with rotki.

Colibri endpoints
=================

.. note::
   Endpoints in this section are served by Colibri (Rust service), not the Python backend.
   They do not use the ``/api/(version)/`` prefix.

Getting or modifying Colibri configuration
------------------------------------------

.. http:get:: /settings/configuration

   Doing a ``GET`` on this Colibri endpoint returns runtime configuration values for the Rust service.
   This endpoint does not use the ``/api/(version)/`` prefix.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /settings/configuration HTTP/1.1
      Host: localhost:4343

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "loglevel": {
                  "value": "INFO",
                  "is_default": true
              }
          },
          "message": ""
      }

   :resjson object loglevel: The current logging level of Colibri.
   :resjson string value: Value used for the configuration.
   :resjson bool is_default: ``true`` if the setting uses Colibri's default value and ``false`` otherwise.

   :statuscode 200: Querying of the Colibri configuration was successful.

.. http:put:: /settings/configuration

   Doing a ``PUT`` on this Colibri endpoint modifies Colibri's log level at runtime.
   This endpoint does not use the ``/api/(version)/`` prefix.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /settings/configuration HTTP/1.1
      Host: localhost:4343
      Content-Type: application/json

      {
          "loglevel": "TRACE"
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "loglevel": {
                  "value": "TRACE",
                  "is_default": false
              }
          },
          "message": ""
      }

   :reqjson string loglevel: The logging level to set. Must be one of: ``TRACE``, ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR``, ``CRITICAL``, ``OFF``.

   :statuscode 200: Colibri configuration was successfully updated.
   :statuscode 400: Provided ``loglevel`` is not supported.
   :statuscode 500: Internal Colibri error.

Checking that Colibri is up
---------------------------

.. http:get:: /health

   Doing a ``GET`` on this Colibri endpoint tells whether the service is up.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /health HTTP/1.1
      Host: localhost:4343

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: text/plain; charset=utf-8

      healthy

   :statuscode 200: Colibri is up.

Unlocking and closing the user database
---------------------------------------

.. http:post:: /user

   Doing a ``POST`` on this Colibri endpoint opens the database of a user, which has to exist already.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /user HTTP/1.1
      Host: localhost:4343
      Content-Type: application/json;charset=UTF-8

      {"username": "john", "password": "supersecurepassword"}

   :reqjson string username: The name of the user.
   :reqjson string password: The password of the user.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure.

   :statuscode 200: The database is unlocked.
   :statuscode 400: The database is already unlocked, does not exist or the password is wrong.

.. http:post:: /user/logout

   Doing a ``POST`` on this Colibri endpoint closes the database of the user. It answers once the file is released.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /user/logout HTTP/1.1
      Host: localhost:4343

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure.

   :statuscode 200: The database is closed.
   :statuscode 400: The database is not unlocked.
   :statuscode 500: The database could not be closed.


Query oracle prices
-------------------

.. http:get:: /prices/oracle

   Doing a ``GET`` on this endpoint returns rows from the global ``price_history`` table.
   Results are ordered by ``timestamp DESC, from_asset, to_asset, source_type``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /prices/oracle?from_asset=ETH&to_asset=USD&source_type=defillama&from_timestamp=1700000000&to_timestamp=1800000000&limit=50&offset=0 HTTP/1.1
      Host: localhost:4343

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "entries": [
                  {
                      "from_asset": "ETH",
                      "to_asset": "USD",
                      "source_type": "defillama",
                      "timestamp": 1700000100,
                      "price": "2012.42"
                  }
              ],
              "entries_found": 1,
              "entries_total": 3,
              "entries_limit": -1
          },
          "message": ""
      }

   :query string[optional] from_asset: Filter by ``price_history.from_asset``
   :query string[optional] to_asset: Filter by ``price_history.to_asset``
   :query string[optional] source_type: Price oracle/source filter. Accepted values are db chars ``A``..``I`` and ``M`` (case-insensitive) or oracle names ``manual``, ``coingecko``, ``cryptocompare``, ``fiat`` (preferred), ``xratescom`` (legacy alias), ``manualcurrent``/``manual_current``, ``defillama``, ``uniswap2``/``uniswapv2``, ``uniswap3``/``uniswapv3``, ``alchemy``, ``ecb``. ``blockchain`` is rejected because it is not stored in ``price_history``.
   :query integer[optional] from_timestamp: Inclusive lower bound for ``timestamp``
   :query integer[optional] to_timestamp: Inclusive upper bound for ``timestamp``
   :query integer[optional] limit: Number of rows to return. Defaults to ``100``.
   :query integer[optional] offset: Pagination offset. Defaults to ``0``.

   :resjson list result.entries: A list of matching ``price_history`` rows.
   :resjson string from_asset: The source asset identifier.
   :resjson string to_asset: The quote asset identifier.
   :resjson string source_type: Oracle source name (``manual``, ``coingecko``, ``cryptocompare``, ``fiat``, ``manualcurrent``, ``defillama``, ``uniswapv2``, ``uniswapv3``, ``alchemy``, ``ecb``).
   :resjson integer timestamp: UNIX timestamp in seconds.
   :resjson string price: Price stored as string.
   :resjson int result.entries_found: The number of entries matching the requested supplied filters.
   :resjson int result.entries_total: The total number of entries in the database, ignoring any filters or pagination.
   :resjson int result.entries_limit: The limit of entries that can be returned. Since this is a free endpoint this is always ``-1``.

   :statuscode 200: Query was successful.
   :statuscode 400: Invalid ``source_type`` value.
   :statuscode 500: Internal Colibri error.

Checking if assets have oracle prices
-------------------------------------

.. http:post:: /prices/oracle/existence

   Doing a ``POST`` on this Colibri endpoint returns whether the global database has a price from an oracle for each of the given assets.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /prices/oracle/existence HTTP/1.1
      Host: localhost:4343
      Content-Type: application/json;charset=UTF-8

      {"identifiers": ["EUR", "ETH"]}

   :reqjson list[string] identifiers: The identifiers of the assets to check.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"EUR": true, "ETH": false},
          "message": ""
      }

   :resjson object result: Maps each identifier to whether it has a price.

   :statuscode 200: Prices successfully checked.
   :statuscode 500: Internal Colibri error.

Getting asset mappings
----------------------

.. http:post:: /assets/mappings

   Doing a ``POST`` on this Colibri endpoint returns the details of the given assets and NFTs, and of the collections they belong to. Unknown identifiers are left out.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /assets/mappings HTTP/1.1
      Host: localhost:4343
      Content-Type: application/json;charset=UTF-8

      {"identifiers": ["eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"]}

   :reqjson list[string] identifiers: The identifiers of the assets to look up.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "assets": {
                  "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F": {
                      "name": "Multi Collateral Dai",
                      "symbol": "DAI",
                      "asset_type": "evm token",
                      "collection_id": "23",
                      "evm_chain": "ethereum",
                      "coingecko": "dai",
                      "cryptocompare": "DAI"
                  }
              },
              "asset_collections": {
                  "23": {
                      "name": "Multi Collateral Dai",
                      "symbol": "DAI",
                      "main_asset": "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"
                  }
              }
          },
          "message": ""
      }

   :resjson object assets: Maps each identifier to the details of the asset. Attributes without a value are left out.
   :resjson object asset_collections: Maps the identifier of each collection to its name, symbol and main asset.

   :statuscode 200: Assets successfully queried.
   :statuscode 400: The database could not be queried.

Getting the assets of a collection
----------------------------------

.. http:get:: /assets/collections

   Doing a ``GET`` on this Colibri endpoint returns the assets of a collection.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /assets/collections?collection_id=1 HTTP/1.1
      Host: localhost:4343

   :query int collection_id: The identifier of the collection.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              "eip155:1/erc20:0x111111111117dC0aa78b770fA6A738034120C302",
              "eip155:137/erc20:0x9c2C5fd7b07E95EE044DDeba0E97a665F142394f"
          ],
          "message": ""
      }

   :resjson list[string] result: The identifiers of the assets.

   :statuscode 200: Assets successfully queried.
   :statuscode 500: Internal Colibri error.

Getting the ignored assets
--------------------------

.. http:get:: /assets/ignored

   Doing a ``GET`` on this Colibri endpoint returns the assets that the user ignores.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /assets/ignored HTTP/1.1
      Host: localhost:4343

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"],
          "message": ""
      }

   :resjson list[string] result: The identifiers of the ignored assets.

   :statuscode 200: Ignored assets successfully queried.
   :statuscode 400: The database could not be queried, for example because it is not unlocked.

Getting asset icons
-------------------

.. http:get:: /assets/icon

   Doing a ``GET`` on this Colibri endpoint returns the icon of an asset, or the one of its collection if it has none. It only reads local icons: use ``HEAD`` to have a missing one downloaded.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /assets/icon?asset_id=ETH HTTP/1.1
      Host: localhost:4343

   :query string asset_id: The identifier of the asset.
   :query string match_header: Optional. The MD5 hash of the icon that the client already has.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: image/png

   :statuscode 200: The data of the icon.
   :statuscode 304: The icon still has the hash given in ``match_header``.
   :statuscode 404: There is no icon for the asset.

.. http:head:: /assets/icon

   Doing a ``HEAD`` on this Colibri endpoint checks if the icon of an asset exists and starts downloading it if it does not.

   :query string asset_id: The identifier of the asset.
   :query bool force_refresh: Optional. Whether to download the icon again even if it exists.

   :statuscode 200: The icon exists.
   :statuscode 202: The icon is being downloaded.
   :statuscode 404: No icon was found for the asset the last time it was queried.
   :statuscode 500: Internal Colibri error.


Querying all supported assets
-----------------------------

.. http:post:: /assets/all

   Doing a ``POST`` on this Colibri endpoint returns a paginated list of supported assets and their details.
   Note that ``PUT``, ``PATCH``, and ``DELETE`` on ``/api/(version)/assets/all`` remain on the Python backend.

   .. note::
      When filtering using ``evm_chain``, ``asset_type`` if provided must be ``evm token``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /assets/all HTTP/1.1
      Host: localhost:4343
      Content-Type: application/json;charset=UTF-8

      {
        "asset_type": "own chain",
        "limit": 15,
        "offset": 0
      }

   :reqjson int limit: Maximum number of records to return. Optional.
   :reqjson int offset: Offset from which to start returning records. Optional.
   :reqjson list[string] order_by_attributes: Single-element list with the attribute to order by (defaults to ``["name"]``). Optional.
   :reqjson list[bool] ascending: Single-element list indicating ascending (``true``) or descending (``false``) order. Optional.
   :reqjson string name: Asset name substring filter (also triggers Levenshtein relevance ranking). Optional.
   :reqjson string symbol: Asset symbol substring filter (also triggers Levenshtein relevance ranking). Optional.
   :reqjson string asset_type: Asset type filter (e.g. ``"own chain"``, ``"evm token"``, ``"fiat"``, ``"solana token"``, ``"hyperliquid token"``, ``"custom asset"``). Optional.
   :reqjson string asset_flag: Asset flag filter (e.g. ``"rebasing"``). Optional.
   :reqjson string evm_chain: EVM chain name filter (e.g. ``"ethereum"``, ``"optimism"``). Optional.
   :reqjson string address: Token contract address filter. Optional.
   :reqjson bool show_user_owned_assets_only: Return only user-owned assets. Defaults to ``false``. Optional.
   :reqjson bool show_whitelisted_assets_only: Return only whitelisted spam tokens. Defaults to ``false``. Optional.
   :reqjson string ignored_assets_handling: How to handle ignored assets: ``"none"`` (default), ``"exclude"``, or ``"show_only"``. Optional.
   :reqjson list[string] identifiers: List of asset identifiers to filter by. Optional.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "entries": [
                  {
                      "identifier": "DCR",
                      "is_rebasing": false,
                      "asset_type": "own chain",
                      "name": "Decred",
                      "symbol": "DCR",
                      "started": 1450137600,
                      "swapped_for": null,
                      "forked": null,
                      "cryptocompare": null,
                      "coingecko": null
                  }
              ],
              "entries_found": 1,
              "entries_total": 1000,
              "entries_limit": -1
          },
          "message": ""
      }

   :resjson list result.entries: A list of matching assets with their details.
   :resjson int result.entries_found: Total number of assets matching the filters.
   :resjson int result.entries_total: Total number of assets in ``global.db``.
   :resjson int result.entries_limit: Always ``-1``.
   :statuscode 200: Assets successfully queried.
   :statuscode 400: Invalid filter or ordering parameters.
   :statuscode 500: Internal Colibri error.

Search for assets (Levenshtein)
-------------------------------

.. http:post:: /assets/search/levenshtein

   Doing a ``POST`` on this Colibri endpoint searches assets (and optionally NFTs) by substring or address and ranks matches by Levenshtein distance, prioritizing fiat assets and native tokens.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /assets/search/levenshtein HTTP/1.1
      Host: localhost:4343
      Content-Type: application/json;charset=UTF-8

      {
        "value": "bitcoin",
        "limit": 50
      }

   :reqjson int limit: Maximum number of results to return. Required.
   :reqjson string value: Search keyword for name/symbol matching. Optional.
   :reqjson string address: Contract address to search for. Optional.
   :reqjson string evm_chain: EVM chain name filter. Optional.
   :reqjson string asset_type: Asset type filter. Optional.
   :reqjson string nft_handling: How to handle NFTs: ``"exclude"`` (default), ``"include"``, or ``"show_only"``. Optional.

   .. note::
      Either ``value`` or ``address`` must be provided when calling this endpoint.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {
                  "identifier": "BTC",
                  "name": "Bitcoin",
                  "symbol": "BTC",
                  "asset_type": "own chain"
              }
          ],
          "message": ""
      }

   :resjson list result: List of matching assets ordered by relevance.
   :statuscode 200: Assets successfully queried.
   :statuscode 400: Neither ``value`` nor ``address`` was provided, or invalid parameters.
   :statuscode 500: Internal Colibri error.

Estimate whether tokens are spam
--------------------------------

.. http:post:: /assets/spam/predict

   Doing a ``POST`` on this Colibri endpoint returns an advisory spam estimate for each of the given ERC20 tokens. It only uses local data: the token's metadata and, if a transaction is given, its saved receipt. Nothing is marked as spam.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /assets/spam/predict HTTP/1.1
      Host: localhost:4343
      Content-Type: application/json;charset=UTF-8

      {
        "tokens": [
          {
            "identifier": "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F",
            "tx_reference": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f"
          }
        ]
      }

   :reqjson list[object] tokens: The tokens to estimate, between 1 and 100.
   :reqjson string identifier: The identifier of the token.
   :reqjson string tx_reference: The hash of a transaction the token appeared in, used as context for the estimate. Optional.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F": {
                  "spam_probability": 0.02,
                  "flagged": false,
                  "threshold": 0.5,
                  "observed_signals": [
                      {"field": "context", "code": "max_token_transfers", "value": 1.0}
                  ],
                  "model_reasons": [
                      {"feature": "max_token_transfers", "value": 1.0, "probability_delta": -0.01}
                  ]
              }
          },
          "message": ""
      }

   :resjson object result: The estimate of each token, keyed by identifier. ``null`` for a token without an estimate: it is not a known ERC20 token, its local data can't be read, or it has neither a usable name nor symbol.
   :resjson float spam_probability: The estimated probability that the token is spam.
   :resjson bool flagged: Whether the model considers the token spam.
   :resjson float threshold: The decision threshold of the model.
   :resjson list[object] observed_signals: What was observed about the token. ``field`` is ``"name"``, ``"symbol"`` or ``"context"`` and ``code`` says what was seen, e.g. ``"url"``, ``"mixed_scripts"`` or ``"lookalike_symbol"``. ``value`` is only present for ``"max_token_transfers"`` and ``"mean_token_transfers"``.
   :resjson list[object] model_reasons: How much each ``feature``, with its ``value``, moved the probability (``probability_delta``).
   :statuscode 200: Estimates returned.
   :statuscode 400: The number of tokens is out of bounds, a field is empty, no user is logged in, or the local data could not be queried.

Handling user creation, sign-in, log-out and querying
=======================================================

.. http:get:: /api/(version)/users

   By doing a ``GET`` at this endpoint you can see all the currently existing users and see who if any is logged in. User directories named ``auto_backup_*``, which keep the data of a failed login or account creation for recovery, are not listed.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/users HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"john": "loggedin", "maria": "loggedout"},
          "message": ""
      }

   :resjson object result: The result of the users query. Each element has a username as a key and either ``"loggedin"`` or ``"loggedout"`` values
   :statuscode 200: Users query is successful
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/users

   By doing a ``PUT`` at this endpoint you can create a new user

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/users HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript
      Content-Type: application/json;charset=UTF-8

      {
            "name": "john",
            "password": "supersecurepassword",
            "premium_api_key": "dasdsda",
            "premium_api_secret": "adsadasd",
            "sync_database": true,
            "initial_settings": {
                "submit_usage_analytics": false
            }
      }

   :reqjson string name: The name to give to the new user
   :reqjson string password: The password with which to encrypt the database for the new user
   :reqjson string[optional] premium_api_key: An optional api key if the user has a rotki premium account.
   :reqjson string[optional] premium_api_secret: An optional api secret if the user has a rotki premium account.
   :reqjson bool[optional] sync_database: If set to true rotki will try to download a remote database for premium users if there is any.
   :reqjson object[optional] initial_settings: Optionally provide DB settings to set when creating the new user. If not provided, default settings are used. The default value for `submit_usage_analytics` is `True`.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "exchanges": [
                   {"location": "kraken", "name": "kraken1", "kraken_account_type": "starter"},
                   {"location": "poloniex", "name": "poloniex1"},
                   {"location": "binance", "name": "binance1"}
               ],
              "settings": {
                  "have_premium": true,
                  "version": 54,
                  "last_write_ts": 1571552172,
                  "premium_should_sync": true,
                  "include_crypto2crypto": true,
                  "last_data_upload_ts": 1571552172,
                  "ui_floating_precision": 2,
                  "taxfree_after_period": 31536000,
                  "balance_save_frequency": 24,
                  "include_gas_costs": true,
                  "ksm_rpc_endpoint": "http://localhost:9933",
                  "main_currency": "USD",
                  "date_display_format": "%d/%m/%Y %H:%M:%S %Z",
                  "last_balance_save": 1571552172,
                  "submit_usage_analytics": true,
                  "active_modules": ["makerdao_dsr", "makerdao_vaults", "aave"],
                  "current_price_oracles": ["cryptocompare", "coingecko"],
                  "historical_price_oracles": ["cryptocompare", "coingecko"],
                  "ssf_graph_multiplier": 2,
                  "non_syncing_exchanges": ["c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d"]
              }
          },
          "message": ""
      }

   :resjson object result: For successful requests, result contains the currently connected exchanges, and the user's settings. For details on the user settings refer to the `Getting or modifying settings`_ section.
   :statuscode 200: Adding the new user was successful
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: Another user is already logged in. User already exists. The name starts with ``auto_backup_``, which is reserved for the backups of failed logins. Given Premium API credentials are invalid. Permission error while trying to access the directory where rotki saves data.
   :statuscode 500: Internal rotki error

.. http:post:: /api/(version)/users/(username)

   By doing a ``POST`` at this endpoint, you can login to the user with ``username``.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/users/john HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "password": "supersecurepassword",
          "sync_approval": "unknown",
          "resume_from_backup": false
      }

   :reqjson string password: The password that unlocks the account
   :reqjson bool sync_approval: A string denoting if the user approved an initial syncing of data from premium. Valid values are ``"unknown"``, ``"yes"`` and ``"no"``. Should always be ``"unknown"`` at first and only if the user approves should a login with approval as ``"yes`` be sent. If he does not approve a login with approval as ``"no"`` should be sent. If there is the possibility of data sync from the premium server and this is ``"unknown"`` the login will fail with an appropriate error asking the consumer of the api to set it to ``"yes"`` or ``"no"``.
   :reqjson bool resume_from_backup: An optional boolean denoting if the user approved a resume from backup. This is used to handle the case where the encrypted user database is in a semi upgraded state during user login. If not given, the value defaults to ``false`` so if a semi upgraded database exists during login, the consumer of the api will receive a response with a status '300 Multiple Choices', an explanatory message and an empty result. If the value is ``true`` then the latest backup will be used and the login will proceed as usual.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "exchanges": [
                   {"location": "kraken", "name": "kraken1", "kraken_account_type": "starter"},
                   {"location": "poloniex", "name": "poloniex1"},
                   {"location": "binance", "name": "binance1"}
               ],
              "settings": {
                  "have_premium": true,
                  "version": 54,
                  "last_write_ts": 1571552172,
                  "premium_should_sync": true,
                  "include_crypto2crypto": true,
                  "last_data_upload_ts": 1571552172,
                  "ui_floating_precision": 2,
                  "taxfree_after_period": 31536000,
                  "balance_save_frequency": 24,
                  "include_gas_costs": true,
                  "ksm_rpc_endpoint": "http://localhost:9933",
                  "main_currency": "USD",
                  "date_display_format": "%d/%m/%Y %H:%M:%S %Z",
                  "last_balance_save": 1571552172,
                  "submit_usage_analytics": true,
                  "active_modules": ["makerdao_dsr", "makerdao_vaults", "aave"],
                  "current_price_oracles": ["cryptocompare", "coingecko"],
                  "historical_price_oracles": ["cryptocompare", "coingecko"],
                  "ssf_graph_multiplier": 2,
                  "non_syncing_exchanges": ["c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d"]
              }
          },
          "message": ""
      }

   :resjson object result: For successful requests, result contains the currently connected exchanges,and the user's settings. For details on the user settings refer to the `Getting or modifying settings`_ section.
   :statuscode 200: Logged in successfully
   :statuscode 300: This would be the response status in the following two cases:

        - There is an unfinished upgrade to the encrypted user database, and the login was sent with resume_from_backup set to ``false``. The consumer of the api can resend with resume_from_backup set to ``true``, so that the user will login using the latest backup of the encrypted database. In this case the response will contain an empty ``result`` key and an explanatory ``message`` on the message key.
        - Possibility of syncing exists and the login was sent with sync_approval set to ``"unknown"``. Consumer of api must resend with ``"yes"`` or ``"no"``. In this case the result will contain an object with a payload for the message under the ``result`` key and the message under the ``message`` key. The payload has the following keys: ``local_size``, ``remote_size``, ``local_last_modified``, ``remote_last_modified``.

   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: Provided password is wrong for the user or some other authentication error.
   :statuscode 409: User does not exist.  Another user is already logged in. There was a fatal error during the upgrade of the DB. Permission error while trying to access the directory where rotki saves data.
   :statuscode 500: Generic internal rotki error
   :statuscode 542: Internal rotki error relating to the database. Check message for more details.

.. http:patch:: /api/(version)/users/(username)

   By doing a ``PATCH`` at this endpoint with action ``'logout'`` you can logout from your currently logged in account assuming that is ``username``. All user related data will be saved in the database, memory cleared and encrypted database connection closed.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/users/john HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "action": "logout"
      }

   :reqjson string action: The action to perform. Can only be ``"logout"``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.
   :statuscode 200: Logged out successfully
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in, or current logged in user is different to the one requested for logout.
   :statuscode 500: Internal rotki error


.. http:patch:: /api/(version)/users/(username)

   By doing a ``PATCH`` at this endpoint without any action but by providing api_key and api_secret you can set the premium api key and secret pair for the user.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/users/john HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "premium_api_key": "dadsfasdsd",
          "premium_api_secret": "fdfdsgsdmf"
      }

   :reqjson string premium_api_key: The new api key to set for rotki premium
   :reqjson string premium_api_secret: The new api secret to set for rotki premium

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.
   :statuscode 200: API key/secret set successfully
   :statuscode 400: Provided JSON is in some way malformed. For example invalid API key format
   :statuscode 403: Provided API key/secret does not authenticate.
   :statuscode 409: User is not logged in, or user does not exist
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/premium

   By doing a ``DELETE`` at this endpoint you can delete the premium api key and secret pair for the logged-in user.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/premium HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.
   :statuscode 200: API key/secret deleted successfully
   :statuscode 400: Provided call is in some way malformed.
   :statuscode 403: Logged in User does not have premium.
   :statuscode 409: User is not logged in, or user does not exist, or db operation error
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/premium/sync

   By doing a ``PUT`` at this endpoint you can backup or restore the database for the logged-in user using premium sync.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/premium/sync HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "action": "download"
      }

   :reqjson string action: The action to perform. Can only be one of ``"upload"`` or ``"download"``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Always ``true`` for a successful ``"upload"``. A failed sync is returned as an error with the reason in ``message``. A successful ``"download"`` instead returns an object, see below.

   **Example Response** (successful download):

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"last_modify_ts": 1760882400},
          "message": ""
      }

   :resjson int last_modify_ts: The last write timestamp of the restored database at the time it was uploaded, taken from the authenticated part of the backup so the server can not change it. ``null`` for a backup in the old format, which does not carry one.
   :statuscode 200: API key/secret deleted successfully
   :statuscode 400: Provided call is in some way malformed.
   :statuscode 401: The user does not have premium access.
   :statuscode 404: A ``"download"`` was requested but there is no database backup on the server.
   :statuscode 409: The downloaded backup can't be restored on this device. It was made by a newer rotki version or is damaged, it is in an older format than the one this device already synced, or it does not match the backup details the server reported. Or an ``"upload"`` was refused because the compressed database is bigger than the plan allows, found either before uploading or by the server. The message says which.
   :statuscode 500: Internal rotki error
   :statuscode 502: The external premium service could not be reached or returned unexpected response, or the sync failed for another reason, for example because the plan does not include backups.

.. http:get:: /api/(version)/premium/sync

   By doing a ``GET`` at this endpoint you can query the database backup stored on the rotki server for the logged-in premium user.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/premium/sync HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "backup": {
                  "upload_ts": 1760882460,
                  "last_modify_ts": 1760882400,
                  "data_size": 4242424,
                  "data_hash": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
              }
          },
          "message": ""
      }

   :resjson object backup: The backup on the server, or ``null`` if there is none.
   :resjson int upload_ts: When the backup was uploaded.
   :resjson int last_modify_ts: The last write timestamp of the database the backup was made from.
   :resjson int data_size: The size of the backup in bytes.
   :resjson string data_hash: The hash of the backup. Send it when deleting the backup.
   :statuscode 200: The backup was queried successfully.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: User is not logged in.
   :statuscode 500: Internal rotki error
   :statuscode 502: The rotki server could not be reached, returned an unexpected response, or rejected the premium credentials, with error cause ``auth``.

.. http:delete:: /api/(version)/premium/sync

   By doing a ``DELETE`` at this endpoint you can delete the database backup stored on the rotki server. The local database is not touched. The backup is only deleted if it still has the given hash, so a backup uploaded after the user reviewed it is kept. A backup the server no longer has counts as deleted.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/premium/sync HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "data_hash": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
          "disable_sync": true
      }

   :reqjson string data_hash: The hash of the backup to delete, as returned by ``GET``. It may be empty, if the backup was stored without one.
   :reqjson bool disable_sync: Optional, ``true`` by default. Turn off the automatic backup upload of this device once the backup is deleted, so it does not upload a new one right after. A failed deletion leaves it as it was.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"premium_should_sync": false},
          "message": ""
      }

   :resjson bool premium_should_sync: Whether the automatic backup upload is on after the deletion.
   :statuscode 200: The backup was deleted.
   :statuscode 400: Provided call is in some way malformed.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: User is not logged in.
   :statuscode 500: Internal rotki error
   :statuscode 502: The backup was not deleted. The error cause says why: ``conflict`` if the backup changed since its hash was queried, ``rate_limited`` if a backup is being uploaded, by this device or another, ``auth`` if the server rejected the premium credentials, ``network`` if it could not be reached. Any other cause means the server refused the deletion for another reason, for example because the clock of this device is wrong.

Querying premium devices
========================

.. http:get:: /api/(version)/premium/devices

   By doing a ``GET`` at this endpoint you can query the list of registered devices for your premium account, if your user has a premium subscription.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/premium/devices HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "devices": [
                  {
                      "device_name": "MacOS",
                      "user": "yabirgb",
                      "device_identifier": "21312312"
                  }
              ],
              "limit": 5,
              "current_device_id": "abcd1234efgh5678"
          },
          "message": ""
      }

   :resjson object result: Object containing devices list and limit information
   :resjson list devices: List of registered devices for the premium account
   :resjson string device_name: Name of the registered device
   :resjson string user: User associated with the device
   :resjson string device_identifier: Unique identifier for the device
   :resjson int limit: Device limit for the premium account
   :resjson string current_device_id: Identifier of the current device making the request
   :statuscode 200: Devices successfully queried
   :statuscode 401: User is not logged in
   :statuscode 403: Logged in user does not have permission.
   :statuscode 409: The external premium service could not be reached or returned unexpected response.

Editing premium devices
========================

.. http:patch:: /api/(version)/premium/devices

   By doing a ``PATCH`` at this endpoint you can edit the name of a particular device for your premium account, if your user has a premium subscription.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/premium/devices HTTP/1.1
      Host: localhost:5042

      {
          "device_identifier": "device_123",
          "device_name": "my laptop"
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :reqjson string device_identifier: The unique identifier of the device to edit.
   :reqjson string device_name: A new, user-friendly name for the device. Must be a non-empty string.
   :resjson bool result: True if the device name was successfully updated.
   :statuscode 200: Device name updated successfully.
   :statuscode 400: Provided call is in some way malformed.
   :statuscode 401: User is not logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: The external premium service could not be reached or returned unexpected response.

Deleting premium devices
========================

.. http:delete:: /api/(version)/premium/devices

   By doing a ``DELETE`` at this endpoint you can delete a specific registered device from your premium account.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/premium/devices HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "device_identifier": "device_123"
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :reqjson string device_identifier: The unique identifier of the device to delete
   :resjson bool result: Returns true if the device deletion was successful
   :statuscode 200: Device successfully deleted
   :statuscode 400: Provided call is in some way malformed.
   :statuscode 401: User is not logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: The external premium service could not be reached or returned unexpected response.

Querying premium capabilities
==============================

.. http:get:: /api/(version)/premium/capabilities

   By doing a ``GET`` at this endpoint you can query the capabilities available for your logged-in account. The currently returned attributes are:

   - `graphs_view`: Object with:
     - `enabled` (Boolean): Enables the graphs displayed for each asset containing historical balances and values.
     - `minimum_tier` (String): The minimum tier required to unlock this capability.
   - `eth_staking_view`: Object with:
     - `enabled` (Boolean): Enables the Ethereum staking view.
     - `minimum_tier` (String): The minimum tier required to unlock this capability.
   - `event_analysis_view`: Object with:
     - `enabled` (Boolean): Enables the statistics view and the historical analytics based on events.
     - `minimum_tier` (String): The minimum tier required to unlock this capability.
   - `asset_movement_matching`: Object with:
     - `enabled` (Boolean): Enables automatic matching of exchange asset movements with onchain events when triggering the matching task. Also gates the automatic matching of the two legs of cross-chain bridge transfers.
     - `minimum_tier` (String): The minimum tier required to unlock this capability.
   - `gnosispay`: Object with:
     - `enabled` (Boolean): Enables querying Gnosis Pay for merchant details.
     - `minimum_tier` (String): The minimum tier required to unlock this capability.
   - `monerium`: Object with:
     - `enabled` (Boolean): Enables querying Monerium for bank transfer details.
     - `minimum_tier` (String): The minimum tier required to unlock this capability.
   - `mcp`: Object with:
     - `enabled` (Boolean): Enables the MCP server's tools. The `info` tool is always available; every other tool refuses to answer without this capability.
     - `minimum_tier` (String): The minimum tier required to unlock this capability.
   - `minimum_tier` can be `null` if the key is not present in the unlocks response from the server.
   - `current_tier`: String. Current user tier name. As of this writing the possible values are `Free` (no active subscription), `Supporter`, `Basic` and `Advanced`. The tier names are defined server-side, not in this repository, so the authoritative and up-to-date list can be fetched with an unauthenticated ``GET`` at ``https://rotki.com/webapi/2/available-tiers`` (the ``tier_name`` field of each entry). Paid tiers are ordered `Supporter` < `Basic` < `Advanced`.
   - `limit_of_devices`: Integer. Maximum number of connected devices.
   - `history_events_limit`: Integer. Maximum number of history events.
   - `pnl_events_limit`: Integer. Maximum number of PnL events.
   - `reports_lookup_limit`: Integer. Maximum number of report lookups.
   - `max_backup_size_mb`: Integer. Maximum encrypted backup size in MB.
   - `eth_staked_limit`: Integer. Maximum ETH staking tracked by tier.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/premium/capabilities HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
            "current_tier": "Advanced",
            "limit_of_devices": 4,
            "history_events_limit": 100000,
            "pnl_events_limit": 100000,
            "reports_lookup_limit": 300,
            "max_backup_size_mb": 600,
            "eth_staked_limit": 384,
            "graphs_view": {
              "enabled": true,
              "minimum_tier": "Basic"
            },
            "eth_staking_view": {
              "enabled": false,
              "minimum_tier": "Basic"
            },
            "event_analysis_view": {
              "enabled": true,
              "minimum_tier": "Basic"
            },
            "asset_movement_matching": {
              "enabled": true,
              "minimum_tier": "Basic"
            },
            "gnosispay": {
              "enabled": true,
              "minimum_tier": "Basic"
            },
            "monerium": {
              "enabled": true,
              "minimum_tier": "Basic"
            },
            "mcp": {
              "enabled": true,
              "minimum_tier": "Basic"
            }
          },
          "message": ""
      }

   :resjson object result: Object containing capabilities and their enabled/disabled status
   :statuscode 200: capabilities successfully queried
   :statuscode 401: User is not logged in
   :statuscode 409: The external premium service could not be reached or returned unexpected response.

Session authentication
======================

.. http:post:: /api/(version)/users/(username)/authenticate

   Doing a POST on this endpoint proves the password of a user and sets the ``rotki_session`` cookie, before the user is unlocked. Only deployments with session authentication, such as Docker, use it. Elsewhere it does nothing and succeeds. Proving the password from a new browser ends the previous session of the user.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/users/john/authenticate HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"password": "supersecurepassword"}

   :reqjson string password: The password of the user.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {},
          "message": ""
      }

   :statuscode 200: The password is correct, or session authentication is off.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: Wrong username or password.
   :statuscode 409: Another user is already logged in.
   :statuscode 500: Internal rotki error.

.. http:get:: /api/(version)/session/validate

   Doing a GET on this endpoint tells whether the request carries the cookie of the active session.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/session/validate HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Always true.

   :statuscode 200: The session is valid.
   :statuscode 401: There is no valid session cookie, or session authentication is off.
   :statuscode 500: Internal rotki error.

The MCP initialization response includes accounting troubleshooting instructions. Agents should use only rotki MCP tools and never access database files directly. The server requires client approval for applying a previewed transaction re-decoding or bridge link. These instructions cannot restrict an independent agent's filesystem access.

.. http:post:: /api/(version)/mcp/token

   Doing a POST on this endpoint returns a bearer token with which an MCP client can read the data of the active session. It needs the session cookie, so it only works with session authentication.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/mcp/token HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "access_token": "TOKEN",
              "expires_at": 1600000000,
              "token_type": "Bearer"
          },
          "message": ""
      }

   :resjson string access_token: The token.
   :resjson int expires_at: The timestamp at which the token expires.
   :resjson string token_type: Always ``"Bearer"``.

   :statuscode 200: The token was created.
   :statuscode 401: There is no valid session cookie, or session authentication is off.
   :statuscode 500: Internal rotki error.


Modify user password
========================

.. http:patch:: /api/(version)/users/(username)/password

   By doing a ``PATCH`` at this endpoint you can change the specific user's password as long as that user is logged in.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/users/john/password HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "current_password": "supersecret",
          "new_password": "evenmoresecret"
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.
   :statuscode 200: Password changed successful
   :statuscode 400: Provided call is in some way malformed. For example a user who is not logged in has been specified.
   :statuscode 401: Password mismatch
   :statuscode 409: User is not logged in, or user does not exist, or db operation error
   :statuscode 500: Internal rotki error

Getting or modifying external services API credentials
=======================================================

.. http:get:: /api/(version)/external_services

   By doing a GET on the external services endpoint you can get all the credentials
   that the user has set for external services such as etherscan, cryptocompare e.t.c.

   Entries are returned only for the services that have had an api key setup.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/external_services HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result":{
            "etherscan":{"api_key":"key1"},
            "blockscout":{"api_key":"key2"},
            "cryptocompare": {"api_key":"boooookey"},
            "opensea": {"api_key":"goooookey"},
            "monerium": {"username":"Ben", "password":"secure"}
         },
         "message":""
      }

   :resjson object result: The result object contains as many entries as the external services. Each entry's key is the name and the value is another object of the form ``{"api_key": "foo"}``. The ``monerium`` service has a different structure than the rest. Has ``username`` and ``password`` keys. The  ``gnosis_pay`` service at the moment is hacky. Need to provide the auth js session token in place of the api key.
   :statuscode 200: Querying of external service credentials was successful
   :statuscode 401: There is no logged in user
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/external_services

   By doing a PUT on the external services endpoint you can save credentials
   for external services such as etherscan, cryptocompare e.t.c.
   If a credential already exists for a service it is overwritten.

   Some credentials like monerium can't be input if the user is not premium.

   Returns external service entries after the additions.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/external_services HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
          "services": [{"name": "etherscan", "api_key": "goookey"}]
      }

   :reqjson list services: The services parameter is a list of services along with their api keys.
   :reqjsonarr string name: Each entry in the list should have a name for the service. Valid ones are ``"etherscan"``, ``"cryptocompare"``, ``"beaconchain"``, ``"opensea"``, ``"sochain"``, ``blockscout``, ``monerium``.
   :reqjsonarr string[optional] api_key: Each entry in the list should have an api_key entry except for monerium.
   :reqjsonarr string[optional] username: The monerium entry should have a username key. For monerium the user should have premium.
   :reqjsonarr string[optional] password: The monerium entry should have a password key. For monerium the user should have premium.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "etherscan": {"api_key": "goookey"},
              "cryptocompare": {"api_key": "boooookey"}
          },
          "message": ""
      }

   :resjson object result: The result object contains as many entries as the external services.
   :statuscode 200: Saving new external service credentials was successful
   :statuscode 400: Provided JSON is in some way malformed, of invalid value provided.
   :statuscode 401: There is no logged in user
   :statuscode 403: Logged in user does not have premium and requested to add credentials that can only work for premium.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/external_services

   By doing a DELETE on the external services endpoint you can delete credential
   entries for external services such as etherscan, cryptocompare e.t.c.

   Accepts a list of names whose credentials to delete. If credentials do not exist
   for an entry then nothing happens and deletion for that entry is silently skipped.

   Returns external service entries after the deletion.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/external_services HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
          "services": ["etherscan"]
      }

   :reqjson list services: A list of service names to delete.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "cryptocompare": {"api_key": "boooookey"}
          },
          "message": ""
      }

   :resjson object result: The result object contains as many entries as the external services. Each entry's key is the name and the value is another object of the form ``{"api_key": "foo"}``
   :statuscode 200: Deleting external service credentials was successful
   :statuscode 400: Provided JSON is in some way malformed, of invalid value provided.
   :statuscode 409: There is no logged in user
   :statuscode 500: Internal rotki error

Getting or modifying settings
==============================

.. http:get:: /api/(version)/settings

   By doing a GET on the settings endpoint you can get all the user settings for
   the currently logged in account

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/settings HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "have_premium": false,
              "version": 54,
              "last_write_ts": 1571552172,
              "premium_should_sync": true,
              "include_crypto2crypto": true,
              "last_data_upload_ts": 1571552172,
              "ui_floating_precision": 2,
              "taxfree_after_period": 31536000,
              "balance_save_frequency": 24,
              "include_gas_costs": true,
              "ksm_rpc_endpoint": "http://localhost:9933",
              "main_currency": "USD",
              "date_display_format": "%d/%m/%Y %H:%M:%S %Z",
              "last_balance_save": 1571552172,
              "submit_usage_analytics": true,
              "active_modules": ["makerdao_dsr", "makerdao_vaults", "aave"],
              "current_price_oracles": ["coingecko"],
              "historical_price_oracles": ["cryptocompare", "coingecko"],
              "evm_indexers_order": {
                  "ethereum": ["etherscan", "blockscout", "routescan"],
                  "optimism": ["blockscout", "etherscan", "routescan"]
              },
              "default_evm_indexer_order": ["etherscan", "blockscout", "routescan"],
              "ssf_graph_multiplier": 2,
              "non_syncing_exchanges": ["c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d"],
              "dot_rpc_endpoint": "",
              "beacon_rpc_endpoint": "https://ethereum-beacon-api.publicnode.com",
              "infer_zero_timed_balances": false,
              "query_retry_limit": 5,
              "connect_timeout": 30,
              "read_timeout": 30,
              "btc_mempool_api": "",
              "btc_derivation_gap_limit": 20,
              "calculate_past_cost_basis": true,
              "include_fees_in_cost_basis": true,
              "use_asset_collections_in_cost_basis": true,
              "treat_eth2_as_eth": true,
              "eth_staking_taxable_after_withdrawal_enabled": true,
              "display_date_in_localtime": true,
              "pnl_csv_with_formulas": true,
              "pnl_csv_have_summary": false,
              "evmchains_to_skip_detection": ["avax"],
              "disabled_chain_queries": {},
              "mcp_privacy_mode": "balanced",
              "ipfs_gateway": "",
              "nft_media_policy": "whitelisted",
              "nft_media_whitelist": [],
              "last_data_migration": 30,
              "cost_basis_method": "fifo",
              "wallet_based_cost_tracking": false,
              "annual_close_enabled": false,
              "lp_profit_calculation_method": "value",
              "oracle_penalty_threshold_count": 5,
              "oracle_penalty_duration": 1800,
              "auto_delete_calendar_entries": true,
              "auto_create_calendar_reminders": true,
              "address_name_priority": ["private_addressbook", "blockchain_account",
                                        "global_addressbook", "ethereum_tokens",
                                        "hardcoded_mappings", "ens_names"],
              "ask_user_upon_size_discrepancy": true,
              "auto_detect_tokens": true,
              "csv_export_delimiter": ",",
              "asset_movement_amount_tolerance": "0.000001",
              "asset_movement_time_range": 54000,
              "bridge_match_amount_tolerance": "0.01",
              "bridge_match_time_range": 14400,
              "suppress_missing_key_msg_services": ["etherscan"],
              "auto_create_profit_events": false,
              "internal_txs_to_repull": 20,
              "internal_tx_conflict_repull_frequency": 3600,
              "negative_balance_dust_threshold": "0.000000000000000001"
          },
          "message": ""
      }

   .. _balance_save_frequency:

   :resjson int version: The database version
   :resjson int last_write_ts: The unix timestamp at which an entry was last written in the database
   :resjson bool premium_should_sync: A boolean denoting whether premium users database should be synced from/to the server
   :resjson bool include_crypto2crypto: A boolean denoting whether crypto to crypto trades should be counted.
   :resjson int last_data_upload_ts: The unix timestamp at which the last data upload to the server happened.
   :resjson int ui_floating_precision: The number of decimals points to be shown for floating point numbers in the UI. Can be between 0 and 8.
   :resjson int taxfree_after_period: The number of seconds after which holding a crypto in FIFO order is considered no longer taxable. Must be either a positive number, or -1. 0 is not a valid value. The default is 1 year, as per current german tax rules. Can also be set to ``-1`` which will then set the taxfree_after_period to ``null`` which means there is no taxfree period.
   :resjson int balance_save_frequency: The number of hours after which user balances should be saved in the DB again. This is useful for the statistics kept in the DB for each user. Default is 24 hours. Can't be less than 1 hour.
   :resjson bool include_gas_costs: A boolean denoting whether gas costs should be counted as loss in profit/loss calculation.
   :resjson string ksm_rpc_endpoint: A URL denoting the rpc endpoint for the Kusama node to use when contacting the Kusama blockchain. If it can not be reached or if it is invalid any default public node (e.g. Parity) is used instead.
   :resjson string dot_rpc_endpoint: A URL denoting the rpc endpoint for the Polkadot node to use when contacting the Polkadot blockchain. If it can not be reached or if it is invalid any default public node (e.g. Parity) is used instead.
   :resjson string main_currency: The asset to use for all profit/loss calculation. USD by default.
   :resjson string date_display_format: The format in which to display dates in the UI. Default is ``"%d/%m/%Y %H:%M:%S %Z"``.
   :resjson int last_balance_save: The timestamp at which the balances were last saved in the database.
   :resjson bool submit_usage_analytics: A boolean denoting whether or not to submit anonymous usage analytics to the rotki server.
   :resjson list active_module: A list of strings denoting the active modules with which rotki is running.
   :resjson list current_price_oracles: A list of strings denoting the price oracles rotki should query in specific order for requesting current prices.
   :resjson list historical_price_oracles: A list of strings denoting the price oracles rotki should query in specific order for requesting historical prices.
   :resjson object evm_indexers_order: Mapping of EVM chain names to the ordered list of indexers to query per chain. Example: ``{"ethereum": ["etherscan", "blockscout", "routescan"]}``.
   :resjson list default_evm_indexer_order: Default order to use for chains where no specific indexer order has been given.
   :resjson int ssf_graph_multiplier: A multiplier to the snapshot saving frequency for zero amount graphs. Originally 0 by default. If set it denotes the multiplier of the snapshot saving frequency at which to insert 0 save balances for a graph between two saved values.
   :resjson string cost_basis_method: Selects the order or averaging method for acquisition lots (fifo, lifo, hifo or acb).
   :resjson boolean wallet_based_cost_tracking: Set through the settings endpoint. History-based accounting pools wallet and exchange holdings by asset by default (false). When true, disposals use the lots of the originating account. Matched transfers carry acquisition dates and costs. Changing the setting invalidates the full cost basis history.
   :resjson bool annual_close_enabled: Whether this profile has opted into `Annual close revisions`_. Defaults to false, including for profiles with saved revisions. Login returns the same setting. The server must also have ``ROTKI_ACCOUNTING_UPDATE=True``.
   :resjson string lp_profit_calculation_method: Set through the settings endpoint. The default ``value`` compares withdrawals in the main currency with the entry value attributable to the burned shares. ``token`` compares quantities of matching, non-rebasing assets. ``hybrid`` chooses one method per exit using the comparability rule under Liquidity pools.
   :resjson bool have_premium: Whether the user has an active premium subscription. Read only.
   :resjson int last_data_migration: The last data migration that ran on the database. Read only.
   :resjson string btc_mempool_api: URL of a mempool.space compatible API to query for bitcoin. Empty uses the default ones.
   :resjson int btc_derivation_gap_limit: The number of consecutive unused addresses after which deriving addresses from an xpub stops. Default is 20.
   :resjson bool calculate_past_cost_basis: Whether events before the report period are processed too, so that assets bought earlier and sold inside it have a cost basis.
   :resjson bool include_fees_in_cost_basis: Whether fees paid on a trade are added to the cost basis of the asset instead of counting as a separate expense.
   :resjson bool use_asset_collections_in_cost_basis: Whether the assets of a collection, such as a token and its bridged versions, share one cost basis.
   :resjson bool treat_eth2_as_eth: Whether staked ETH is treated as the same asset as ETH.
   :resjson bool eth_staking_taxable_after_withdrawal_enabled: Whether ETH staking rewards are taxable only once withdrawals are enabled.
   :resjson bool display_date_in_localtime: Whether dates are displayed in local time instead of UTC.
   :resjson bool pnl_csv_with_formulas: Whether the exported PnL CSV contains formulas.
   :resjson bool pnl_csv_have_summary: Whether the exported PnL CSV contains a summary.
   :resjson list evmchains_to_skip_detection: EVM chains for which accounts are not detected automatically.
   :resjson object disabled_chain_queries: Maps blockchains that should not be queried to a list of addresses. An empty list disables the whole chain.
   :resjson string mcp_privacy_mode: How much detail the MCP server exposes. One of ``"balanced"``, ``"strict"`` or ``"raw"``. Default is ``"balanced"``.
   :resjson string ipfs_gateway: URL of a custom IPFS gateway. Empty uses the default ones.
   :resjson string nft_media_policy: From which servers the metadata and images of NFTs are loaded. One of ``"whitelisted"`` or ``"all"``. Default is ``"whitelisted"``. What is stored on chain, on IPFS or on Arweave always loads. Plain ``http`` links are never loaded.
   :resjson list[string] nft_media_whitelist: Domains whose NFT metadata and images are loaded if the policy is ``"whitelisted"``. Includes their subdomains.
   :resjson string address_name_priority: Defines the priority to search for address names. From first to last location in this array, the first name found will be displayed.
   :resjson bool infer_zero_timed_balances: A boolean denoting whether to infer zero timed balances for assets that have no balance at a specific time. This is useful for showing zero balance periods in graphs.
   :resjson int query_retry_limit: The number of times to retry a query to external services before giving up. Default is 5.
   :resjson int connect_timeout: The number of seconds to wait before giving up on establishing a connection to an external service. Default is 30.
   :resjson int read_timeout: The number of seconds to wait for the first byte after a connection to an external service has been established. Default is 30.
   :resjson int oracle_penalty_threshold_count: The number of failures after which an oracle is penalized. Default is 5.
   :resjson int oracle_penalty_duration: The duration in seconds for which an oracle is penalized. Default is 1800.
   :resjson bool auto_delete_calendar_entries: A boolean denoting whether calendar entries are automatically deleted when related blockchain accounts are removed. Default is ``true``.
   :resjson bool auto_create_calendar_reminders: A boolean denoting whether reminders are created automatically for calendar entries based on the decoded history events. Default is ``true``.
   :resjson bool ask_user_upon_size_discrepancy: A boolean denoting whether to prompt the user for confirmation each time the remote database is bigger than the local one or directly force push. Default is ``true``.
   :resjson bool auto_detect_tokens: A boolean denoting whether to automatically detect and add tokens for EVM addresses. Default is ``true``.
   :resjson string csv_export_delimiter: The delimiter character to use when exporting data to CSV files. Default is ``","``.
   :resjson string asset_movement_amount_tolerance: The tolerance value used when matching asset movement amounts with onchain events. Must be a positive decimal number. Default is ``"0.000001"``.
   :resjson string bridge_match_amount_tolerance: The tolerance value used when matching the amounts of the two legs of a cross-chain bridge transfer. Must be a positive decimal number. Default is ``"0.01"``.
   :resjson int bridge_match_time_range: The time range after a bridge deposit in which to check for possible destination chain events. Default is 14400 (4 hours). Native bridges with challenge periods or manual claiming use longer hardcoded windows.
   :resjson int asset_movement_time_range: The time range before/after the asset movement (depending on if its a deposit/withdrawal) in which to check for possible matching events. Default is 54000 (15 hours). Note: there is also a 1 hour tolerance on the other side of the asset movement, since some exchanges do not provide accurate timestamps.
   :resjson list suppress_missing_key_msg_services: A list of services for which the missing api key WS message should be suppressed. Empty list by default.
   :resjson bool auto_create_profit_events: A boolean denoting whether profit history events are automatically created when protocol withdrawal events exceed deposits during historical balances processing. Default is ``false``.
   :resjson string negative_balance_dust_threshold: The largest shortfall, in units of the asset, that historical balance processing treats as dust instead of a negative balance. A decimal between 0 and 1 with at most 78 decimal places. Default is ``"0.000000000000000001"``.
   :resjson int internal_txs_to_repull: The number of internal transaction conflicts to repull per periodic task run. Must be at least 1. Default is 20.
   :resjson int internal_tx_conflict_repull_frequency: The frequency in seconds at which internal transaction conflicts are re-pulled. Must be at least 30. Default is 3600 (every hour).

   :statuscode 200: Querying of settings was successful
   :statuscode 409: There is no logged in user
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/settings

   By doing a PUT on the settings endpoint you can set/modify any settings you need. Look for possible modifiable settings below.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/settings HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
          "settings": {
              "ui_floating_precision": 4,
              "include_gas_costs": false
          }
      }

   :reqjson bool[optional] premium_should_sync: A boolean denoting whether premium users database should be synced from/to the server
   :reqjson bool[optional] include_crypto2crypto: A boolean denoting whether crypto to crypto trades should be counted.
   :reqjson int[optional] ui_floating_precision: The number of decimals points to be shown for floating point numbers in the UI. Can be between 0 and 8.
   :reqjson int[optional] taxfree_after_period: The number of seconds after which holding a crypto in FIFO order is considered no longer taxable. Must be either a positive number, or -1. 0 is not a valid value. The default is 1 year, as per current german tax rules. Can also be set to ``-1`` which will then set the taxfree_after_period to ``null`` which means there is no taxfree period.
   :reqjson int[optional] balance_save_frequency: The number of hours after which user balances should be saved in the DB again. This is useful for the statistics kept in the DB for each user. Default is 24 hours. Can't be less than 1 hour.
   :reqjson bool[optional] include_gas_costs: A boolean denoting whether gas costs should be counted as loss in profit/loss calculation.
   :reqjson string[optional] ksm_rpc_endpoint: A URL denoting the rpc endpoint for the Kusama node to use when contacting the Kusama blockchain. If it can not be reached or if it is invalid any default public node (e.g. Parity) is used instead.
   :reqjson string[optional] dot_rpc_endpoint: A URL denoting the rpc endpoint for the Polkadot node to use when contacting the Polkadot blockchain. If it can not be reached or if it is invalid any default public node (e.g. Parity) is used instead.
   :reqjson string[optional] beacon_rpc_endpoint: A URL denoting the rpc endpoint for the ethereum consensus layer beacon node to use when contacting the consensus layer. If it can not be reached or if it is invalid beaconcha.in is used.
   :reqjson string[optional] main_currency: The FIAT currency to use for all profit/loss calculation. USD by default.
   :reqjson string[optional] date_display_format: The format in which to display dates in the UI. Default is ``"%d/%m/%Y %H:%M:%S %Z"``.
   :reqjson bool[optional] submit_usage_analytics: A boolean denoting whether or not to submit anonymous usage analytics to the rotki server.
   :reqjson list active_module: A list of strings denoting the active modules with which rotki should run.
   :reqjson list current_price_oracles: A list of strings denoting the price oracles rotki should query in specific order for requesting current prices.
   :reqjson list historical_price_oracles: A list of strings denoting the price oracles rotki should query in specific order for requesting historical prices. Internal fiat sources ``ecb`` and ``xratescom`` are selected automatically and cannot be configured.
   :reqjson object[optional] evm_indexers_order: Mapping of EVM chain names to the ordered list of indexers to query per chain. Each list must contain the available indexers without duplicates.
   :resjson list[optional] default_evm_indexer_order: Default order to use for chains where no specific indexer order has been given.
   :reqjson list non_syncing_exchanges: A list of exchange connection identifiers. These connections will be ignored when querying the history. Example: ``["0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f"]``.
   :resjson int ssf_graph_multiplier: A multiplier to the snapshot saving frequency for zero amount graphs. Originally 0 by default. If set it denotes the multiplier of the snapshot saving frequency at which to insert 0 save balances for a graph between two saved values.
   :reqjson string[optional] btc_mempool_api: URL of a mempool.space compatible API to query for bitcoin. Empty uses the default ones.
   :reqjson int[optional] btc_derivation_gap_limit: The number of consecutive unused addresses after which deriving addresses from an xpub stops. Default is 20.
   :reqjson bool[optional] calculate_past_cost_basis: Whether events before the report period are processed too, so that assets bought earlier and sold inside it have a cost basis.
   :reqjson bool[optional] include_fees_in_cost_basis: Whether fees paid on a trade are added to the cost basis of the asset instead of counting as a separate expense.
   :reqjson bool[optional] use_asset_collections_in_cost_basis: Whether the assets of a collection, such as a token and its bridged versions, share one cost basis.
   :reqjson bool[optional] annual_close_enabled: Enable or disable annual close for the current profile. This preserves existing revisions, daily PnL and cached accounting results.
   :reqjson bool[optional] treat_eth2_as_eth: Whether staked ETH is treated as the same asset as ETH.
   :reqjson bool[optional] eth_staking_taxable_after_withdrawal_enabled: Whether ETH staking rewards are taxable only once withdrawals are enabled.
   :reqjson bool[optional] display_date_in_localtime: Whether dates are displayed in local time instead of UTC.
   :reqjson bool[optional] pnl_csv_with_formulas: Whether the exported PnL CSV contains formulas.
   :reqjson bool[optional] pnl_csv_have_summary: Whether the exported PnL CSV contains a summary.
   :reqjson list[optional] evmchains_to_skip_detection: EVM chains for which accounts are not detected automatically.
   :reqjson object[optional] disabled_chain_queries: Maps blockchains that should not be queried to a list of addresses. An empty list disables the whole chain.
   :reqjson string[optional] mcp_privacy_mode: How much detail the MCP server exposes. One of ``"balanced"``, ``"strict"`` or ``"raw"``. Default is ``"balanced"``.
   :reqjson string[optional] ipfs_gateway: URL of a custom IPFS gateway. Empty uses the default ones.
   :reqjson string[optional] nft_media_policy: From which servers the metadata and images of NFTs are loaded. One of ``"whitelisted"`` or ``"all"``. Default is ``"whitelisted"``. What is stored on chain, on IPFS or on Arweave always loads. Plain ``http`` links are never loaded.
   :reqjson list[string][optional] nft_media_whitelist: Domains whose NFT metadata and images are loaded if the policy is ``"whitelisted"``. Includes their subdomains.
   :resjson bool infer_zero_timed_balances: A boolean denoting whether to infer zero timed balances for assets that have no balance at a specific time. This is useful for showing zero balance periods in graphs.
   :resjson int query_retry_limit: The number of times to retry a query to external services before giving up. Default is 5.
   :resjson int connect_timeout: The number of seconds to wait before giving up on establishing a connection to an external service. Default is 30.
   :resjson int read_timeout: The number of seconds to wait for the first byte after a connection to an external service has been established. Default is 30.
   :resjson int oracle_penalty_threshold_count: The number of failures after which an oracle is penalized. Default is 5.
   :resjson int oracle_penalty_duration: The duration in seconds for which an oracle is penalized. Default is 1800.
   :resjson bool[optional] auto_delete_calendar_entries: A boolean denoting whether calendar entries are automatically deleted when related blockchain accounts are removed.
   :resjson bool[optional] auto_create_calendar_reminders: A boolean denoting whether reminders are created automatically for calendar entries based on the decoded history events.
   :resjson bool[optional] ask_user_upon_size_discrepancy: A boolean denoting whether to prompt the user for confirmation each time the remote database is bigger than the local one or directly force push.
   :resjson bool[optional] auto_detect_tokens: A boolean denoting whether to automatically detect and add tokens for EVM addresses.
   :resjson string[optional] csv_export_delimiter: The delimiter character to use when exporting data to CSV files.
   :resjson string[optional] asset_movement_amount_tolerance: The tolerance value used when matching asset movement amounts with onchain events. Must be a positive decimal number.
   :resjson string[optional] bridge_match_amount_tolerance: The tolerance value used when matching the amounts of the two legs of a cross-chain bridge transfer. Must be a positive decimal number.
   :resjson int[optional] bridge_match_time_range: The time range after a bridge deposit in which to check for possible destination chain events.
   :resjson int[optional] asset_movement_time_range: The time range before/after the asset movement (depending on if its a deposit/withdrawal) in which to check for possible matching events. Default is 54000 (15 hours). Note: there is also a 1 hour tolerance on the other side of the asset movement, since some exchanges do not provide accurate timestamps.
   :resjson list[optional] suppress_missing_key_msg_services: A list of services for which the missing api key WS message should be suppressed. Empty list by default.
   :resjson bool[optional] auto_create_profit_events: A boolean denoting whether profit history events are automatically created when protocol withdrawal events exceed deposits during historical balances processing.
   :reqjson int[optional] internal_txs_to_repull: The number of internal transaction conflicts to repull per periodic task run. Must be at least 1. Default is 20.
   :reqjson int[optional] internal_tx_conflict_repull_frequency: The frequency in seconds at which internal transaction conflicts are re-pulled. Must be at least 30. Default is 3600 (every hour).
   :reqjson string[optional] negative_balance_dust_threshold: The largest shortfall, in units of the asset, that historical balance processing treats as dust instead of a negative balance. A decimal between 0 and 1 with at most 78 decimal places. Default is ``"0.000000000000000001"``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "have_premium": false,
              "version": 54,
              "last_write_ts": 1571552172,
              "premium_should_sync": true,
              "include_crypto2crypto": true,
              "last_data_upload_ts": 1571552172,
              "ui_floating_precision": 4,
              "taxfree_after_period": 31536000,
              "balance_save_frequency": 24,
              "include_gas_costs": false,
              "ksm_rpc_endpoint": "http://localhost:9933",
              "main_currency": "USD",
              "date_display_format": "%d/%m/%Y %H:%M:%S %Z",
              "last_balance_save": 1571552172,
              "submit_usage_analytics": true,
              "active_modules": ["makerdao_dsr", "makerdao_vaults", "aave"],
              "current_price_oracles": ["cryptocompare"],
              "historical_price_oracles": ["coingecko", "cryptocompare"],
              "ssf_graph_multiplier": 2,
              "non_syncing_exchanges": ["c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d"],
              "auto_delete_calendar_entries": true,
              "auto_create_calendar_reminders": true,
              "ask_user_upon_size_discrepancy": true,
              "auto_detect_tokens": true,
              "csv_export_delimiter": ",",
              "asset_movement_amount_tolerance": "0.000001",
              "asset_movement_time_range": 54000,
              "bridge_match_amount_tolerance": "0.01",
              "bridge_match_time_range": 14400,
              "suppress_missing_key_msg_services": ["etherscan"],
              "auto_create_profit_events": false,
              "internal_txs_to_repull": 20,
              "internal_tx_conflict_repull_frequency": 3600,
              "negative_balance_dust_threshold": "0.000000000000000001"
          },
          "message": ""
      }

   :resjson object result: Same as when doing GET on the settings

   :statuscode 200: Modifying settings was successful
   :statuscode 400: Provided JSON is in some way malformed, of invalid value for a setting.
   :statuscode 401: No user is logged in.
   :statuscode 409: Tried to set eth rpc endpoint that could not be reached.
   :statuscode 500: Internal rotki error

Getting the frontend settings
============================================

.. http:get:: /api/(version)/settings/frontend

   Returns the frontend settings as JSON.

   ``frontend_settings`` is not part of the ``GET /settings`` response and cannot be set through
   ``PUT /settings``. It is read here and written with the PATCH below.

   A stored blob that is absent, empty, or not a JSON object reads as ``{}``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/settings/frontend HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "date_display_format": "%d/%m/%Y",
              "explorers": {"eth": {"transaction": "https://myexplorer.eth/"}}
          },
          "message": ""
      }

   :resjson object result: The stored frontend settings. Keys are whatever the clients have written.

   :statuscode 200: Reading the frontend settings was successful
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error

Partially modifying the frontend settings
============================================

.. http:patch:: /api/(version)/settings/frontend

   Merges the given keys into the stored blob server-side, leaving every other key untouched. This
   is the only way to write the frontend settings.

   A key is replaced wholesale, never merged into recursively: patching ``explorers`` with one chain
   replaces the whole ``explorers`` object.

   Key names must match ``[A-Za-z_][A-Za-z0-9_]*``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/settings/frontend HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
          "patch": {
              "date_display_format": "%d/%m/%Y",
              "explorers": {"eth": {"transaction": "https://myexplorer.eth/"}}
          },
          "remove": ["some_retired_key"]
      }

   :reqjson object[optional] patch: Mapping of frontend settings keys to their new values. Each value is stored verbatim, replacing whatever the key held.
   :reqjson list[optional] remove: List of frontend settings keys to delete from the blob. Removing a key that is not there is not an error.

   Both members are optional; sending neither is a no-op.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: ``true`` if the merge was persisted. The merged blob is not returned; read it back with ``GET /settings/frontend`` if you need it.

   :statuscode 200: Modifying the frontend settings was successful
   :statuscode 400: Provided JSON is in some way malformed, or a key is not a valid identifier.
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error

Getting or modifying backend arguments
=========================================

.. http:get:: /api/(version)/settings/configuration

   By doing a GET, you can retrieve the parameters used to initialize the backend.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/settings/configuration HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
           "result": {
                   "max_size_in_mb_all_logs": {
                           "value": 300,
                           "is_default": true
                   },
                   "max_logfiles_num": {
                           "value": 3,
                           "is_default": true
                   },
                   "sqlite_instructions": {
                           "value": 100000,
                           "is_default": true
                   },
                   "loglevel": {
                           "value": "DEBUG",
                           "is_default": true
                   }
           },
           "message": ""
       }

   :resjson object max_size_in_mb_all_logs: Maximum size in megabytes that will be used for all rotki logs.
   :resjson object max_num_log_files: Maximum number of logfiles to keep.
   :resjson object sqlite_instructions: Instructions per sqlite context switch. 0 means disabled.
   :resjson object loglevel: The current logging level of the backend.
   :resjson int value: Value used for the configuration.
   :resjson bool is_default: `true` if the setting was not modified and `false` if it was.

   :statuscode 200: Querying of the backend configuration was successful
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/settings/configuration

   By doing a PUT, you can modify the backend log level at runtime. Currently, only the ``loglevel`` parameter is supported for modification.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/settings/configuration HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
          "loglevel": "TRACE"
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
           "result": {
               "max_size_in_mb_all_logs": {
                  "value": 300,
                  "is_default": true
               },
               "max_logfiles_num": {
                  "value": 3,
                  "is_default": true
               },
               "sqlite_instructions": {
                  "value": 100000,
                  "is_default": true
               },
               "loglevel": {
                  "value": "TRACE",
                  "is_default": false
               }
           },
           "message": ""
       }

   :reqjson string loglevel: The logging level to set. Must be one of: ``TRACE``, ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR``, ``CRITICAL``.

   :statuscode 200: Backend configuration was successfully updated
   :statuscode 400: Provided loglevel is not supported
   :statuscode 500: Internal rotki error

Adding information for web3 nodes
=================================

.. http:get:: /api/(version)/blockchains/(blockchain)/nodes

   By querying this endpoint the information for the nodes in the database will be returned

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/nodes HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   The following is an example response of querying Ethereum nodes information.

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

       {
         "result": [
             {
                 "identifier": 1,
                 "name": "etherscan",
                 "endpoint": "",
                 "owned": false,
                 "weight": "40.00",
                 "active": true,
                 "blockchain": "eth",
                 "runtime_status": "ready",
                 "ready": true,
                 "cooldown_until": null,
                 "last_error": null,
                 "last_error_kind": null,
                 "last_success_timestamp": 1572345881
             },
             {
                 "identifier": 2,
                 "name": "mycrypto",
                 "endpoint": "https://api.mycryptoapi.com/eth",
                 "owned": false,
                 "weight": "20.00",
                 "active": true,
                 "blockchain": "eth",
                 "is_archive": true
             },
             {
                 "identifier": 3,
                 "name": "blockscout",
                 "endpoint": "https://mainnet-nethermind.blockscout.com/",
                 "owned": false,
                 "weight": "20.00",
                 "active": true,
                 "blockchain": "eth"
             },
             {
                 "identifier": 4,
                 "name": "avado pool",
                 "endpoint": "https://mainnet.eth.cloud.ava.do/",
                 "owned": false,
                 "weight": "20.00",
                 "active": true,
                 "blockchain": "eth",
                 "is_archive": false
             }
         ],
         "message": ""
       }

   :resjson list result: A list with information about the web3 nodes.
   :resjson string name: Name and primary key of the node.
   :resjson string endpoint: rpc endpoint of the node. Will be used to query it.
   :resjson string weight: Weight of the node in the range of 0 to 100 with 2 decimals.
   :resjson string owned: True if the user owns the node or false if is a public node.
   :resjson string active: True if the node should be used or false if it shouldn't.
   :resjson string runtime_status: Either ``"ready"``, or ``"cooling_down"`` when the node is skipped for a while after failing.
   :resjson bool ready: True if the node can be queried now.
   :resjson int cooldown_until: The unix timestamp until which the node is skipped, or null.
   :resjson string last_error: The last error of the node, or null.
   :resjson string last_error_kind: The kind of the last error, or null.
   :resjson int last_success_timestamp: The unix timestamp of the last successful query, or null.
   :resjson bool is_archive: [Optional] Only present for RPC nodes that are currently connected. Not applicable to indexers (e.g., etherscan). True if the node is an archive node, false otherwise.

   :statuscode 200: Querying was successful
   :statuscode 409: No user is logged.
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/blockchains/(blockchain)/nodes

   By doing a PUT on this endpoint you will be able to add a new node to the list of nodes.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/eth/nodes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
        "name": "my_node",
        "endpoint": "http://localhost:8385",
        "owned": true,
        "weight": "40.30",
        "active": true
      }

   :resjson string name: Name and primary key of the node. This field has to be unique. This field cannot be empty or use the key ``etherscan``.
   :resjson string endpoint: rpc endpoint of the node. Will be used to query it.
   :resjson string owned: True if the user owns the node or false if is a public node.
   :resjson string weight: Weight of the node in the range of 0 to 100 with 2 decimals.
   :resjson string active: True if the node should be used or false if it shouldn't.

   :statuscode 200: Insertion was successful.
   :statuscode 409: No user is logged or entry couldn't be created.
   :statuscode 500: Internal rotki error

.. http:patch:: /api/(version)/blockchains/(blockchain)/nodes

   By doing a PATCH on this endpoint you will be able to edit an already existing node entry with the information provided.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/blockchains/eth/nodes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
        "identifier": 8,
        "name": "my_node",
        "endpoint": "http://localhost:8386",
        "owned": true,
        "weight": 80,
        "active": false
      }

   :resjson int identifier: Id of the node that will be edited.
   :resjson string name: Name of the node that will be edited.
   :resjson string endpoint: rpc endpoint of the node. Will be used to query it.
   :resjson string owned: True if the user owns the node or false if is a public node.
   :resjson string weight: Weight of the node in the range of 0 to 100 with 2 decimals.
   :resjson string active: True if the node should be used or false if it shouldn't.

   :statuscode 200: Update was successful.
   :statuscode 409: No user is logged or entry couldn't be updated.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/blockchains/(blockchain)/nodes

   By doing a DELETE on this endpoint you will be able to delete an already existing node.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/blockchains/eth/nodes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
        "identifier": 8
      }

   :resjson int identifier: Id of the node that will be deleted.

   :statuscode 200: Deletion was successful.
   :statuscode 409: No user is logged or failed to delete because the node name is not in the database.
   :statuscode 500: Internal rotki error

.. http:post:: /api/(version)/blockchains/(blockchain)/nodes

   By doing a POST on this endpoint the app will try to connect to the provided node. If no node is provided then the app will try to connect to all the nodes tracked for the chain.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/eth/nodes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
        "identifier": 8
      }

   :resjson int identifier[optional]: Id of the node that will be connected.

   **Example Response**:

      The following is an example response of querying Ethereum nodes information.

      .. sourcecode:: http

         HTTP/1.1 200 OK
         Content-Type: application/json

         {
             "result": {
                 "errors": [
                     {
                         "name": "Cloudflare",
                         "error": "Example error"
                     }
                 ]
             },
             "message": ""
         }

      :resjson list errors: A list with information about the web3 nodes that couldn't be connected. Empty if all the nodes were connected.
      :resjson string name: Name of the node.
      :resjson string error: Reason why the node wasn't connected.

   :statuscode 200: Connection logic executed.
   :statuscode 400: Wrong blockchain provided.
   :statuscode 409: No user is logged or failed because the blockchain is not valid or the node identifier is not in the database.
   :statuscode 500: Internal rotki error


Query the result of an ongoing backend task
===========================================

Async tasks belong to the client that spawned them. A client identifies itself with an optional ``X-Rotki-Client-Id`` header, sent both on the request that spawns a task and on the task endpoints below. Those endpoints only list, return or cancel the tasks spawned with the same header value, and a task of another client is reported as not found. Clients that send no header share the tasks spawned without one. The header only keeps several browsers or devices using the same backend session from taking each other's results. It is not an access control. A completed task whose result is not read within 30 minutes is dropped.

.. http:get:: /api/(version)/tasks

   By querying this endpoint without any given task id a list of all pending and all completed tasks is returned.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/tasks HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   The following is an example response of querying pending/completed tasks

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "pending": [4, 23],
              "completed": [2]
          },
          "message": ""
      }

   :resjson list result: A mapping of "pending" to a list of pending task ids, and of "completed" to completed task ids.

   :statuscode 200: Querying was successful
   :statuscode 500: Internal rotki error

.. http:get:: /api/(version)/tasks/(task_id)

   By querying this endpoint with a particular task identifier you can get the result of the task if it has finished and the result has not yet been queried. If the result is still in progress or if the result is not found appropriate responses are returned.

   The server checks access to a completed annual close again when the client
   collects its result. If access has been revoked, the owning client receives
   HTTP 200 with ``status: "completed"`` and ``status_code: 404``. The outcome
   contains only ``{"result": null, "message": "Annual close is disabled", "cause": "not_found"}``.
   This consumes the result, including any original error details. A second
   poll or a poll by another client returns HTTP 404. Another client cannot
   consume the owner's result.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/tasks/42 HTTP/1.1
      Host: localhost:5042

   **Example Completed Response**:

   The following is an example response of an async query to blockchain balances.

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "status": "completed",
              "outcome": {
                  "result": {"per_account": {"btc": { "standalone": {
                      "1Ec9S8KSw4UXXhqkoG3ZD31yjtModULKGg": {
                              "amount": "10",
                              "value": "70500.15"
                          }}
                  }},
                  "totals": {"assets": {"BTC": {"address": {"amount": "10", "value": "70500.15"}}}, "liabilities": {}}},
                  "message": ""
              },
              "status_code": 200
          },
          "message": ""
      }

   **Example Pending Response**:

   The following is an example response of an async query that is still in progress.

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "status": "pending",
              "outcome": null
          },
          "message": ""
      }

   **Example Not Found Response**:

   The following is an example response of an async query that does not exist.

   .. sourcecode:: http

      HTTP/1.1 404 OK
      Content-Type: application/json

      {
          "result": {
              "status": "not-found",
              "outcome": null
          },
          "message": "No task with the task id 42 found",
          "cause": "not_found"
      }

   :resjson string status: The status of the given task id. Can be one of ``"completed"``, ``"pending"`` and ``"not-found"``.
   :resjson any outcome: IF the result of the task id is not yet ready this should be ``null``. If the task has finished then this would contain the original task response, including the ``cause`` of a failed one. A task cancelled by the user or by a logout finishes with the ``cancelled`` cause.
   :resjson int status_code: Set once the task has finished: the status code the original endpoint query would have returned had it not been made async.

   :statuscode 200: The task's outcome is successfully returned or pending
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is currently logged in
   :statuscode 404: There is no task with the given task id
   :statuscode 500: Internal rotki error
   :statuscode 502: Problem contacting a remote service


Cancel ongoing async tasks
=============================

   .. http:delete:: /api/(version)/tasks/(task_id)

      By calling this endpoint with a particular task identifier you can cancel the ongoing task with that identifier. Keep in mind that this may leave stuff half-finished since the canceled task may be stopped in the middle.

      **Example Request**:

      .. http:example:: curl wget httpie python-requests

          DELETE /api/1/tasks/42 HTTP/1.1
          Host: localhost:5042

      **Example Response**:

      The following is an example response of a successfully canceled task

      .. sourcecode:: http

          HTTP/1.1 200 OK
          Content-Type: application/json

          {
              "result": true, "message": ""
          }

      :resjson bool result: True if the task was canceled and false otherwise.

      :statuscode 200: The task was successfully canceled.
      :statuscode 400: Provided JSON is in some way malformed.
      :statuscode 401: No user is currently logged in
      :statuscode 404: There is no task with the given task id.
      :statuscode 409: The annual close has started committing. Continue polling for its result.
      :statuscode 500: Internal rotki error


Trigger an async task
=====================

.. http:post:: /api/(version)/tasks/trigger

      Triggers an async task. This endpoint bypasses the normal background task scheduling
      and runs the task immediately.

      .. note::
          This endpoint can be queried asynchronously by using ``"async_query": true``.

      **Example Request:**

        .. http:example:: curl wget httpie python-requests

          POST /api/1/tasks/trigger HTTP/1.1
          Host: localhost:5042
          Content-Type: application/json;charset=UTF-8

          {"task": "historical_balance_processing"}

        :reqjson str task: Name of the task to run. Valid values are ``liquidity_pool_profit_processing``, ``historical_balance_processing``, ``cost_basis_reprocessing``, ``current_balance_detection``, ``asset_movement_matching`` and ``bridge_matching``. Both matching tasks require the premium capability ``asset_movement_matching``. ``cost_basis_reprocessing`` wipes materialized cost basis and triggers reprocessing, skipping the historical balance calculation when balances are already fresh (otherwise running it first), and reuses the ``historical_balance_processing_completed`` websocket message. ``current_balance_detection`` compares the balances derived from history events with the chain balances cached by the last balance refresh and records a data issue for each mismatch. Chains and addresses skipped through ``disabled_chain_queries`` are not compared, and neither are balances with an event newer than the last refresh of their chain. The result contains ``compared``, the number of buckets compared in this run, and a ``current_balance_detection_completed`` websocket message is sent when it ends. Starting ``historical_balance_processing`` or ``cost_basis_reprocessing`` cancels a running current balance detection, since the detection must not read the balances that processing rewrites.

        :reqjson optional[string] protocol: Restrict liquidity pool processing to one protocol, for example ``curve`` or ``balancer-v2``.
        :reqjson optional[int] chain_id: Numeric EVM chain ID of a user-marked pool. Supply with ``pool_address``.
        :reqjson optional[string] pool_address: Contract address of a user-marked pool. This pair selects the pool even if a protocol is supplied.

      With the accounting update enabled, posting ``{"task": "liquidity_pool_profit_processing"}``
      schedules all known protocols and user-marked pools. For one protocol, post
      ``{"task": "liquidity_pool_profit_processing", "protocol": "curve"}``.
      A true result means the task was scheduled. An incomplete pool selector, an active history
      fetch or another running LP task returns false. A scoped run leaves a pending full run due.

      **Example Response:**

        .. sourcecode:: http

          HTTP/1.1 200 OK
          Content-Type: application/json

          {
            "message": "",
            "result": true,
            "status_code": 200
          }

        :resjson bool result: True on success. For ``historical_balance_processing`` and ``cost_basis_reprocessing`` it is true when a run started or one is already running (in which case ``cost_basis_reprocessing`` still wipes materialized cost basis so the scheduler reprocesses it next), so a ``historical_balance_processing_completed`` websocket message will follow, and false when nothing started because a profit and loss report is gathering history events.
        :statuscode 200: Task started successfully
        :statuscode 401: User is not logged in
        :statuscode 403: Task is not available for the current premium tier
        :statuscode 404: ``liquidity_pool_profit_processing``, ``cost_basis_reprocessing`` or ``current_balance_detection`` was requested but the accounting update is disabled
        :statuscode 409: ``current_balance_detection`` could not start, because historical balance processing has not completed yet or history work, processing or another detection is running, or it was cancelled before finishing, for example by a historical balance processing run
        :statuscode 500: Internal Rotki error. For ``current_balance_detection`` also returned when the detection failed


Enable or disable the periodic task scheduler
=============================================

.. http:put:: /api/(version)/tasks/scheduler

      Enables or disables the periodic task scheduler. This should be called by the frontend
      once initial data loading is complete (transaction decoding, balances fetch, asset
      movement matching, historical balance processing). This ensures background tasks that
      require exclusive database write access (like backup sync) don't run during DB upgrades,
      migrations, and asset updates.

      **Example Request:**

        .. http:example:: curl wget httpie python-requests

          PUT /api/1/tasks/scheduler HTTP/1.1
          Host: localhost:5042
          Content-Type: application/json;charset=UTF-8

          {"enabled": true}

        :reqjson bool enabled: Whether to enable (true) or disable (false) the scheduler.

      **Example Response:**

        .. sourcecode:: http

          HTTP/1.1 200 OK
          Content-Type: application/json

          {
            "message": "",
            "result": {
              "enabled": true
            },
            "status_code": 200
          }

        :resjson object result: Object containing the new scheduler state
        :statuscode 200: Operation completed successfully
        :statuscode 401: User is not logged in
        :statuscode 500: Internal Rotki error


Query the latest price of assets
===================================

.. http:post:: /api/(version)/assets/prices/latest

   Querying this endpoint with a list of assets and a target asset will return a mapping of assets to their prices in the target asset and an integer representing the oracle the price was gotten from. Providing an empty list or no target asset is an error.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/prices/latest HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "assets": ["BTC", "ETH", "eip155:1/erc20:0x514910771AF9Ca656af840dff83E8264EcF986CA", "USD", "EUR"],
          "target_asset": "USD",
          "ignore_cache": true
      }

   :reqjson list assets: A list of assets to query their latest price.
   :reqjson string target_asset: The target asset against which to return the price of each asset in the list.
   :reqjson bool async_query: A boolean denoting whether the query should be made asynchronously or not. Missing defaults to false.
   :reqjson bool ignore_cache: A boolean denoting whether to ignore the latest price query cache. Missing defaults to false.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "assets": {
                  "BTC": ["34758.11", 1],
                  "ETH": ["1302.62", 2],
                  "EUR": ["1.209", 7],
                  "eip155:1/erc20:0x514910771AF9Ca656af840dff83E8264EcF986CA": ["20.29", 1],
                  "USD": ["1", 7]
              },
              "target_asset": "USD",
              "oracles": {
                "coingecko": 1,
                "cryptocompare": 2,
                "uniswapv2": 3,
                "uniswapv3": 4,
                "manualcurrent": 5,
                "blockchain": 6,
                "fiat": 7,
                "defillama": 8,
                "kraken": 9,
                "alchemy": 10,
                "moralis": 11,
                "birdeye": 12
              }
          },
          "message": ""
      }

   :resjson object result: A JSON object that contains the price of the assets in the target asset currency and the oracle used to query it.
   :resjson object assets: A map between an asset and its price.
   :resjson string target_asset: The target asset against which to return the price of each asset in the list.
   :resjson object oracles: A mapping of oracles to their integer id used.
   :statuscode 200: The USD prices have been successfully returned
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 500: Internal rotki error
   :statuscode 502: An external service used in the query such as cryptocompare/coingecko could not be reached or returned unexpected response.


Get current price and custom price for NFT assets
==================================================

.. http:post:: /api/(version)/nfts/prices

   Get current prices and whether they have been manually input or not for NFT assets.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/nfts/prices HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"lps_handling": "all_nfts"}

   :reqjson string[optional] lps_handling: A flag to specify how to handle LP NFTs. Possible values are `'all_nfts'` (default), `'only_lps'` and `'exclude_lps'`. You can use 'only_lps' if you want to only include LPs NFTs in the result or you can use 'exclude_lps' if you want NFTs not marked as LP positions.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {
                  "asset": "nft_uniqueid1",
                  "manually_input": true,
                  "price_asset": "ETH",
                  "price_in_asset": "1",
                  "price": "2505.13"
              }, {
                  "asset": "nft_uniqueid2",
                  "manually_input": false,
                  "price_asset": "USD",
                  "price_in_asset": "155.13",
                  "price": "155.13"
              }],
          "message": ""
      }

   :resjson object result: A list of results of assets along with their prices in the user's preferred currency.
   :statuscode 200: Successful query
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 409: Nft module is not activated.
   :statuscode 500: Internal rotki error
   :statuscode 502: An external service used in the query such as cryptocompare/coingecko could not be reached or returned unexpected response.


Get all manually input latest prices
====================================

.. http:post:: /api/(version)/assets/prices/latest/all

   Retrieve all the manually input latest prices stored in the database, including prices for nfts.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/prices/latest/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"to_asset": "EUR"}

   :reqjson string from_asset: Optional. Asset identifier to use as filter in the `from` side of the prices.
   :reqjson string to_asset: Optional. Asset identifier to use as filter in the `to` side of the prices.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
            {
              "from_asset": "ETH",
              "to_asset": "EUR",
              "price": "5"
            },
            {
              "from_asset": "USD",
              "to_asset": "EUR",
              "price": "25"
            },
            {
              "from_asset": "_nft_custom",
              "to_asset": "ETH",
              "price_in_asset": "1"
            }
          ],
          "message": ""
      }

   :resjson object result: A list of results with the prices along their `from_asset` and `to_asset`.
   :statuscode 200: Successful query
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error


Add manual current price for an asset
=============================================

.. http:put:: /api/(version)/assets/prices/latest

   Giving a unique asset identifier and a price via this endpoint stores the current price for an asset. If given, this overrides all other current prices. At the moment this will only work for non fungible assets.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/prices/latest HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "from_asset": "nft_unique_id",
          "to_asset": "EUR",
          "price": "150.55"
      }

   :reqjson string from_asset: The asset for which the price is given.
   :reqjson string to_asset: The asset against which the price is given.
   :reqjson string price: Custom price for the asset. Must be finite and non-negative.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: boolean for success
   :statuscode 200: Price successfully added
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 409: Nft module is not activated.
   :statuscode 500: Internal rotki error
   :statuscode 502: An external service used in the query such as cryptocompare/coingecko could not be reached or returned unexpected response.

Delete an asset that has manual price set
=============================================

.. http:delete:: /api/(version)/assets/prices/latest

   Deletes an asset that has as manual price set. IF the asset is not found or a manual price is not set a 409 is returned. At the moment this only works for nfts.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/prices/latest HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"asset": "uniquenftid1"}


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: boolean for success
   :statuscode 200: Successful deletion
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 409: Asset not found or no manual price exists or nft module not activated.
   :statuscode 500: Internal rotki error
   :statuscode 502: An external service used in the query such as cryptocompare/coingecko could not be reached or returned unexpected response.

Query the current exchange rate for select assets
======================================================

.. http:get:: /api/(version)/exchange_rates

   Querying this endpoint with a list of strings representing some assets will return a dictionary of their current exchange rates compared to USD. If an asset's price could not be queried then zero will be returned as the price.

   .. note::
      This endpoint also accepts parameters as query arguments. List as a query argument here would be given as: ``?currencies=EUR,CNY,GBP``

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchange_rates HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": true, "currencies": ["EUR", "CNY", "GBP", "BTC"]}

   :query strings-list currencies: A comma separated list of currencies to query. e.g.: /api/1/fiat_exchange_rates?currencies=EUR,CNY,GBP
   :reqjson list currencies: A list of assets to query

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"EUR": "0.8973438622", "CNY": "7.0837221823", "GBP": "0.7756191673", "BTC": "19420.23"},
          "message": ""
      }

   :resjson object result: A JSON object with each element being an asset symbol and each value its USD exchange rate. If a particular asset could not have its price queried, it will return a zero price.
   :statuscode 200: The exchange rates have been successfully returned
   :statuscode 400: Provided JSON is in some way malformed. Empty currencies list given
   :statuscode 500: Internal rotki error

Query the historical price of assets
======================================

.. http:post:: /api/(version)/assets/prices/historical

   Querying this endpoint with a list of lists of asset and timestamp, and a target asset will return an object with the price of the assets at the given timestamp in the target asset currency. Providing an empty list or no target asset is an error. Timestamps for which no price is found will be omitted from the response.
   With ``only_cache_period``, the endpoint uses cached prices within the specified number of seconds of each timestamp. If a direct price is missing, it can combine a cached USD quote with a cached exchange rate. Both prices must be within the requested window, and the exchange rate must be from the requested UTC day.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/prices/historical HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
          "assets_timestamp": [["BTC", 1579543935], ["BTC", 1611166335], ["GBP", 1579543935], ["EUR", 1548007935]],
          "target_asset": "USD"
       }

   :reqjson list assets_timestamp: A list of lists of asset and timestamp
   :reqjson string target_asset: The target asset against which to return the price of each asset in the list
   :reqjson integer only_cache_period: (Optional) Time period in seconds around each timestamp to search for cached prices. If omitted, falls back to querying historical prices

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "assets": {
                  "BTC": {
                      "1579543935": "24361.55",
                      "1611166335": "34966.64"
                  },
                  "EUR": {
                      "1548007935": "1.1402"
                  },
                  "GBP": {
                      "1579543935": "1.2999120493"
                  }
              },
              "target_asset": "USD"
          },
          "message": ""
      }

   :resjson object result: A JSON object that contains the price of each asset for the given timestamp in the target asset currency.
   :resjson object assets: A map between an asset and a map that contains the asset price at the specific timestamp.
   :resjson string target_asset: The target asset against which to return the price of each asset in the list.
   :statuscode 200: The historical USD prices have been successfully returned
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 500: Internal rotki error
   :statuscode 502: An external service used in the query such as cryptocompare/coingecko could not be reached or returned unexpected response.



.. http:put:: /api/(version)/assets/prices/historical

    Adds the price of an asset against another asset at a certain timestamp to the database. If a historical price for the specified asset pair, timestamp and ``source_type`` already exists, it is replaced with the new price provided.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/prices/historical HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
            "from_asset": "eip155:1/erc20:0xD71eCFF9342A5Ced620049e616c5035F1dB98620",
            "to_asset": "USD",
            "timestamp": 1611166335,
            "price": "1.20",
            "source_type": "coingecko"
       }

   :reqjson string from_asset: The asset for which the price is given.
   :reqjson string to_asset: The asset against which the price is given.
   :reqjson int timestamp: The unix timestamp for which to save the price.
   :reqjson string price: Price at the timestamp given. Must be finite and non-negative.
   :reqjson string source_type: Required. Historical price source/oracle. Common values include ``manual``, ``coingecko``, ``cryptocompare``, ``fiat``, ``defillama``, ``uniswapv2``, ``uniswapv3`` and ``alchemy``.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson object result: true if the historical price was correctly stored in the database, false otherwise.
   :statuscode 200: Operation sent to database.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 500: Internal rotki error


.. http:patch:: /api/(version)/assets/prices/historical

    Edits a previously stored historical price entry if it already exists in the database for the provided asset pair, timestamp and ``source_type``. Returns false if no entry was updated.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/assets/prices/historical HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
            "from_asset": "eip155:1/erc20:0xD71eCFF9342A5Ced620049e616c5035F1dB98620",
            "to_asset": "USD",
            "timestamp": 1611166335,
            "price": "1.20",
            "source_type": "coingecko"
       }

   :reqjson string from_asset: The asset for which the price is given.
   :reqjson string to_asset: The asset against which the price is given.
   :reqjson int timestamp: The unix timestamp for which the price was saved.
   :reqjson string price: New price at the timestamp given. Must be finite and non-negative.
   :reqjson string source_type: Required. Historical price source/oracle.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson object result: true if any entry was updated, false otherwise.
   :statuscode 200: Operation sent to database.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 500: Internal rotki error


.. http:get:: /api/(version)/assets/prices/historical

    Queries prices of an asset against another asset at a certain timestamp to the database.
    If none of the fields are provided returns all the prices manually added.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/prices/historical HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
          "from_asset": "eip155:1/erc20:0xD71eCFF9342A5Ced620049e616c5035F1dB98620"
       }

   :reqjson string from_asset: Optional. The from_asset for which the price is retrieved.
   :reqjson string to_asset: Optional. The to_asset for which the price is retrieved.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
            {
              "from_asset": "eip155:1/erc20:0xD533a949740bb3306d119CC777fa900bA034cd52",
              "to_asset": "USD",
              "timestamp": 1611166335,
              "price": "1.20"
            },
            {
              "from_asset": "eip155:1/erc20:0xD533a949740bb3306d119CC777fa900bA034cd52",
              "to_asset": "USD",
              "timestamp": 1611166340,
              "price": "1.40"
            }
          ],
          "message": ""
      }

   :resjson object result: List with information for each historical price.
   :statuscode 200: Operation executed.
   :statuscode 400: Provided information is in some way malformed.
   :statuscode 500: Internal rotki error


.. http:delete:: /api/(version)/assets/prices/historical

    Deletes a historical price of an asset against another asset at a certain timestamp from the database for the provided ``source_type``.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/prices/historical HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
        "from_asset": "eip155:1/erc20:0xD71eCFF9342A5Ced620049e616c5035F1dB98620",
        "to_asset": "USD",
        "timestamp": 1611166335,
        "source_type": "coingecko"
       }

   :reqjson string from_asset: The asset for which the price is given.
   :reqjson string to_asset: The asset against which the price is given.
   :reqjson int timestamp: The unix timestamp for which to save the price.
   :reqjson string source_type: Required. Historical price source/oracle.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

   :statuscode 200: true if any entry was deleted, false otherwise.
   :statuscode 400: Provided information is in some way malformed.
   :statuscode 500: Internal rotki error


Get the supported banks
=======================

.. http:get:: /api/(version)/banks/supported

   Doing a GET on this endpoint returns the manifest of every bank connector rotki ships. The manifest is what a setup UI needs to render the connection form generically: the credential fields (``secrets``, each with the ``slot`` it is stored in, a ``label`` and a ``description``), the ``auth_flow`` as a list of auth primitives, the access tier, capabilities and user-facing ``setup_notes``. ``connector`` names the connector when adding a connection. Every bank connection puts its balances and history at the shared ``banks`` location.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
              "connector": "qonto",
              "display_name": "Qonto",
              "access_tier": "official api",
              "capabilities": ["balances", "transactions"],
              "auth_flow": [{"primitive": "static secret"}],
              "secrets": [
                  {"slot": "api_key", "label": "Login", "description": "The organization login shown next to the API key in the Qonto app"},
                  {"slot": "api_secret", "label": "Secret key", "description": "The secret key generated together with the login"}
              ],
              "maintainer": "rotki",
              "version": "1.0.0",
              "docs_url": "https://docs.qonto.com",
              "setup_notes": ["In the Qonto web app go to Settings > Integrations & Partners > API key and generate a key. ..."]
          }],
          "message": ""
      }

   :statuscode 200: Manifests returned
   :statuscode 500: Internal rotki error

Get, add, edit or remove bank connections
==========================================

.. http:get:: /api/(version)/banks

   Doing a GET on this endpoint returns the bank connections of the logged in user with their sync status.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
              "identifier": "4c1f6e0a-8a55-4d4b-9c1e-2b1f0c7d9e10",
              "name": "Qonto main",
              "connector": "qonto",
              "location": "banks",
              "display_name": "Qonto",
              "sync_status": {
                  "running": false,
                  "last_sync_ts": 1757595000,
                  "last_error": null,
                  "auth_challenge": null,
                  "auth_expired": false
              }
          }],
          "message": ""
      }

   :resjson list result: One entry per connection. ``identifier`` is the connection's stable identifier, which every other bank endpoint takes and which survives renames. ``location`` is the location its balances and history belong to. ``sync_status.last_sync_ts`` is the time of the last successful history sync in this session, ``last_error`` the message of the last failed one or, when no sync error is set, of the last failed balance query until a balance query succeeds. ``running`` is whether a sync is in progress. ``auth_challenge`` is the authentication the bank is waiting on, or ``null``. ``auth_challenge`` stays until it is answered or dropped with ``DELETE /banks/auth``, since only the bank knows when it lapsed. ``auth_expired`` is ``true`` once the bank rejected the last pending authentication, until the bank raises a fresh challenge, an answer is accepted or a sync succeeds.
   :statuscode 200: Connections returned
   :statuscode 401: No user is logged in
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/banks

   Doing a PUT on this endpoint with a bank connector, a name for the connection and the credentials the connector's manifest declares validates the credentials against the bank and saves the connection.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/banks HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"connector": "qonto", "name": "Qonto main", "credentials": {"api_key": "the-login", "api_secret": "the-secret-key"}}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"success": true, "identifier": "4c1f6e0a-8a55-4d4b-9c1e-2b1f0c7d9e10", "history_start_ts": null},
          "message": ""
      }

   :reqjson string connector: The bank connector. One of the ``connector`` values returned by ``/banks/supported``.
   :reqjson string name: A name for this connection. Unique across bank connections.
   :reqjson object credentials: One string per credential ``slot`` of the connector's manifest. Every declared slot is required. For Qonto ``api_key`` is the login and ``api_secret`` the secret key of the organization's API key.
   :resjson string identifier: The identifier of the new connection.
   :resjson int history_start_ts: The oldest time the bank serves history for, or ``null`` if it serves all of it.
   :statuscode 200: The connection was added
   :statuscode 202: The bank asks for an authentication, such as a TAN. The result is the challenge together with the ``identifier`` to answer it under at ``/banks/auth``.
   :statuscode 400: Malformed JSON, or the credentials do not fit the bank's manifest
   :statuscode 401: No user is logged in
   :statuscode 409: The bank rejected the credentials, or a connection with this name exists
   :statuscode 500: Internal rotki error

.. http:patch:: /api/(version)/banks

   Doing a PATCH on this endpoint renames a connection and/or replaces some of its credentials. New credentials are validated against the bank before they are saved.

   :reqjson string identifier: The identifier of the connection
   :reqjson string new_name: Optional. The new name
   :reqjson object credentials: Optional. The credential slots to replace, any subset of the manifest's slots
   :statuscode 200: The connection was edited
   :statuscode 400: Malformed JSON, or the credentials do not fit the bank's manifest
   :statuscode 401: No user is logged in
   :statuscode 409: The connection does not exist, the bank rejected the new credentials, or the new name is taken
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/banks

   Doing a DELETE on this endpoint removes a connection: its credentials, sync cursors and query ranges. History events already pulled stay.

   :reqjson string identifier: The identifier of the connection
   :statuscode 200: The connection was removed
   :statuscode 400: Malformed JSON
   :statuscode 401: No user is logged in
   :statuscode 409: The connection does not exist
   :statuscode 500: Internal rotki error

Answer a bank authentication
============================

.. http:post:: /api/(version)/banks/auth

   Doing a POST on this endpoint answers the authentication a connection's bank is waiting on (for FinTS, a TAN), during setup or later. A connection still being set up is saved once its answer is accepted.

   :reqjson string identifier: The identifier of the connection, or of the setup the challenge came from
   :reqjson string response: Optional. What the user typed, such as the TAN. Omitted for an approval in the bank's app.
   :statuscode 200: Accepted. ``result`` is ``true``, or for a setup the same object ``PUT /banks`` returns. A history sync the authentication interrupted is resumed; if it fails, the failure shows under the connection's ``last_error``.
   :statuscode 202: The bank asks for a further authentication. ``result`` is the new challenge, as in ``auth_challenge``.
   :statuscode 401: No user is logged in
   :statuscode 409: The answer could not be sent or was refused, and the challenge is still pending, so it can be answered again
   :statuscode 410: The bank rejected or expired the challenge and dropped it, or the bank refused a setup after accepting its answer. A connection is marked ``auth_expired`` and its next sync asks for a fresh one; a setup has to start over.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/banks/auth

   Doing a DELETE on this endpoint drops the challenge a connection is waiting on, so its next query asks the bank for a fresh one, or drops a setup waiting on one. Only the bank knows when a challenge lapsed, so this is how a user starts over from one they will not answer.

   :reqjson string identifier: The identifier of the connection, or of the setup the challenge came from
   :statuscode 200: The challenge, or the setup, was dropped
   :statuscode 400: Malformed JSON
   :statuscode 401: No user is logged in
   :statuscode 409: No such connection or setup exists
   :statuscode 500: Internal rotki error

Sync bank transactions
======================

.. http:post:: /api/(version)/banks/sync

   Doing a POST on this endpoint pulls new transactions of one connection (``identifier``), of every connection of a connector (``connector``) or of every bank connection (no arguments) into the history events. Syncs are incremental from each account's cursor and re-running one never duplicates a transaction. Banks are also synced by the periodic history query, like exchanges.

   :reqjson string connector: Optional. The bank connector whose connections to sync
   :reqjson string identifier: Optional. The connection to sync
   :reqjson bool async_query: Optional. If true the query is made asynchronously.
   :statuscode 200: Synced
   :statuscode 400: Malformed JSON
   :statuscode 401: No user is logged in
   :statuscode 409: The connection does not exist
   :statuscode 502: The bank could not be queried. The message says which connection failed and why; ``GET /banks`` shows it under ``last_error`` too.
   :statuscode 500: Internal rotki error

Query bank balances
===================

.. http:get:: /api/(version)/banks/balances
.. http:get:: /api/(version)/banks/balances/(connector)

   Doing a GET on this endpoint returns aggregate balances and the individual connections with their account balances. The optional connector path limits the result to that connector's connections. Omitting it (``/banks/balances``) queries every bank connection.

   :reqjson string identifier: Optional. Limit the query to one connection by its stable identifier.
   :reqjson bool async_query: Optional. If true the query is made asynchronously.
   :reqjson bool ignore_cache: Optional. If true the bank is queried even if a recent result is cached.
   :reqjson string value_threshold: Optional. Only balances above this value are returned.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "aggregate": {"EUR": {"amount": "2201.82", "value": "2380.11"}},
              "connections": [{
                  "identifier": "4c1f6e0a-8a55-4d4b-9c1e-2b1f0c7d9e10",
                  "connector": "qonto",
                  "name": "Qonto main",
                  "balances": {"EUR": {"amount": "2201.82", "value": "2380.11"}},
                  "accounts": [{
                      "identifier": "account-1",
                      "name": "Main account",
                      "iban": null,
                      "asset": "EUR",
                      "amount": "2201.82",
                      "value": "2380.11"
                  }]
              }]
          },
          "message": ""
      }

   :statuscode 200: Balances returned. A connection that failed to answer is left out of ``connections``, ``message`` says why, and ``GET /banks`` shows it under that connection's ``last_error``.
   :statuscode 401: No user is logged in
   :statuscode 409: No connection exists for the bank, or every connection failed to answer
   :statuscode 500: Internal rotki error

Get a list of setup exchanges
==============================

.. http:get:: /api/(version)/exchanges

   Doing a GET on this endpoint will return the exchange connections of the logged in user.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchanges HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
               {"identifier": "0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f", "name": "kraken1", "connector": "kraken", "location": "kraken", "kraken_account_type": "starter"},
               {"identifier": "7d2e9a4b-1c3f-4e5a-9b8c-0f1e2d3c4b5a", "name": "okx1", "connector": "okx", "location": "okx", "region": "global", "okx_location": "global"},
               {"identifier": "9e4f1a2b-3c5d-4e6f-8a7b-1c2d3e4f5a6b", "name": "bybit1", "connector": "bybit", "location": "bybit", "region": "eea"},
               {"identifier": "c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d", "name": "binance1", "connector": "binance", "location": "binance"}
           ],
          "message": ""
      }

   :resjson list result: One entry per connection. ``identifier`` is the connection's stable identifier, which the other exchange endpoints take and which survives renames. ``connector`` is the exchange integration that queries it and ``location`` the location its data belongs to. Kraken entries also have the ``kraken_account_type`` and entries of exchanges with regional entities (Bybit, Gate and OKX) also have the ``region``. Gate and OKX also return their legacy ``gate_location`` and ``okx_location`` fields, respectively.
   :statuscode 200: The exchanges list has been successfully setup
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error

Get the supported exchange connectors
======================================

.. http:get:: /api/(version)/exchanges/supported

   Doing a GET on this endpoint returns every exchange connector a connection can be set up with, and what its setup needs.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchanges/supported HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {"connector": "kraken", "location": "kraken", "is_exchange_with_passphrase": false, "is_exchange_without_api_secret": false, "experimental": false},
              {"connector": "bybit", "location": "bybit", "is_exchange_with_passphrase": false, "is_exchange_without_api_secret": false, "experimental": false, "regions": ["global", "eea"]},
              {"connector": "kucoin", "location": "kucoin", "is_exchange_with_passphrase": true, "is_exchange_without_api_secret": false, "experimental": false},
              {"connector": "bitpanda", "location": "bitpanda", "is_exchange_with_passphrase": false, "is_exchange_without_api_secret": true, "experimental": false}
          ],
          "message": ""
      }

   :resjson string connector: The value to pass as ``connector`` when setting up a connection
   :resjson string location: The location the data of its connections belongs to
   :resjson bool is_exchange_with_passphrase: Whether the setup needs a passphrase
   :resjson bool is_exchange_without_api_secret: Whether the setup needs no API secret
   :resjson bool experimental: Whether the connector is experimental
   :resjson list[string] regions: Optional. If the exchange has regional entities served by different API endpoints, the valid values of the exchange's ``region``, the default one first.
   :statuscode 200: Connectors returned
   :statuscode 500: Internal rotki error

Setup or remove an exchange
============================

.. http:put:: /api/(version)/exchanges

   Doing a PUT on this endpoint with an exchange connector, a name, api key and secret will set up a connection to the exchange for the current user. Also for some exchanges additional optional info can be provided.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/exchanges HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"name": "my kraken key", "connector": "kraken", "api_key": "ddddd", "api_secret": "ffffff", "passphrase": "secret", "binance_markets": ["ETHUSDC", "BTCUSDC"]}

   :reqjson string name: A name to give to this exchange's key. Unique per connector.
   :reqjson string connector: The exchange connector to set up. One of the connectors returned by ``/exchanges/supported``.
   :reqjson string api_key: The api key with which to setup the exchange
   :reqjson string api_secret: The API secret for the exchange. Required for all exchanges except Bitpanda, which only uses API key.
   :reqjson string passphrase: An optional passphrase, only for exchanges, like coinbase pro, which need a passphrase.
   :reqjson string kraken_account_type: An optional setting for kraken. The type of the user's kraken account. Valid values are "starter", "intermediate" and "pro".
   :reqjson string region: An optional setting. The regional entity of the user's account, which decides the API endpoint used. Only for Bybit (valid values "global" and "eea"), Gate (valid values "global", "europe" and "us") and OKX (valid values "global", "eea" and "us"). Defaults to "global" when the exchange is set up. Gate and OKX also accept their legacy ``gate_location`` and ``okx_location`` fields, respectively. The legacy field and ``region`` must agree when both are supplied.
   :reqjson list binance_markets: An optional setting for binance and binanceus. A list of string for markets that should be queried.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"identifier": "0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f"},
          "message": ""
      }

   :resjson string identifier: The identifier of the new connection
   :statuscode 200: The exchange has been successfully setup
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in
   :statuscode 409: The exchange has already been registered. The API key/secret is invalid or some other error.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/exchanges

   Doing a DELETE on this endpoint for a connection identifier will delete the exchange connection from the database for the current user.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/exchanges HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"identifier": "0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f"}

   :reqjson string identifier: The identifier of the connection to delete

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: A boolean indicating success or failure
   :statuscode 200: The exchange has been successfully deleted
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in.
   :statuscode 409: The exchange is not registered or some other error
   :statuscode 500: Internal rotki error

Edit an exchange entry
========================

.. http:patch:: /api/(version)/exchanges

   Doing a PATCH on this endpoint with a connection identifier and the various attributes will result in editing it.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/exchanges HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"identifier": "0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f", "new_name": "my_kraken", "api_key": "my_new_api_key", "api_secret": "my_new_api_secret", "passphrase": "my_new_passphrase", "kraken_account_type": "intermediate"}

   :reqjson string identifier: The identifier of the connection to edit
   :reqjson string new_name: Optional. If given this will be the new name for the exchange credentials.
   :reqjson string api_key: Optional. If given this will be the new api key for the exchange credentials.
   :reqjson string api_secret: Optional. If given this will be the new api secret for the exchange credentials.
   :reqjson string passphrase: Optional. If given this will be the new passphrase. Only for exchanges, like coinbase pro, which need a passphrase.
   :reqjson string kraken_account_type: Optional. An optional setting for kraken. The type of the user's kraken account. Valid values are "starter", "intermediate" and "pro".
   :reqjson string region: Optional. The regional entity of the user's account, which decides the API endpoint used. Only for Bybit (valid values "global" and "eea"), Gate (valid values "global", "europe" and "us") and OKX (valid values "global", "eea" and "us"). Gate and OKX also accept their legacy ``gate_location`` and ``okx_location`` fields, respectively. The legacy field and ``region`` must agree when both are supplied.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: A boolean indicating success if all went well. If there is an error then the usual result: null and message having a value format is followed.
   :statuscode 200: The exchange has been successfully edited
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in.
   :statuscode 409: The exchange can not be found. The new exchange credentials were invalid.
   :statuscode 500: Internal rotki error

Querying the balances of exchanges
====================================

.. http:get:: /api/(version)/exchanges/balances/(location)

   Doing a GET on the appropriate exchanges balances endpoint will return the balances of each exchange connection of that location, along with the location's total. The response has the same format as querying all exchanges, limited to that location. If a value threshold is provided, only the location's total is filtered; the balances of each connection are still returned in full.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``. Passing it as a query argument here would be given as: ``?async_query=true``.

   .. note::
      This endpoint uses a cache. If queried within the ``CACHE_TIME`` the cached value will be returned. If you want to skip the cache add the ``ignore_cache: true`` argument. Can also be passed as a query argument.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchanges/balances/binance?value_threshold=1000 HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :reqjson bool ignore_cache: Boolean denoting whether to ignore the cache for this query or not.
   :param bool async_query: Boolean denoting whether this is an asynchronous query or not
   :param bool ignore_cache: Boolean denoting whether to ignore the cache for this query or not.
   :query decimal value_threshold: Optional. If provided, only the location totals include balances with value greater than this threshold. This is in the user's preferred currency. The balances of each connection are not filtered.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "per_account": {
                  "binance": {
                      "c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d": {
                          "BTC": {"amount": "1", "value": "7540.15"},
                          "ETH": {"amount": "10", "value": "1650.53"}
                      }
                  }
              },
              "totals": {
                  "binance": {
                      "BTC": {"amount": "1", "value": "7540.15"},
                      "ETH": {"amount": "10", "value": "1650.53"}
                  }
              }
          },
          "message": ""
      }

   :resjson object result: The balances of the location's exchange connections. See `the query of all exchanges <balances_result_>`_ for each key.
   :statuscode 200: Balances successfully queried, for at least one of the location's connections.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Exchange is not registered or none of its connections could be queried. Check error message for details.
   :statuscode 500: Internal rotki error

.. http:get:: /api/(version)/exchanges/balances

   Doing a GET on the exchanges balances endpoint will return the balances of each exchange connection, along with the total of each location. If a value threshold is provided, only the totals are filtered; the balances of each connection are still returned in full.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchanges/balances?value_threshold=1000 HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :param bool async_query: Boolean denoting whether this is an asynchronous query or not
   :query decimal value_threshold: Optional. If provided, only the location totals include balances with value greater than this threshold. This is in the user's preferred currency. The balances of each connection are not filtered.

   .. _balances_result:

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "per_account": {
                  "kraken": {
                      "0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f": {
                          "BTC": {"amount": "1", "value": "7540.15"}
                      },
                      "e5f7a9c1-2b4d-4f6a-8c0e-1a3b5d7f9e2c": {
                          "BTC": {"amount": "0.5", "value": "3770.07"},
                          "ETH": {"amount": "10", "value": "1650.53"}
                      }
                  }
              },
              "totals": {
                  "kraken": {
                      "BTC": {"amount": "1.5", "value": "11310.22"},
                      "ETH": {"amount": "10", "value": "1650.53"}
                  }
              },
              "failed_accounts": {
                  "binance": {
                      "c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d": {
                          "message": "Binance API request failed",
                          "cause": "network"
                      }
                  }
              }
          },
          "message": "Binance API request failed"
      }

   :resjson object per_account: The balances of each connection, keyed by location and then by the connection's ``identifier`` from ``GET /exchanges``. Each balance is keyed by asset identifier and has the ``amount`` held and its ``value``. All holdings of a connection are always returned, even when ``value_threshold`` is set, so the value of the account is not understated.
   :resjson object totals: The balances of each location, adding up its connections. The threshold is applied to the added up value, so an asset below the threshold in every connection can still be above it here.
   :resjson object failed_accounts: Only present when some connections could not be queried. Maps each location to its failed connections, each with the ``message`` saying what failed and the ``cause`` saying why, using the same values as a failed response's ``cause``. They are not part of ``per_account`` and ``totals``. The response ``message`` also describes the failures.
   :statuscode 200: Balances successfully queried, for at least one connection.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: No connection could be queried, or none exists. Check error message and ``cause`` for details.
   :statuscode 500: Internal rotki error


Purging locally saved data for exchanges
=========================================

.. http:delete:: /api/(version)/exchanges/data
.. http:delete:: /api/(version)/exchanges/data/(location)

   Doing a DELETE on the appropriate exchanges trades endpoint will delete the cached trades, deposits and withdrawals for that exchange. If no exchange is given then all exchanges will be affected. Next time exchange history is queried, everything will be queried again, and may take some time.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/exchanges/data/binance HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"data_type": "trades"}

   :reqjson string data_type: Optional. What to purge, one of ``"all"``, ``"trades"``, ``"asset_movements"`` or ``"other"``. Defaults to ``"all"``.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": true, "message": "" }

   :statuscode 200: Data successfully purged.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Exchange is not registered or some other error. Check error message for details.
   :statuscode 500: Internal rotki error

Managing blockchain transactions
==================================

Get latest raw blockchain transaction timestamps
------------------------------------------------

.. http:get:: /api/(version)/blockchains/transactions/latest

   Returns the latest locally saved raw transaction timestamp for every blockchain that supports
   transaction history, together with the latest timestamp for each address associated with those
   transactions. This reads the raw transaction and transaction-address mapping tables, so deleting
   decoded history events does not change the result. A chain without raw transactions has a
   ``latest_timestamp`` of ``0`` and an empty ``addresses`` object.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/transactions/latest HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "eth": {
            "latest_timestamp": 1754300000,
            "addresses": {
              "0x9531c059098e3d194ff87febb587ab07b30b1306": 1754200000
            }
          },
          "optimism": {"latest_timestamp": 0, "addresses": {}},
          "polygon_pos": {"latest_timestamp": 0, "addresses": {}},
          "arbitrum_one": {"latest_timestamp": 0, "addresses": {}},
          "base": {"latest_timestamp": 0, "addresses": {}},
          "hyperliquid": {"latest_timestamp": 0, "addresses": {}},
          "gnosis": {"latest_timestamp": 0, "addresses": {}},
          "scroll": {"latest_timestamp": 0, "addresses": {}},
          "binance_sc": {"latest_timestamp": 0, "addresses": {}},
          "monad": {"latest_timestamp": 0, "addresses": {}},
          "sonic": {"latest_timestamp": 0, "addresses": {}},
          "ink": {"latest_timestamp": 0, "addresses": {}},
          "robinhood": {"latest_timestamp": 0, "addresses": {}},
          "zksync_lite": {"latest_timestamp": 0, "addresses": {}},
          "btc": {"latest_timestamp": 0, "addresses": {}},
          "bch": {"latest_timestamp": 0, "addresses": {}},
          "solana": {"latest_timestamp": 0, "addresses": {}}
        },
        "message": ""
      }

   :query boolean async_query: If true, the endpoint returns an asynchronous task identifier.
   :resjson object result: Mapping of serialized blockchain identifiers to timestamp information.
   :resjson integer result[chain].latest_timestamp: Latest raw transaction timestamp for the chain in Unix seconds, or ``0`` if none is saved.
   :resjson object result[chain].addresses: Mapping of associated addresses to their latest raw transaction timestamp in Unix seconds.
   :statuscode 200: Timestamps were returned successfully.
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/blockchains/transactions

   Doing a DELETE on the blockchain transactions endpoint will delete locally saved transaction data. If nothing is given all transaction data will be deleted. Can specify the chain to only delete all transactions of that chain. Or even further chain and tx_hash to delete only a specific transaction's data (although this is only supported for EVM and EVM-like chains). If chain is Bitcoin or Bitcoin Cash, the cached last queried block will also be deleted to allow all txs to be requeried.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/blockchains/transactions HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"chain": "eth", "tx_ref": "0x6826b8646578ff457ba01bfe6a2cc77e3d6e40a849e45a97ca12dfd9150cd901"}

   :reqjson string chain: Optional. The name of the chain for which to delete transaction. ``"eth"``, ``"optimism"``, ``"zksync_lite"`` etc. If not given all transactions for all chains are purged. This is using the backend's SupportedBlockchain with the limitation being only chains for which we save transactions.
   :reqjson string tx_ref: Optional. The transaction to delete. If given only the specific transaction is deleted. This should always be given in combination with the chain argument.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": true, "message": "" }

   :statuscode 200: Data successfully purged.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged.
   :statuscode 409: Other error. Check error message for details.
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/blockchains/transactions

   Doing a PUT on this endpoint will add a transaction to the database and associate it with the provided address. Supports EVM chains and Solana.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request (EVM)**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/transactions HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "blockchain": "ethereum",
        "tx_ref": "0x65d53653c584cde22e559cec4667a7278f75966360590b725d87055fb17552ba",
        "associated_address": "0xb8553D9ee35dd23BB96fbd679E651B929821969B",
        "async_query": true
      }

   **Example Request (Solana)**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/transactions HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "blockchain": "solana",
        "tx_ref": "5VERv8NMvzbJMEkV8xnrLkEaWRtSz9CosKDYjCJjBRnbJLgp8uirBgmQpjKhoR4tjF3ZpRzrFmBV6UjKdiSZkQUW",
        "associated_address": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",
        "async_query": true
      }

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not.
   :reqjson str blockchain: The blockchain name for the transaction to be added (e.g. ``"ethereum"``, ``"optimism"``, ``"solana"``).
   :reqjson str tx_ref: The transaction reference (hash for EVM chains, signature for Solana) to be added.
   :reqjson str associated_address: The address to be associated with the transaction. The address must be one that is already tracked by rotki.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: It contains a boolean representing the status of the request.

   :statuscode 200: The transaction was saved successfully.
   :statuscode 400: Provided JSON is in some way malformed. Transaction is already present in DB. Address provided is not tracked by rotki.
   :statuscode 404: Transaction reference not found for the specified blockchain.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as etherscan could not be reached or returned unexpected response.

.. http:get:: /api/(version)/blockchains/evm/transactions/lookup

   Doing a GET on this endpoint will look up metadata for an EVM transaction. If the transaction and its receipt are already present in the database, the saved data is returned. Otherwise rotki will query the chain, validate that the transaction exists, save the transaction and receipt data, and return the metadata.

   This is useful for forms that accept an EVM transaction hash and need to auto-populate transaction-derived fields such as the timestamp.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/evm/transactions/lookup HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "async_query": false,
        "tx_hash": "0x65d53653c584cde22e559cec4667a7278f75966360590b725d87055fb17552ba",
        "evm_chain": "ethereum",
        "related_address": "0xb8553D9ee35dd23BB96fbd679E651B929821969B"
      }

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not.
   :reqjson str tx_hash: The EVM transaction hash to look up.
   :reqjson str evm_chain: The EVM chain name for the transaction, e.g. ``"ethereum"``, ``"optimism"`` or ``"base"``.
   :reqjson str related_address: A tracked address on the requested EVM chain to relate to the transaction when it needs to be fetched and saved.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "tx_hash": "0x65d53653c584cde22e559cec4667a7278f75966360590b725d87055fb17552ba",
          "evm_chain": "ethereum",
          "timestamp": 1713350400,
          "block_number": 19680000,
          "from_address": "0xb8553D9ee35dd23BB96fbd679E651B929821969B",
          "to_address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
          "value": "0",
          "gas": "21000",
          "gas_price": "1000000000",
          "gas_used": "21000",
          "nonce": 7,
          "was_fetched": true
        },
        "message": ""
      }

   :resjson object result: The transaction metadata.
   :resjson string result.tx_hash: The transaction hash.
   :resjson string result.evm_chain: The EVM chain name.
   :resjson int result.timestamp: The transaction timestamp in seconds.
   :resjson int result.block_number: The block number containing the transaction.
   :resjson string result.from_address: The transaction sender.
   :resjson string result.to_address: The transaction recipient. Can be null for contract creation transactions.
   :resjson string result.value: The native token value transferred, in wei.
   :resjson string result.gas: The transaction gas limit.
   :resjson string result.gas_price: The transaction gas price.
   :resjson string result.gas_used: The gas used by the transaction.
   :resjson int result.nonce: The sender nonce.
   :resjson bool result.was_fetched: True if rotki had to query and save the transaction before returning it. False if transaction and receipt data were already present in the database.

   :statuscode 200: Transaction metadata was returned successfully.
   :statuscode 400: Provided JSON is in some way malformed, the transaction hash/chain is invalid, or ``related_address`` is not tracked on the requested chain.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The transaction does not exist on the requested chain.
   :statuscode 409: Temporary external service/node error. The request can be retried.
   :statuscode 500: Internal rotki error.
   :statuscode 502: The transaction data could not be deserialized or an external service/node returned an unexpected response.

.. http:post:: /api/(version)/blockchains/transactions

   Doing a POST on the blockchain transactions endpoint will refresh/query blockchain transactions for the specified accounts within the given time range.

   If a Solana account query fails or discovered transactions are still missing, the sync reports
   incomplete history (HTTP 503 for synchronous requests). Stored transactions are retained.
   Sync retries outstanding signatures even if no new signatures are discovered. After five
   null RPC responses or deserialization failures for a signature on an account, sync logs the
   gap and stops reporting it as a failure. The transaction may still be missing from history.
   Network errors and rate limits do not count toward this limit.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/transactions HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "async_query": true,
        "from_timestamp": 1451606400,
        "to_timestamp": 1571663098,
        "accounts": [
          {"address": "0x9531C059098e3d194fF87FebB587aB07B30B1306", "blockchain": "eth"},
          {"address": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12", "blockchain": "optimism"},
          {"address": "DYH6x4JoTXUUc4GJUcBYv4gPRApbfTsoZEeD318ernQY", "blockchain": "solana"}
        ]
      }

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not.
   :reqjson int from_timestamp: The timestamp from which to start querying transactions. Given in unix time.
   :reqjson int to_timestamp: The timestamp until which to query transactions. Given in unix time.
   :reqjson list[object] accounts: Optional. A list of blockchain account objects. If not provided, transactions for all tracked accounts will be refreshed.
   :reqjsonarr string address: The address of the account.
   :reqjsonarr string blockchain: The blockchain of the account (e.g., ``"eth"``, ``"optimism"``, ``"polygon_pos"``, ``"solana"``).

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean indicating whether the transaction refresh was successful.

   :statuscode 200: Transactions were successfully refreshed.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: User is not logged in or some other error. Check error message for details.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as etherscan could not be reached or returned unexpected response.
   :statuscode 503: The transactions of some accounts could not be fully queried, for example because every indexer failed. The rest of the query completed, and the missing ranges are retried by the next query.


Decode transactions that haven't been decoded yet
=================================================

.. http:post:: /api/(version)/blockchains/transactions/decode

   Doing a POST on the transactions decoding endpoint will start the decoding process for all the transactions that haven't been decoded yet for the given chain. Transactions already decoded won't be re-decoded unless ignore_cache is set to true.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/transactions/decode HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": false,
              "ignore_cache": false,
          "chain": "eth"
      }

   :reqjson bool ignore_cache: Defaults to false. If set to true then all events will be redecoded, not only those that have not yet been decoded. Transactions with customized or matched events are left as they are.
   :reqjson string chain: The name of the chain for which to decode transactions. The possible values are limited to the chains for which we support transaction decoding (solana, zksync lite, bitcoin, bitcoin cash, and all supported EVM chains except for avalanche). Bitcoin and bitcoin cash transactions are decoded from what is saved locally, without querying any explorer.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": {"decoded_tx_number": 4}, "message": "" }

   :resjson int decoded_tx_number: Number of transactions that were decoded.
   :statuscode 200: Transactions successfully decoded.
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/blockchains/transactions/decode

   Doing a PUT on the transactions decoding endpoint will request deleting and re-querying of all the transaction data and decoding events for the specified transactions.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/transactions/decode HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": true,
          "chain": "eth",
          "tx_refs": [
              "0xe33041d0ae336cd4c588a313b7f8649db07b79c5107424352b9e52a6ea7a9742",
              "0xe11031d0ae336cd4c588a313b7f8649db07b79c5107424352b9e52a6ea7a9712"
          ],
          "delete_custom": true
      }

   :reqjson string chain: The name of the chain for which to decode transactions.
   :reqjson list tx_refs: A list of transaction hashes/signatures from the specified chain to redecode.
   :reqjson bool delete_custom: Allow replacing customized events. Defaults to false. Remove active asset movement matches separately before redecoding.
   :reqjson list[string][optional] custom_indexers_order: Optional ordered list of indexers (``etherscan``, ``blockscout`` or ``routescan``) to prioritize when redecoding EVM transactions for the given request.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": true,
        "message": ""
      }


   :statuscode 200: Transaction successfully repulled and decoded.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: A node could not find a transaction, or a requested transaction has a match or a protected customization. The latter check runs before any transaction in the request is refreshed.
   :statuscode 500: Internal rotki error
   :statuscode 502: Problem contacting a remote service

.. http:get:: /api/(version)/blockchains/transactions/decode

   Doing a GET on the transactions decoding endpoint will return a breakdown of the number of transactions that are not decoded.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/transactions/decode HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": {"ethereum": {"undecoded": 1, "total": 2}, "optimism": {"undecoded": 1, "total": 1}, "base": {"undecoded": 1, "total": 1}}, "message": "" }

   :resjson object result: A mapping of the chain name to the number of transactions missing the decoding and the total number of transactions. If a chain doesn't have undecoded transactions it doesn't appear on the mapping.

   :statuscode 200: Transactions successfully counted.
   :statuscode 401: User is not logged in.
   :statuscode 409: Other error. Check error message for details.
   :statuscode 500: Internal rotki error


.. http:get:: /api/(version)/blockchains/transactions/internal/conflicts

   Doing a GET on the internal transaction conflicts endpoint returns unresolved EVM transactions
   that require action due to detected internal transaction conflicts.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/transactions/internal/conflicts HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false, "fixed": false, "failed": false, "limit": 50, "offset": 0}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "entries": [
                  {
                      "chain": "ethereum",
                      "tx_hash": "0xe33041d0ae336cd4c588a313b7f8649db07b79c5107424352b9e52a6ea7a9742",
                      "timestamp": 1700000000,
                      "action": "repull",
                      "repull_reason": "all_zero_gas",
                      "group_identifier": "0xe33041d0ae336cd4c588a313b7f8649db07b79c5107424352b9e52a6ea7a9742",
                      "last_retry_ts": 1700000000,
                      "last_error": "rpc timeout"
                  }
              ],
              "entries_found": 1,
              "entries_total": 3,
              "entries_limit": 50
          },
          "message": ""
      }

   :resjson list[object] result.entries: The list of unresolved internal transaction conflicts that need action.
   :resjson string result.entries.chain: Chain name.
   :resjson string result.entries.tx_hash: Transaction hash in hex format.
   :resjson int result.entries.timestamp: Unix timestamp of the transaction, or ``null`` if the transaction is not found in the local database.
   :resjson string result.entries.action: Required action. Either ``repull`` or ``fix_redecode``.
   :resjson string result.entries.repull_reason: Reason for repull. Values are ``all_zero_gas`` and ``other``. ``null`` for ``fix_redecode`` rows.
   :resjson string result.entries.redecode_reason: Reason for redecode. Values are ``mixed_zero_gas``, ``duplicate_exact_rows`` and ``mixed_zero_gas_and_duplicate``. ``null`` for ``repull`` rows.
   :resjson string result.entries.group_identifier: Group identifier of history events linked to ``tx_hash``. ``null`` when no linked events are found.
   :resjson int result.entries.last_retry_ts: Unix timestamp of the most recent repull retry, or ``null`` if no retry has failed yet.
   :resjson string result.entries.last_error: Error from the most recent failed repull retry, or ``null`` if no retry has failed yet.
   :resjson int result.entries_found: Number of entries matching the applied filters. Ignores pagination.
   :resjson int result.entries_total: Total number of entries matching the applied filters.
   :resjson int result.entries_limit: Applied limit value. ``-1`` when no limit is provided.
   :reqjson int[optional] limit: Maximum number of rows to return.
   :reqjson int[optional] offset: Number of rows to skip.
   :reqjson string[optional] tx_hash: Filter rows by a specific EVM transaction hash.
   :reqjson string[optional] chain: Filter rows by chain name (e.g. ``"ethereum"``, ``"optimism"``).
   :reqjson int[optional] from_timestamp: Unix timestamp. Only return rows whose transaction timestamp is greater than or equal to this value. Defaults to ``0``.
   :reqjson int[optional] to_timestamp: Unix timestamp. Only return rows whose transaction timestamp is less than or equal to this value. Defaults to current time. Rows without a known transaction timestamp are always included.
   :reqjson bool[optional] fixed: If ``true``, return fixed rows. Defaults to ``false`` (unfixed rows).
   :reqjson bool[optional] failed: If ``true``, return only rows with a recorded failed retry (`last_retry_ts` and `last_error` set).
   :reqjson list[optional] order_by_attributes: List of attributes to order by. Valid values: ``chain``, ``tx_hash``, ``timestamp``, ``action``, ``repull_reason``, ``redecode_reason``, ``last_retry_ts``, ``last_error``. Defaults to ``["chain", "tx_hash"]``.
   :reqjson list[optional] ascending: List of booleans corresponding to each ``order_by_attributes`` entry. ``true`` for ascending, ``false`` for descending.
   :statuscode 200: Conflicts successfully returned.
   :statuscode 401: User is not logged in.
   :statuscode 409: Other error. Check error message for details.
   :statuscode 500: Internal rotki error

.. http:post:: /api/(version)/blockchains/transactions/internal/conflicts

   Doing a POST on the internal transaction conflicts endpoint returns only conflict counts split
   by ``fixed`` status. Unlike GET, this endpoint does not return entries and does not accept
   filter parameters.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/transactions/internal/conflicts HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "pending": 2,
              "failed": 1
          },
          "message": ""
      }

   :resjson int result.pending: Number of rows with ``fixed = 0`` and ``last_retry_ts`` unset.
   :resjson int result.failed: Number of rows with ``fixed = 0`` and ``last_retry_ts`` set.
   :statuscode 200: Counts successfully returned.
   :statuscode 401: User is not logged in.
   :statuscode 409: Other error. Check error message for details.
   :statuscode 500: Internal rotki error


Purging locally saved data for ethereum modules
====================================================

.. http:delete:: /api/(version)/blockchains/eth/modules/data
.. http:delete:: /api/(version)/blockchains/eth/modules/(name)/data

   Doing a DELETE on the data of a specific ETH module will purge all locally saved data for the module. Can also purge all module data by doing a ``DELETE`` on ``/api/(version)/blockchains/eth/modules/data`` in which case all module data will be purged.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/blockchains/eth/modules/uniswap/data HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {}

   :reqjson string name: The name of the module whose data to delete. Can be one of the supported ethereum modules. The name can be omitted by doing a ``DELETE`` on ``/api/(version)/blockchains/eth/modules/data`` in which case all module data will be purged. Apart from the standard modules we have 2 virtual modules for purging DB data. They are "gnosis_pay" and "cowswap".


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": true, "message": "" }

   :statuscode 200: Data successfully purged.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error


Getting all supported chains
==============================

.. http:get:: /api/(version)/blockchains/supported

    Doing a GET on the supported chains will return all supported chains along with their type. If it is an EVM chain it will also contain the name of the EVM chain.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/supported HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {}

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": [
                {
                    "id": "eth",
                    "name": "ethereum",
                    "type": "evm",
                    "native_token": "ETH",
                    "image": "ethereum.svg",
                    "evm_chain_name": "ethereum"
                },
                {
                    "id": "eth2",
                    "name": "Ethereum Staking",
                    "type": "eth2",
                    "native_token": "ETH2",
                    "image": "ethereum.svg"
                },
                {
                    "id": "btc",
                    "name": "bitcoin",
                    "type": "bitcoin",
                    "native_token": "BTC",
                    "image": "bitcoin.svg"
                },
                {
                    "id": "bch",
                    "name": "bitcoin cash",
                    "type": "bitcoin",
                    "native_token": "BCH",
                    "image": "bitcoin-cash.svg"
                },
                {
                    "id": "doge",
                    "name": "dogecoin",
                    "type": "dogecoin",
                    "native_token": "DOGE",
                    "image": "dogecoin.svg"
                },
                {
                    "id": "ksm",
                    "name": "kusama",
                    "type": "substrate",
                    "native_token": "KSM",
                    "image": "kusama.svg"
                },
                {
                    "id": "avax",
                    "name": "avalanche",
                    "type": "evm",
                    "native_token": "AVAX",
                    "image": "avalanche.svg",
                    "evm_chain_name": "avalanche"
                },
                {
                    "id": "dot",
                    "name": "polkadot",
                    "type": "substrate",
                    "native_token": "DOT",
                    "image": "polkadot.svg"
                },
                {
                    "id": "optimism",
                    "name": "optimism",
                    "type": "evm",
                    "native_token": "ETH",
                    "image": "optimism.svg",
                    "evm_chain_name": "optimism"
                },
                {
                    "id": "polygon_pos",
                    "name": "Polygon PoS",
                    "type": "evm",
                    "native_token": "eip155:137/erc20:0x0000000000000000000000000000000000001010",
                    "image": "polygon_pos.svg",
                    "evm_chain_name": "polygon_pos"
                },
                {
                    "id": "arbitrum_one",
                    "name": "Arbitrum One",
                    "type": "evm",
                    "native_token": "ETH",
                    "image": "arbitrum_one.svg",
                    "evm_chain_name": "arbitrum_one"
                },
                {
                    "id": "base",
                    "name": "base",
                    "type": "evm",
                    "native_token": "ETH",
                    "image": "base.svg",
                    "evm_chain_name": "base"
                },
                {
                    "id": "gnosis",
                    "name": "gnosis",
                    "type": "evm",
                    "native_token": "XDAI",
                    "image": "gnosis.svg",
                    "evm_chain_name": "gnosis"
                },
                {
                    "id": "zksync_lite",
                    "name": "zksync",
                    "type": "evmlike",
                    "native_token": "ETH",
                    "image": "zksync_lite.svg"
                }
            ],
            "message": ""
        }

    :resjson object result: Contains all supported chains' ID, name, type, EVM chain name (if applicable).
    :statuscode 200: Success
    :statuscode 500: Internal rotki error

Request creation of oracle price cache
====================================================

.. http:post:: /api/(version)/oracles/(name)/cache

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a POST on this endpoint with the appropriate arguments will request the creation of a price cache for the oracle. If it already exists it will be appended to or recreated depending on the given arguments.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/oracles/cryptocompare/cache HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_asset": "ETH", "to_asset": "EUR", "purge_old": false, "async_query": true}

   :reqjson string name: The name of the oracle for which to create the cache. Valid values are ``"cryptocompare"`` and ``"coingecko"``.
   :reqjson string from_asset: The from asset of the pair for which to generate the cache
   :reqjson string to_asset: The to asset of the pair for which to generate the cache
   :reqjson bool purge_old: If true, and an old cache exists it will be completely removed and the whole cache recreated. If false, only the parts of the time range for which no cache exists will be queried. By default this is false.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": true, "message": "" }

   :statuscode 200: Cache successfully created.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: The oracle could not be queried due to an error on their side.

Delete an oracle price cache
================================

.. http:delete:: /api/(version)/oracles/(name)/cache

   Doing a delete on this endpoint with the appropriate arguments will request delete a specific pair's price cache for an oracle.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/oracles/cryptocompare/cache HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_asset": "ETH", "to_asset": "EUR"}

   :reqjson string name: The name of the oracle for which to create the cache. Valid values are ``"cryptocompare"`` and ``"coingecko"``.
   :reqjson string from_asset: The from asset of the pair for which to generate the cache
   :reqjson string to_asset: The to asset of the pair for which to generate the cache


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": true, "message": "" }

   :statuscode 200: Cache successfully delete.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error

Get oracle price cache data
=============================

.. http:get:: /api/(version)/oracles/(name)/cache

   Doing a GET on this endpoint will return information on all cached prices and pairs for the given oracle.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/oracles/cryptocompare/cache HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false}

   :reqjson string name: The name of the oracle for which to create the cache. Valid values are ``"cryptocompare"`` and ``"coingecko"``.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
              "from_asset": "ETH",
              "to_asset": "EUR",
              "from_timestamp": 1417447629,
              "to_timestamp": 1611848905
          }, {
              "from_asset": "BTC",
              "to_asset": "USD",
              "from_timestamp": 1437457629,
              "to_timestamp": 1601348905
          }],
          "message": ""
      }

   :resjson list result: A list of cache results. Each entry contains the from/to asset of the cache pair and the range of the cache.
   :resjson string from_asset: The identifier of the from asset.
   :resjson string to_asset: The identifier of the to asset.
   :resjson int from_timestamp: The timestamp at which the price cache for the pair starts
   :resjson int to_timestamp: The timestamp at which the price cache for the pair ends

   :statuscode 200: Cache successfully delete.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error

Get supported oracles
=======================

.. http:get:: /api/(version)/oracles

   Doing a GET on this endpoint will return information on all supported oracles.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/oracles HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {}


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "history": [{
                  "id": "cryptocompare",
                  "name": "Cryptocompare"
              }, {
                  "id": "coingecko",
                  "name": "Coingecko"
              }],
              "current": [{
                  "id": "cryptocompare",
                  "name": "Cryptocompare"
              }, {
                  "id": "coingecko",
                  "name": "Coingecko"
              }]
          },
          "message": ""
      }

   :resjson object result: A mapping of all supported current and historical oracles

   :statuscode 200: Oracles successfully queried
   :statuscode 500: Internal rotki error

Query supported ethereum modules
=====================================

.. http:get:: /api/(version)/blockchains/eth/modules

   Doing a GET on this endpoint will return all supported ethereum modules

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/modules HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {}


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      { "result": [{
              "id": "uniswap",
              "name": "Uniswap"
          }, {
              "id": "yearn_vaults",
              "name": "Yearn Vaults"
          }, {
              "id": "makerdao_dsr",
              "name": "MakerDAO DSR"
          }],
          "message": "" }

   :resjson object result: A list of all supported module each with its id and human readable name

   :statuscode 200: Data successfully purged.
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error

Querying blockchain transactions
=================================

.. http:post:: /api/(version)/blockchains/transactions

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a POST on the blockchains transactions endpoint will query all transactions for all the tracked user addresses and save them to the DB. Caller can also specify a list of accounts to further filter the query, where each account contains an address and optionally its blockchain.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/transactions HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "accounts": [{
              "address": "0x3CAdbeB58CB5162439908edA08df0A305b016dA8",
              "blockchain": "optimism"
          }, {
              "address": "0xF2Eb18a344b2a9dC769b1914ad035Cbb614Fd238"
          }],
          "from_timestamp": 1514764800,
          "to_timestamp": 1572080165
      }

   :reqjson list[string] accounts: List of accounts to filter by. Each account contains a required ``address`` field which is a blockchain address and an optional ``blockchain`` field which is the specific chain for which to limit the address.
   :reqjson int from_timestamp: The timestamp after which to return transactions. If not given zero is considered as the start.
   :reqjson int to_timestamp: The timestamp until which to return transactions. If not given all transactions from ``from_timestamp`` until now are returned.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

   :resjson object result: true for success

   :statuscode 200: Transactions successfully queried
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: An external service used in the query such as etherscan could not be reached or returned unexpected response.


Querying tags
=================

.. http:get:: /api/(version)/tags

   Doing a GET on the tags endpoint will query information about all the tags that are stored in the app


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/tags HTTP/1.1
      Host: localhost:5042

   .. _tags_response:

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "hw": {
                  "name": "hw",
                  "description": "Accounts that are stored in hardware wallets",
                  "background_color": "fafafa",
                  "foreground_color": "ffffff"
              },
              "mobile": {
                  "name": "mobile",
                  "description": "Accounts that are stored in mobile devices",
                  "background_color": "ffffff",
                  "foreground_color": "fafafa"
             }},
          "message": ""
      }

   :reqjson object result: A mapping of tag names to tag data.
   :reqjson string name: The tag's name. Is always lowercase.
   :reqjson string description: A description of what the tag is for.
   :resjson string background_color: The background color to render the tag in the frontend with.
   :resjson string foreground_color: The foreground color to render the tag in the frontend with.

   :statuscode 200: Tags successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Some other error. Check error message for details.
   :statuscode 500: Internal rotki error

Adding new tags
===================

.. http:put:: /api/(version)/tags

   Doing a PUT on the tags endpoint will add a new tag to the application


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/tags HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript
      Content-Type: application/json;charset=UTF-8

      {
            "name": "not public",
            "description": "Accounts that are not publicly associated with me",
            "background_color": "f8f8f8",
            "foreground_color": "f1f1f1"
      }

   :reqjson string name: The name to give to the new tag. The name of the tag (case insensitive check) must not already exist.
   :reqjson string description: The description for the new tag you are creating.
   :reqjson string background_color: The color with which the tag's background will be rendered. Format is RGB hexstring.
   :reqjson string foreground_color: The color with which the tag's foreground will be rendered. Format is RGB hexstring.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "hw": {
                  "name": "hw",
                  "description": "Accounts that are stored in hardware wallets",
                  "background_color": "fafafa",
                  "foreground_color": "ffffff"
              },
              "mobile": {
                  "name": "mobile",
                  "description": "Accounts that are stored in mobile devices",
                  "background_color": "ffffff",
                  "foreground_color": "fafafa"
             },
              "not public": {
                  "name": "not public",
                  "description": "Accounts that are not publicly associated with me",
                  "background_color": "f8f8f8",
                  "foreground_color": "f1f1f1"
             }
          },
          "message": ""
      }

   :reqjson object result: A mapping of the tags rotki knows about including our newly added tag. Explanation of the response format is seen `here <tags_response_>`_

   :statuscode 200: Tag successfully created.
   :statuscode 400: Provided request JSON is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 409: Tag with the same name already exists.
   :statuscode 500: Internal rotki error

Editing a tag
==============

.. http:patch:: /api/(version)/tags

   Doing a PATCH on the tags endpoint will edit an already existing tag


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/tags HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript
      Content-Type: application/json;charset=UTF-8

      {
            "name": "not public",
            "description": "Accounts that are private",
            "background_color": "f9f9f9",
            "foreground_color": "f2f2f2"
      }

   :reqjson string name: The name of the already existing tag. The name lookup will be a case-insensitive check.
   :reqjson string[optional] description: If given replaces the tag's description.
   :reqjson string[optional] background_color: If given replaces the tag's background color. Format is RGB hexstring.
   :reqjson string[optional foreground_color: If given replaces the tag's background color. Format is RGB hexstring.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "hw": {
                  "name": "hw",
                  "description": "Accounts that are stored in hardware wallets",
                  "background_color": "fafafa",
                  "foreground_color": "ffffff"
              },
              "mobile": {
                  "name": "mobile",
                  "description": "Accounts that are stored in mobile devices",
                  "background_color": "ffffff",
                  "foreground_color": "fafafa"
             },
              "not public": {
                  "name": "not public",
                  "description": "Accounts that are private",
                  "background_color": "f9f9f9",
                  "foreground_color": "f2f2f2"
             }
          },
          "message": ""
      }

   :reqjson object result: A mapping of the tags rotki knows about including our newly edited tag. Explanation of the response format is seen `here <tags_response_>`_

   :statuscode 200: Tag successfully created.
   :statuscode 400: Provided request JSON is in some way malformed. Or no field to edit was given.
   :statuscode 401: User is not logged in.
   :statuscode 409: Tag with the given name does not exist.
   :statuscode 500: Internal rotki error

Deleting a tag
==============

.. http:delete:: /api/(version)/tags

   Doing a DELETE on the tags endpoint will remove an existing tag


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/tags HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript
      Content-Type: application/json;charset=UTF-8

      {
            "name": "not public"
      }

   :reqjson string name: The name of the existing tag to remove. The name lookup will be a case-insensitive check.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "hw": {
                  "name": "hw",
                  "description": "Accounts that are stored in hardware wallets",
                  "background_color": "fafafa",
                  "foreground_color": "ffffff"
              },
              "mobile": {
                  "name": "mobile",
                  "description": "Accounts that are stored in mobile devices",
                  "background_color": "ffffff",
                  "foreground_color": "fafafa"
             }
          },
          "message": ""
      }

   :reqjson list result: A mapping of the tags rotki knows about, now without the tag we just deleted. Explanation of the response format is seen `here <tags_response_>`_

   :statuscode 200: Tag successfully removed.
   :statuscode 400: Provided request JSON is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 409: Tag with the given name does not exist.
   :statuscode 500: Internal rotki error

Querying onchain balances
==========================

.. http:get:: /api/(version)/balances/blockchains
.. http:get:: /api/(version)/balances/blockchains/(blockchain)

   Query on-chain balances for tracked accounts. Specify a blockchain to query only that chain. Available blockchains: ``BTC``, ``BCH``, ``DOGE``, ``ETH``, ``ETH2``, ``KSM``, ``DOT``, ``AVAX``, ``SOL``.

   When addresses are provided, those addresses are read from the blockchain balances cache for the selected blockchain. Results include balances above the ``value_threshold`` if specified.

   .. note::
      This endpoint can be queried asynchronously using ``"async_query": true``.

   .. note::
      This endpoint is cache-only. To force a refresh use ``POST /api/(version)/balances/blockchains/(blockchain)``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/balances/blockchains?value_threshold=1000 HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :reqjson list[str] addresses: Optional. List of blockchain addresses to query balances for. If not provided, all tracked addresses are queried.
   :param bool async_query: Boolean denoting whether this is an asynchronous query or not
   :param list[str] addresses: Optional. List of blockchain addresses to query balances for. If not provided, all tracked addresses are queried.
   :query decimal value_threshold: Optional. If provided, only returns balances with value (in user's preferred currency) greater than this threshold.

.. _blockchain_balances_result:

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "per_account": {
                  "btc": {
                      "standalone": {
                          "3Kb9QPcTUJKspzjQFBppfXRcWew6hyDAPb": {
                              "amount": "0.5", "value": "3770.075"
                          }, "33hjmoU9XjEz8aLxf44FNGB8TdrLkAVBBo": {
                              "amount": "0.5", "value": "3770.075"
                      }},
                      "xpubs": [{
                              "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
                              "derivation_path": "m/0/0",
                              "addresses": {
                                  "1LZypJUwJJRdfdndwvDmtAjrVYaHko136r": {
                                      "amount": "0.5", "value": "3770.075"
                                  },
                                  "1AMrsvqsJzDq25QnaJzX5BzEvdqQ8T6MkT": {
                                      "amount": "0.5", "value": "3770.075"
                                  }
                          }}, {
                              "xpub": "zpub6quTRdxqWmerHdiWVKZdLMp9FY641F1F171gfT2RS4D1FyHnutwFSMiab58Nbsdu4fXBaFwpy5xyGnKZ8d6xn2j4r4yNmQ3Yp3yDDxQUo3q",
                              "derivation_path": "m",
                              "addresses": {
                                  "bc1qc3qcxs025ka9l6qn0q5cyvmnpwrqw2z49qwrx5": {
                                      "amount": "0.5", "value": "3770.075"
                                  },
                                  "bc1qr4r8vryfzexvhjrx5fh5uj0s2ead8awpqspqra": {
                                      "amount": "0.5", "value": "3770.075"
                                  }
                          }}]
                   },
                   "eth": { "0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B": {
                       "assets": {
                           "ETH": {
                               "address": {"amount": "10", "value": "1650.53"}
                           },
                           "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F": {
                               "address": {"amount": "15", "value": "15.21"}
                           },
                           "eip155:1/erc20:0xdAC17F958D2ee523a2206206994597C13D831ec7": {
                               "makerdao vault": {"amount": "3", "value": "54"}
                           }
                       },
                       "liabilities": {
                           "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F": {
                               "makerdao vault": {"amount": "20", "value": "20.35"}
                           }
                       }
                  }},
                   "eth2": {
                       "0x9675faa8d15665e30d31dc10a332828fa15e2c7490f7d1894d9092901b139801ce476810f8e1e0c7658a9abdb9c4412e": {
                           "assets": {
                               "ETH2": {"address": {"amount": "33.12", "value": "45243.21"}}
                           },
                           "liabilities": {}
                       },
                       "0x97bc980f17f42a994827899e0720cee288b538646292ce7c866a5a5c9d1002cd1fb7a80195445be2670b64cf4d1c215e": {
                           "assets": {
                               "ETH2": {"address": {"amount": "32.45", "value": "40241.55"}}
                           },
                           "liabilities": {}
                       }
                   }
              },
              "totals": {
                  "assets": {
                      "BTC": {"address": {"amount": "1", "value": "7540.15"}},
                      "ETH": {"address": {"amount": "10", "value": "1650.53"}},
                      "ETH2": {"address": {"amount": "65.57", "value": "85484.76"}},
                      "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F": {"address": {"amount": "15", "value": "15.21"}},
                      "eip155:1/erc20:0xdAC17F958D2ee523a2206206994597C13D831ec7": {"makerdao vault": {"amount": "3", "value": "54"}}
                  },
                  "liabilities": {
                      "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F": {"makerdao vault": {"amount": "20", "value": "20.35"}}
                  }
              },
              "last_refresh_ts": {"btc": 1572345881, "eth": 1572345881, "eth2": 1572345881}
          },
          "message": ""
      }

   :resjson object per_account: The blockchain balances per account per asset. Each element of this object has a blockchain asset as its key. Then each asset has an address for that blockchain as its key and each address an object with the following keys: ``"amount"`` for the amount stored in the asset in the address and ``"value"`` for the equivalent USD value as of the request. For EVM accounts, balances are organized by category: ``"address"`` represents tokens held directly in the address and available for use, while protocol-specific labels (like ``"makerdao vault"``, ``"aave"``, ``"morpho"``) show tokens locked in DeFi protocols. ETH accounts may have an optional liabilities key with the same structure. BTC accounts are separated in standalone accounts and in accounts that have been derived from an xpub. The xpub ones are listed in a list under the ``"xpubs"`` key. Each entry has the xpub, the derivation path and the list of addresses and their balances.
   :resjson object total: The blockchain balances in total per asset. Has 2 keys. One for assets and one for liabilities. The liabilities key may be missing if no liabilities exist.
   :resjson object last_refresh_ts: Maps each blockchain to the unix timestamp at which its balances were last refreshed.
   :resjson object failed_chains: Only present when all blockchains were queried and some of them could not be. Maps each failed blockchain to its error. The balances shown for a failed blockchain are those of its last successful query. The response ``message`` also describes the failures.

   :statuscode 200: Balances successfully queried.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Invalid blockchain, or problems querying the given blockchain
   :statuscode 500: Internal rotki error
   :statuscode 502: An external service used in the query such as etherscan or blockchain.info could not be reached or returned unexpected response.

Refreshing onchain balances
===========================

.. http:post:: /api/(version)/balances/blockchains
.. http:post:: /api/(version)/balances/blockchains/(blockchain)

   Doing a POST on this endpoint queries the balances again instead of reading them from the cache. Specify a blockchain to refresh only that chain.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/balances/blockchains/eth HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"addresses": ["0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B"], "value_threshold": "1000"}

   :reqjson bool async_query: Optional. Whether this is an asynchronous query. Defaults to false.
   :reqjson list[string] addresses: Optional. Only refresh these addresses. They have to be valid for the given blockchain.
   :reqjson string value_threshold: Optional. Only return balances with a value, in the user's main currency, above this threshold.

   The response has the same format as `Querying onchain balances <blockchain_balances_result_>`_.

   :statuscode 200: Balances successfully refreshed.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 409: Invalid blockchain, or problems querying the given blockchain.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query could not be reached or returned an unexpected response.


Querying all balances
==========================

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also serves as a hacky way of notifying the backend that the user has logged in the dashboard and background task scheduling or other heavy tasks can commence.

   .. note::
      This endpoint also accepts parameters as query arguments.

   .. note::
      This endpoint uses a cache. If queried within the ``CACHE_TIME`` the cached value will be returned. If you want to skip the cache add the ``ignore_cache: true`` argument. Can also be passed as a query argument.

.. http:get:: /api/(version)/balances

   Doing a GET on the balances endpoint will query all balances/debt across all locations for the user. That is exchanges, blockchains and all manually tracked balances. And it will return an overview of all queried balances. This also includes any debt/liabilities.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/balances HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false}

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :reqjson bool ignore_cache: Boolean denoting whether to ignore the cache for this query or not.
   :reqjson bool save_data: Boolean denoting whether to force save data even if the balance save frequency has not lapsed (see `here <balance_save_frequency_>`_ ).
   :reqjson bool ignore_error: Boolean denoting whether to still save a snapshot of balances even if there is an error. Off by default. So if for example Binance exchange errors out and this is true then a snapshot will be taken. Otherwise it won't.
   :param bool async_query: Boolean denoting whether this is an asynchronous query or not
   :param bool ignore_cache: Boolean denoting whether to ignore the cache for this query or not.
   :param bool save_data: Boolean denoting whether to force save data even if the balance save frequency has not lapsed (see `here <balance_save_frequency_>`_ ).


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "assets": {
                  "ETH": {
                      "amount": "1",
                      "percentage_of_net_value": "9.5%",
                      "value": "180"
                   },
                   "BTC": {
                      "amount": "0.5",
                      "percentage_of_net_value": "90%",
                      "value": "4000"
                   },
                   "EUR": {
                      "amount": "2",
                      "percentage_of_net_value": "0.5%",
                      "value": "2.8"
                   }
               },
               "liabilities": {
                   "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F": {
                       "amount": "100",
                       "value": "102.5",
                       "percentage_of_net_value": "1%"
                   }
               },
               "location": {
                   "banks": {
                       "percentage_of_net_value": "0.5%",
                       "value": "2.8"
                   },
                   "binance": {
                       "percentage_of_net_value": "9.5%",
                       "value": "180"
                   },
                   "blockchain": {
                       "percentage_of_net_value": "90%",
                       "value": "4000"
                   }
               },
               "net_value": "4080.3"

          },
          "message": ""
      }

   :resjson object result: The result object has two main subkeys. Assets and liabilities. Both assets and liabilities value is another object with the following keys. ``"amount"`` is the amount owned in total for that asset or owed in total as a liability. ``"percentage_of_net_value"`` is the percentage the user's net worth that this asset or liability represents. And finally ``"value"`` is the total value this asset/liability is worth in the user's main currency as of this query. There is also a ``"location"`` key in the result. In there are the same results as the rest but divided by location as can be seen by the example response above. Finally, there is a ``"net_value"`` key which represents the total net value of all assets minus liabilities in the user's main currency.
   :statuscode 200: Balances successfully queried.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error

Get asset details by identifiers (MCP)
========================================

.. http:post:: /api/(version)/assets/details

   Doing a POST on this minimal endpoint with a list of exact asset identifiers returns their GlobalDB details.
   This endpoint exists only for the MCP server to retrieve asset details by identifier; general asset querying and filtering live on Colibri's ``POST /assets/all`` endpoint.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/details HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "identifiers": [
            "BTC",
            "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"
        ]
      }

   :reqjson list[string] identifiers: List of exact rotki asset identifiers to look up. Required.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "entries": [
            {
              "identifier": "BTC",
              "name": "Bitcoin",
              "asset_type": "own chain",
              "symbol": "BTC",
              "started": 1230940800,
              "swapped_for": null,
              "forked": null,
              "cryptocompare": null,
              "coingecko": "bitcoin",
              "is_rebasing": false
            }
          ],
          "entries_found": 1
        },
        "message": ""
      }

   :resjson list result.entries: A list of matching assets with their GlobalDB details. Unknown identifiers are omitted.
   :resjson int result.entries_found: Number of matching assets returned.
   :statuscode 200: Assets successfully queried.
   :statuscode 400: Provided JSON is malformed or missing ``identifiers``.
   :statuscode 500: Internal rotki error.

Get asset identifiers mappings
================================

.. http:post:: /api/(version)/assets/mappings

   Doing a POST on the assets mappings endpoint with a list of identifiers will return a mapping of those identifiers to their respective name and symbols.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/mappings HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "identifiers": [
            "eip155:1/erc20:0xB6eD7644C69416d67B522e20bC294A9a9B405B31",
            "DCR",
            "eip155:1/erc20:0xcC4eF9EEAF656aC1a2Ab886743E98e97E090ed38",
            "_nft_0x57f1887a8bf19b14fc0df6fd9b2acc9af147ea85_26612040215479394739615825115912800930061094786769410446114278812336794170041"
        ]
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "assets": {
            "eip155:1/erc20:0xB6eD7644C69416d67B522e20bC294A9a9B405B31": {
              "name": "0xBitcoin",
              "symbol": "0xBTC",
              "asset_type": "evm token",
              "collection_id": "0",
              "coingecko": "oxbitcoin",
              "cryptocompare": "0XBTC"
            },
            "DCR": {
              "name": "Decred",
              "symbol": "DCR",
              "asset_type": "own chain"
            },
            "eip155:1/erc20:0xcC4eF9EEAF656aC1a2Ab886743E98e97E090ed38": {
              "name": "DigitalDevelopersFund",
              "symbol": "DDF",
              "chain_id": 1,
              "is_custom_asset": false,
              "asset_type": "evm token"
            },
            "_nft_0x57f1887a8bf19b14fc0df6fd9b2acc9af147ea85_26612040215479394739615825115912800930061094786769410446114278812336794170041": {
              "name": "Mooncat 151",
              "asset_type": "nft",
              "collection_name": "Mooncats",
              "image_url": "https://myimg.com"
            }
          },
          "asset_collections": {
            "0": {
              "name": "0xBitcoin",
              "symbol": "0xBTC",
              "main_asset": "BTC"
            }
          }
        },
        "message": ""
      }

   :resjson object assets: A mapping of identifiers to (1) their name, symbol & chain(if available) if they are assets. And to (2) their name, collection name and image url if they are nfts.
   :resjson object asset_collections: A mapping of asset collections ids to their properties. The properties ``"name"``, ``"symbol"``, and ``"main_asset"`` are always present.
   :resjson string name: Name of the asset/nft.
   :resjson string symbol: Symbol of the asset. Will only exist for non-nft assets.
   :resjson int chain_id: This value might not be included in all the results. Chain id of the chain where the asset is located if the asset is an EVM token.
   :resjson string custom_asset_type: This value might not be included in all the results. It represents the custom asset type for a custom asset.
   :resjson string coingecko: This value might not be included in all the results. It is the coingecko identifier for the asset.
   :resjson string cryptocompare: This value might not be included in all the results. It is the cryptocompare identifier for the asset.
   :resjson string collection_name: Only included for NFTs. May be null if nft has no collection. If it does then this is its name.
   :resjson string image_url: Only included for NFTs. May be null if nft has no image. If it does this is a url to the image.
   :statuscode 200: Assets successfully queried.
   :statuscode 400: One of the identifiers is not valid. Provided JSON is in some way malformed.
   :statuscode 500: Internal rotki error.

Querying owned assets
======================

.. http:get:: /api/(version)/assets

   Doing a GET on the assets endpoint will return a list of all assets ever owned.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["EUR", "USD", "ETH", "BTC"],
          "message": ""
      }


   :resjson list result: A list of asset symbols owned by the user
   :statuscode 200: Assets successfully queried.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error

Detecting Uniswap V3 positions
===============================

.. http:post:: /api/(version)/blockchains/(blockchain)/uniswap/v3/positions/detect

   Searches the Uniswap V3 position manager for NFTs held directly by one tracked,
   enabled account. Supports Ethereum, Base, Arbitrum One, Optimism, Polygon PoS and
   BNB Smart Chain. Refresh this account's balances afterwards to update valuations.
   The search leaves transaction history and the full token detection timestamp unchanged.

   :reqjson string address: Tracked EVM address on the specified chain.
   :reqjson boolean async_query: Run as a task if true (default false).
   :resjson int result.count: Number of owned position NFTs, including those with no liquidity.
   :statuscode 200: Detection completed or an asynchronous task started.
   :statuscode 400: Unsupported chain or invalid input.
   :statuscode 401: No user is logged in.
   :statuscode 409: The account is not tracked or queries are disabled.
   :statuscode 502: The position manager query failed.

Detecting owned tokens
======================

.. http:post:: /api/(version)/blockchains/(blockchain)/tokens/detect

   Doing POST on the detect tokens endpoint will detect tokens owned by the provided addresses on the specified blockchain. If no addresses provided, tokens for all user's addresses will be detected.

    .. note::
          This endpoint can also be queried asynchronously by using ``"async_query": true``

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    POST /api/1/blockchains/eth/tokens/detect HTTP/1.1
    Host: localhost:5042

    {"addresses": ["0xC88eA7a5df3A7BA59C72393C5b2dc2CE260ff04D", "0xE07Af3FBEAf8584dc885f5bAA7c72419BDDf002D"]}


  :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
  :reqjson bool only_cache: Boolean denoting whether to use only cache or re-detect tokens.
  :reqjson list addresses: A list of addresses to detect tokens for.


  **Example Response**:

  .. sourcecode:: http

    HTTP/1.1 200 OK
    Content-Type: application/json

    {
        "result": {
            "0x31F05553be0EBBf7774241603Cc7b28771F989B3": {
                "tokens": [
                    "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F", "eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
                ],
                "last_update_timestamp": 1658764910
            }
        },
        "message": ""
    }


  :resjson object result: a dictionary containing mappings of an account to owned tokens and last tokens update timestamp. Tokens and last_update_timestamp can be None (if no info about account's tokens yet).
  :statuscode 200: Tokens successfully detected.
  :statuscode 400: Provided JSON is in some way malformed
  :statuscode 401: No user is currently logged in.
  :statuscode 500: Internal rotki error

Get asset types
=================

.. http:get:: /api/(version)/assets/types

   Doing a GET on the assets types endpoint will return a list of all valid asset type

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/types HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["fiat", "own chain", "ethereum token", "omni token", "neo token", "counterparty token", "bitshares token", "ardor token", "nxt token", "ubiq token", "nubits token", "burst token", "waves token", "qtum token", "stellar token", "tron token", "ontology token", "vechain token", "binance token", "eos token", "fusion token", "luniverse token", "other"],
          "message": ""
      }


   :resjson list result: A list of all the valid asset type values to input when adding a new asset
   :statuscode 200: Asset types successfully queries
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 500: Internal rotki error

Adding user assets
===================

.. http:put:: /api/(version)/assets/all

   Doing a PUT on the all assets endpoint will allow you to add a new asset in the global rotki DB. This supports fiat assets, crypto assets, EVM tokens, and Solana tokens. Returns the identifier of the newly added asset.

   **Example Request (EVM Token)**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "asset_type": "evm token",
          "address": "0x6B175474E89094C44Da98b954EedeAC495271d0F",
          "evm_chain": "ethereum",
          "token_kind": "erc20",
          "name": "Dai Stablecoin",
          "symbol": "DAI",
          "decimals": 18
       }

   **Example Request (Solana Token)**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "asset_type": "solana token",
          "address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
          "token_kind": "spl_token",
          "name": "USD Coin",
          "symbol": "USDC",
          "decimals": 6
       }

   **Example Request (ERC721 NFT)**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "asset_type": "evm token",
          "address": "0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D",
          "evm_chain": "ethereum",
          "token_kind": "erc721",
          "name": "Bored Ape Yacht Club",
          "symbol": "BAYC",
          "collectible_id": "1234",
          "decimals": 0
       }

   .. _user_asset:

   :reqjson string name: The name of the asset. Required.
   :reqjson string symbol: The symbol of the asset. Required.
   :reqjson string address: The contract address for EVM tokens or mint address for Solana tokens. Required when asset_type is ``"evm token"`` or ``"solana token"``.
   :reqjson string evm_chain: The EVM chain name such as ``"ethereum"``, ``"optimism"``. Required when asset_type is ``"evm token"``.
   :reqjson string token_kind: The token standard. For EVM tokens: ``"erc20"``, ``"erc721"`` or ``"erc1155"``. For Solana tokens: ``"spl_token"`` or ``"spl_nft"``. Required when asset_type is ``"evm token"`` or ``"solana token"``.
   :reqjson integer decimals: The number of decimal places the token uses. Required when asset_type is ``"evm token"`` or ``"solana token"``. Always saved as 0 for ``"erc721"`` and ``"erc1155"`` tokens.
   :reqjson string collectible_id: The NFT token ID. Must be a positive integer. Required when token_kind is ``"erc721"`` or ``"erc1155"``, and not valid for other kinds. For a new token it can't have leading zeros or exceed 2^256-1.
   :reqjson integer started: The time the asset started existing. Optional.
   :reqjson string forked: The identifier of an asset from which this asset got forked. For example ETC would have ETH as forked. Optional.
   :reqjson string swapped_for: The identifier of an asset for which this asset got swapped for. For example GNT got swapped for GLM. Optional.
   :reqjson string coingecko: The coingecko identifier for the asset. can be missing if not known.
   :reqjson string cryptocompare: The cryptocompare identifier for the asset. can be missing if not known.

   **Example Response (EVM Token)**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"identifier": "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"},
          "message": ""
      }

   **Example Response (Solana Token)**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"identifier": "sol:EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"},
          "message": ""
      }

   **Example Response (ERC721 NFT)**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"identifier": "eip155:1/erc721:0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D/1234"},
          "message": ""
      }


   :resjson string identifier: The identifier of the newly added token.
   :statuscode 200: Asset successfully added.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: Some conflict at addition. For example an asset with the same type, name and symbol already exists.
   :statuscode 500: Internal rotki error

Editing user assets
====================

.. http:patch:: /api/(version)/assets/all

   Doing a PATCH on the user assets endpoint will allow you to edit an existing asset in the global rotki DB.

   **Example Request (EVM Token)**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/assets/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "identifier": "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F",
          "asset_type": "evm token",
          "address": "0x6B175474E89094C44Da98b954EedeAC495271d0F",
          "evm_chain": "ethereum",
          "token_kind": "erc20",
          "name": "Dai Stablecoin Updated",
          "symbol": "DAI",
          "decimals": 18
      }

   **Example Request (ERC721 NFT)**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/assets/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "identifier": "eip155:1/erc721:0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D/1234",
          "asset_type": "evm token",
          "address": "0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D",
          "evm_chain": "ethereum",
          "token_kind": "erc721",
          "name": "Bored Ape Yacht Club Updated",
          "symbol": "BAYC",
          "collectible_id": "1234",
          "decimals": 0
      }

   :reqjson object asset: Asset to edit. For details on the possible fields see `here <user_asset_>`_. The identifier field is required to specify which asset to edit.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }


   :statuscode 200: Asset successfully edited.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: Some conflict at editing. For example identifier does not exist in the DB.
   :statuscode 500: Internal rotki error

Deleting user assets
=====================

.. http:delete:: /api/(version)/assets/all

   Doing a DELETE on the user assets endpoint will allow you to delete an existing asset from the global rotki DB.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"identifier": "4979582b-ee8c-4d45-b461-15c4220de666"}

   :reqjson string identifier: Identifier of the asset to delete.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }


   :statuscode 200: Asset successfully deleted.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: Some conflict at deleting. For example identifier does not exist in the DB. Or deleting the asset would break a constraint since it's used by other assets.
   :statuscode 500: Internal rotki error


Checking for pending asset updates
=====================================

.. http:get:: /api/(version)/assets/updates

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also accepts parameters as query arguments.

   Doing a GET on this endpoint will prompt a query on the remote github server and return how many updates (if any) exists for the local asset database.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/updates HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": true}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "local": 1,
              "remote": 4,
              "new_changes": 121
          },
          "message": ""
      }

   :resjson int local: The version of the local assets database
   :resjson int remote: The latest assets update version on the remote
   :resjson int new_changes: The number of changes (additions, edits and deletions) that would be applied to reach the remote version.
   :statuscode 200: Pending asset updates information is successfully queried
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 500: Internal rotki error
   :statuscode 502: Error while trying to reach the remote for asset updates.

Performing an asset update
=====================================

.. http:post:: /api/(version)/assets/updates

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``


   Doing a POST on this endpoint will attempt an update of the assets database.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/updates HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": true,
          "up_to_version": 5,
          "conflicts": {
              "eip155:1/erc20:0xD178b20c6007572bD1FD01D205cC20D32B4A6015": "local",
              "eip155:1/erc20:0xD178b20c6007572bD1FD01D205cC20D32B4A6015": "remote",
              "Fas-23-da20": "local"
          }
      }

   :reqjson bool async_query: Optional. If given and true then the query becomes an asynchronous query.
   :reqjson int up_to_version: Optional. If given then the asset updates up to and including this version will be pulled and applied
   :reqjson object conflicts: Optional. Should only be given if at the previous run there were conflicts returned. This is a mapping of asset identifiers to either ``"local"`` or ``"remote"`` specifying which of the two to keep in a conflict.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": [{
            "identifier":  "assetid1",
            "local": {
                "coingecko": "2give",
                "name": "2GIVE",
                "started": 1460937600,
                "symbol": "2GIVE",
                "type": "own chain"
            },
            "remote": {
                "coingecko": "TWOgive",
                "name": "TWOGIVE",
                "started": 1460937600,
                "symbol": "2GIVEORNOTTOGIVE",
                "type": "own chain"
           }}, {
           "identifier": "asset_id2",
           "local": {
                   "coingecko": "aave",
                   "ethereum_address": "0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9",
                   "decimals": 18,
                   "name": "Aave Token",
                   "started": 1600970788,
                   "symbol": "AAVE",
                   "type": "ethereum token"
           },
           "remote": {
                   "coingecko": "aaveNGORZ",
                   "ethereum_address": "0x1Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9",
                   "decimals": 15,
                   "name": "Aave Token FOR REALZ",
                   "started": 1600970789,
                   "symbol": "AAVE_YO!",
                   "type": "binance token"
           }
        }],
        "message": ""
      }

   :resjson object result: Either ``true`` if all went fine or a list of conflicts, containing the identifier of the asset in question and the local and remote versions.
   :statuscode 200: Update was successfully applied (if any).
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Conflicts were found during update. The conflicts should also be returned.
   :statuscode 500: Internal rotki error
   :statuscode 502: Error while trying to reach the remote for asset updates.

Reset state of assets
=====================

.. http:delete:: /api/(version)/assets/updates

   Doing a DELETE on this endpoint will attempt to reset the state of the assets in the globaldb. Can be called in two modes, ``soft`` where the API will try to reset the state of packaged assets without modifying assets added by the user and ``hard`` mode where the assets added by the user will be deleted and the database will get the information from the packaged globaldb.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/updates HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "ignore_warnings": true,
          "reset": "hard"
      }

   :reqjson bool ignore_warnings: Optional. Defaults to ``false``. If set to true the database will be reset even if there are events that depend on assets that will be deleted.
   :reqjson str reset: The mode selected to perform the reset. Can be either ``soft`` or ``hard``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson object result: ``true`` if the reset was completed successfully
   :statuscode 200: Reset of the globaldb performed.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: Conflicts were found during the reset.


Replacing an asset
========================

.. http:put:: /api/(version)/assets/replace

   It's possible to replace an asset with another asset in both the global and the user DB. If the source asset identifier exists in the global DB it's removed in favor of the target asset. If not, the global DB is not touched. In both cases the user DB is touched and all appearances of the source asset identifier are replaced with target asset.
   If the asset you are replacing is used as swapped_for, forked_for or underlying asset by another asset you will first have to manually delete it from there.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/replace HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"source_identifier": "4979582b-ee8c-4d45-b461-15c4220de666", "target_asset": "BTC"}

   :reqjson string source_identifier: The identifier of the asset that will get replaced/removed. This asset does not need to exist in the global DB. If it does it will be removed.
   :reqjson string target_asset: The identifier of the asset that will replace the source asset. This must be an existing asset.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Asset successfully replaced.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: Some conflict at replacing.
   :statuscode 500: Internal rotki error

Uploading custom asset icons
===============================

.. http:put:: /api/(version)/assets/icon/modify
.. http:post:: /api/(version)/assets/icon/modify

   PUT imports a local file and POST uploads one. A custom icon takes precedence over the default asset icon.
   Files must be at most 2 MiB and match their extension. PNG, JPEG and WebP images must be static and
   no larger than 2048 pixels on either side. Validation checks headers and declared dimensions without
   decoding raster pixels. SVG files must have an SVG root and cannot include a DTD, processing instructions,
   scripts, event handlers, foreign objects, animation elements, XML base URLs or external href references.
   Failed validation leaves the current icon unchanged.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/icon/modify HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"file": "/path/to/file", "asset": "eip155:1/erc20:0x6810e776880C02933D47DB1b9fc05908e5386b96"}

   :reqjson string file: The path to the image file to upload for PUT. The file itself for POST.
   :reqjson string asset: Identifier of the asset to be updated.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": {"identifier": "eip155:1/erc20:0x6810e776880C02933D47DB1b9fc05908e5386b96"}, "message": ""}

   :resjson string identifier: The identifier of the asset for which the icon was uploaded.
   :statuscode 200: Icon successfully uploaded
   :statuscode 400: The icon is invalid, exceeds a size limit or the request is malformed.
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error


Refreshing asset icons
===============================

.. http:patch:: /api/(version)/assets/icon/modify

   Doing a PATCH on the asset icon endpoint will refresh the icon of the given asset.
   First, the cache of the icon of the given asset is deleted and then re-queried from CoinGecko and saved to the filesystem.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/assets/icon/modify HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"asset": "eip155:1/erc20:0x0bc529c00C6401aEF6D220BE8C6Ea1667F6Ad93e"}

   :reqjson string asset: Identifier of the asset to be refreshed.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": true, "message": ""}

   :statuscode 200: Icon successfully deleted and re-queried.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is logged in.
   :statuscode 404: Unable to refresh icon at the moment.
   :statuscode 500: Internal rotki error


Get connector asset mappings
============================

.. http:post:: /api/(version)/assets/connectormappings

    Doing a POST on the connector asset mappings endpoint will return all the paginated asset mappings for the given filter. A mapping maps the symbol an exchange connector uses for an asset to the asset's identifier.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        POST /api/1/assets/connectormappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "offset": 20,
          "limit": 2
        }

    :reqjson str connector[optional]: If given, filter the returned mappings only for the connector. Possible values can be any supported exchange connector, ``null`` to get the mappings that are common for all connectors, or omitting it to get all the mappings.
    :reqjson str connector_symbol[optional]: Filter the exchange symbols using the provided string.
    :reqjson int limit: This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
    :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": {
              "entries": [
                { "asset": "eip155:1/erc20:0x6810e776880C02933D47DB1b9fc05908e5386b96", "connector_symbol": "GNO", "connector": "binance"},
                { "asset": "eip155:1/erc20:0x95aD61b0a150d79219dCF64E1E6Cc01f0B64C4cE", "connector_symbol": "SHIB", "connector": "kraken"}
              ],
              "entries_found": 1500,
              "entries_total": 1500
            },
            "message": ""
        }

    :resjson object entries: An array of mapping objects. Each entry is composed of the asset identifier under the ``"asset"`` key, its ticker symbol used by the connector under the ``"connector_symbol"`` key, and the connector under the ``"connector"`` key (``null`` for a mapping common to all connectors).
    :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
    :resjson int entries_total: The number of total entries ignoring all filters.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were returned successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 500: Internal rotki error.


Insert connector asset mappings
===============================

.. http:put:: /api/(version)/assets/connectormappings

    Doing a PUT on the connector asset mappings endpoint with a list of entries, each containing an asset's identifier, a connector and the connector's symbol for the asset, will save these mappings in the DB.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        PUT /api/1/assets/connectormappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            { "asset": "eip155:1/erc20:0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "connector_symbol": "UNI", "connector": "kucoin"},
            { "asset": "eip155:1/erc20:0xF57e7e7C23978C3cAEC3C3548E3D615c346e79fF", "connector_symbol": "IMX", "connector": "kraken"}
          ]
        }

    :reqjson object entries: A list of mappings containing ``"asset"``, ``"connector_symbol"``, and ``"connector"`` to be saved in the database

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in the case the mappings were added successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were added successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 409: Some of the provided mappings already exist in the database or assets have incorrect format.
    :statuscode 500: Internal rotki error.


Update connector asset mappings
===============================

.. http:patch:: /api/(version)/assets/connectormappings

    Doing a PATCH on the connector asset mappings endpoint with a list of entries, each containing an asset's identifier, a connector and the connector's symbol for the asset, will update these mappings in the DB.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        PATCH /api/1/assets/connectormappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            { "asset": "eip155:1/erc20:0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "connector_symbol": "UNI", "connector": "kraken"},
            { "asset": "eip155:1/erc20:0xF57e7e7C23978C3cAEC3C3548E3D615c346e79fF", "connector_symbol": "IMX", "connector": "kucoin"}
          ]
        }

    :reqjson object entries: A list of mappings containing ``"asset"``, ``"connector_symbol"``, and ``"connector"`` to be updated in the database.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in case the mappings were updated successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were updated successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 409: Some of the provided mappings don't exist in the database or assets have incorrect format.
    :statuscode 500: Internal rotki error.


Delete connector asset mappings
===============================

.. http:delete:: /api/(version)/assets/connectormappings

    Doing a DELETE on the connector asset mappings endpoint with a list of entries, each containing a connector and the connector's symbol for an asset, will delete these mappings from the DB.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        DELETE /api/1/assets/connectormappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            {"connector_symbol": "UNI", "connector": "kraken"},
            {"connector_symbol": "IMX", "connector": "kucoin"}
          ]
        }

    :reqjson object entries: A list of objects containing ``"connector_symbol"`` and ``"connector"`` whose mappings should be deleted from the database.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in case the mappings were deleted successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were deleted successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 409: Some of the provided asset identifiers don't exist in the database for the given location or their format is incorrect.
    :statuscode 500: Internal rotki error.

Resolving connector symbols
===========================

.. http:post:: /api/(version)/assets/connectormappings/resolve

    Doing a POST on this endpoint with a list of connector symbols returns the ones that now resolve to an asset, using the same resolution the connector applies to its own data. It is used to find reported unknown exchange assets that a mapping or asset added since then has resolved.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        POST /api/1/assets/connectormappings/resolve HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            {"connector_symbol": "BTTC", "connector": "binance"},
            {"connector_symbol": "NOTANASSET", "connector": "kraken"}
          ]
        }

    :reqjson object entries: A list of objects containing ``"connector_symbol"`` and ``"connector"``. The connector is not validated, so an entry naming a connector rotki no longer supports is resolved through its symbol mappings alone.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": [
                {"connector": "binance", "connector_symbol": "BTTC", "asset": "eip155:1/erc20:0xC669928185DbCE49d2230CC9B0979BE6DC797957"}
            ],
            "message": ""
        }

    :resjson list result: The entries that resolve to an asset, each with the ``"asset"`` identifier it resolves to. Entries that are still unknown or unsupported are left out.
    :statuscode 200: Symbols were resolved successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 500: Internal rotki error.


Get asset mappings for a counterparty
======================================

.. http:post:: /api/(version)/assets/counterpartymappings

    Doing a POST on the counterparty asset mappings endpoint will return all the paginated counterparty assets mappings for the given filter.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        POST /api/1/assets/counterpartymappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "offset": 20,
          "limit": 2
        }

    :reqjson str counterparty[optional]: If given, filter the returned mappings only for the counterparty. Possible values can be any supported counterparty, or omitting it to get all the mappings.
    :reqjson str counterparty_symbol[optional]: Filter the counterparty symbols using the provided string.
    :reqjson int limit: This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
    :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": {
              "entries": [
                { "asset": "eip155:1/erc20:0x6810e776880C02933D47DB1b9fc05908e5386b96", "counterparty_symbol": "GNO", "counterparty": "hyperliquid"},
                { "asset": "eip155:1/erc20:0x95aD61b0a150d79219dCF64E1E6Cc01f0B64C4cE", "counterparty_symbol": "SHIB", "counterparty": "hyperliquid"}
              ],
              "entries_found": 1500,
              "entries_total": 1500
            },
            "message": ""
        }

    :resjson object entries: An array of mapping objects. Each entry is composed of the asset identifier under the ``"asset"`` key, its ticker symbol used in the counterparty under the ``"counterparty_symbol"`` key, and its counterparty under the ``"counterparty"`` key.
    :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
    :resjson int entries_total: The number of total entries ignoring all filters.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were returned successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 500: Internal rotki error.


Insert asset mappings for a counterparty
=============================================

.. http:put:: /api/(version)/assets/counterpartymappings

    Doing a PUT on the counterparty asset mappings endpoint with a list of entries, and each entry containing an asset's identifier, its counterparty and its counterparty symbol will save these mappings in the DB.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        PUT /api/1/assets/counterpartymappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            { "asset": "eip155:1/erc20:0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "counterparty_symbol": "UNI", "counterparty": "hyperliquid"},
            { "asset": "eip155:1/erc20:0xF57e7e7C23978C3cAEC3C3548E3D615c346e79fF", "counterparty_symbol": "IMX", "counterparty": "hyperliquid"}
          ]
        }

    :reqjson object entries: A list of mappings containing ``"asset"``, ``"counterparty_symbol"``, and ``"counterparty"`` to be saved in the database

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in the case the mappings were added successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were added successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 409: Some of the provided mappings already exist in the database or assets have incorrect format.
    :statuscode 500: Internal rotki error.


Update asset mappings for a counterparty
=============================================

.. http:patch:: /api/(version)/assets/counterpartymappings

    Doing a PATCH on the counterparty asset mappings endpoint with a list of entries, and each entry containing an asset's identifier, its counterparty, and its counterparty symbol will updates these mappings in the DB.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        PATCH /api/1/assets/counterpartymappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "location": "kucoin",
          "entries": [
            { "asset": "eip155:1/erc20:0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "counterparty_symbol": "UNI", "counterparty": "hyperliquid"},
            { "asset": "eip155:1/erc20:0xF57e7e7C23978C3cAEC3C3548E3D615c346e79fF", "counterparty_symbol": "IMX", "counterparty": "hyperliquid"}
          ]
        }

    :reqjson object entries: A list of mappings containing ``"asset"``, ``"counterparty_symbol"``, and ``"counterparty"`` to be updated in the database.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in case the mappings were updated successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were updated successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 409: Some of the provided mappings don't exist in the database or assets have incorrect format.
    :statuscode 500: Internal rotki error.


Delete asset mappings for a counterparty
=============================================

.. http:delete:: /api/(version)/assets/counterpartymappings

    Doing a DELETE on the counterparty asset mappings endpoint with a list of entries, and each entry containing an asset's counterparty, and its counterparty symbol will delete these mappings from the DB.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        DELETE /api/1/assets/counterpartymappings HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            {"counterparty_symbol": "UNI", "counterparty": "hyperliquid"},
            {"counterparty_symbol": "IMX", "counterparty": "hyperliquid"}
          ]
        }

    :reqjson object entries: A list of objects containing ``"counterparty_symbol"`` and ``"counterparty"`` whose mappings should be deleted from the database.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in case the mappings were deleted successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were deleted successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 409: Some of the provided asset identifiers don't exist in the database for the given counterparty or their format is incorrect.
    :statuscode 500: Internal rotki error.


Statistics for netvalue over time
====================================

.. http:get:: /api/(version)/statistics/netvalue

   Doing a GET on the statistics netvalue over time endpoint will return all the saved historical data points with user's history. For non-premium users this returns up to 2 weeks of data in the past.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/statistics/netvalue HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "times": [1571992200, 1572078657],
              "data": ["15000", "17541.23"]
          },
          "message": ""
      }

   :resjson list[integer] times: A list of timestamps for the returned data points
   :resjson list[string] data: A list of net usd value for the corresponding timestamps. They are matched by list index.
   :statuscode 200: Netvalue statistics successfully queried.
   :statuscode 400: Provided JSON is in some way malformed.
   :Statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Statistics for asset or collection balance over time
=====================================================

.. http:post:: /api/(version)/statistics/balance

   .. note::
      This endpoint is only available for premium users


   Doing a POST on the statistics asset/collection balance over time endpoint will return all saved balance entries for an asset. Optionally you can filter for a specific time range by providing appropriate arguments. Depending on the given argument this will either query a single asset or a collection of assets.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/statistics/balance HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1514764800, "to_timestamp": 1572080165, "asset": "BTC"}

   :reqjson int from_timestamp: The timestamp after which to return saved balances for the asset. If not given zero is considered as the start.
   :reqjson int to_timestamp: The timestamp until which to return saved balances for the asset. If not given all balances until now are returned.
   :reqjson string asset: Identifier of the asset. This is mutually exclusive with the collection id. If this is given then only a single asset's balances will be queried. If not given a collection_id MUST be given.
   :reqjson integer collection_id: Collection id to query. This is mutually exclusive with the asset. If this is given then combined balances of all assets of the collection are returned. If not given an asset MUST be given.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
              "time": 1571992200,
              "amount": "1.1",
              "usd_value": "8901.1"
              }, {
              "time": 15720001,
              "amount": "1.2",
              "usd_value": "9501.3"
          }],
          "message": ""
      }

   :resjson list(object) result: A list of asset balance entries.
   :resjsonarr integer time: The timestamp of the balance entry.
   :resjsonarr number amount: The amount of the balance entry.
   :resjsonarr number usd_value: The usd_value of the balance entry at the given timestamp.

   :statuscode 200: Single asset balance statistics successfully queried
   :statuscode 400: Provided JSON is in some way malformed or data is invalid.
   :statuscode 401: No user is currently logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error

Statistics for value distribution
==================================

.. http:get:: /api/(version)/statistics/value_distribution

   Doing a GET on the statistics value distribution endpoint with the ``"distribution_by": "location"`` argument will return the distribution of netvalue across all locations.

   .. note::
      This endpoint is only available for premium users

   .. note::
      This endpoint also accepts parameters as query arguments.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/statistics/value_distribution HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"distribution_by": "location"}

   :reqjson str distribution_by: The type of distribution to return. It can only be ``"location"`` or ``"asset"``.
   :param str distribution_by: The type of distribution to return. It can only be ``"location"`` or ``"asset"``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
              "time": 1571992200,
              "location": "kraken",
              "usd_value": "8901.1"
              }, {
              "time": 1571992200,
              "location": "binance",
              "usd_value": "9501.3"
          }],
          "message": ""
      }

   :resjson list(object) result: A list of location data entries.
   :resjsonarr integer time: The timestamp of the entry
   :resjsonarr string location: The location of the entry.
   :resjsonarr string usd_value: The value of the entry in $.

   :statuscode 200: Value distribution successfully queried.
   :statuscode 400: Provided JSON is in some way malformed or data is invalid.
   :statuscode 401: No user is currently logged in.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error.

.. http:get:: /api/(version)/statistics/value_distribution

   .. note::
      This endpoint is only available for premium users

   Doing a GET on the statistics value distribution endpoint with the ``"distribution_by": "asset"`` argument will return the distribution of netvalue across all assets.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/statistics/value_distribution HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"distribution_by": "asset"}

   :reqjson str distribution_by: The type of distribution to return. It can only be ``"location"`` or ``"asset"``.
   :param str distribution_by: The type of distribution to return. It can only be ``"location"`` or ``"asset"``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
              "time": 1571992200,
              "asset": "BTC",
              "amount": "1.2",
              "usd_value": "8901.1"
              }, {
              "time": 1571992200,
              "asset": "ETH",
              "amount": "80.44",
              "usd_value": "9501.3"
          }],
          "message": ""
      }

   :resjson list(object) result: A list of asset balance data entries. Each entry contains the timestamp of the entry, the assets, the amount in asset and the equivalent usd value at the time.
   :resjsonarr integer time: The timestamp of the balance entry.
   :resjsonarr string asset: The name of the asset for the balance entry.
   :resjsonarr string amount: The amount in asset for the balance entry.
   :resjsonarr string usd_value: The amount in $ for the balance entry at the time of query.

   :statuscode 200: Value distribution successfully queried.
   :statuscode 400: Provided JSON is in some way malformed or data is invalid.
   :statuscode 401: No user is currently logged in.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error.

Interactions between tracked accounts
=====================================

.. http:get:: /api/(version)/statistics/address_interactions

   Doing a GET on this endpoint returns the transactions that link two tracked accounts: transfers between them, matched bridge transfers from one to the other, and deposits of both to the same exchange deposit address.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/statistics/address_interactions HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {
                  "chain": "eth",
                  "source": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
                  "target": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
                  "tx_hash": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                  "target_chain": "optimism",
                  "target_tx_hash": "0x1b0e1a1b5b3e4b7a2a2f0fd1c8a7e0a3a3de7a3c3f4a5d0e9f1b2c3d4e5f6a7b"
              },
              {
                  "chain": "eth",
                  "source": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
                  "target": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
                  "tx_hash": "0x5c8f7a1d2e3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5",
                  "deposit_address": "0xD3a5bCd5f4aE1c2B3d4E5f60718293a4B5c6D7e8",
                  "deposit_exchange": "kraken"
              }
          ],
          "message": ""
      }

   :resjson list[object] result: One entry per pair of accounts and transaction.
   :resjson string chain: The chain of the transaction.
   :resjson string source: The first account. Only bridge transfers have a direction, from ``source`` to ``target``.
   :resjson string target: The second account.
   :resjson string tx_hash: The reference of the transaction.
   :resjson string target_chain: The chain the bridged funds arrived at. Only present for bridge transfers.
   :resjson string target_tx_hash: The reference of the transaction in which they arrived. Only present for bridge transfers.
   :resjson string deposit_address: The exchange deposit address both accounts sent to. Only present for shared deposit addresses.
   :resjson string deposit_exchange: The exchange the deposit address belongs to. Left out if it isn't known or the evidence is conflicting.
   :statuscode 200: Interactions returned.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Statistics rendering code
================================

.. http:get:: /api/(version)/statistics/renderer

   Doing a GET on the statistics renderer will return the code to render the statistics if the currently logged in user is a premium user.

   .. note::
      This endpoint is only available for premium users


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/statistics/renderer HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": "code goes here",
          "message": ""
      }


   :resjson string result: The source code of the renderer.
   :statuscode 200: Rendering code successfully returned.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: There is a problem reaching the rotki server.
   :statuscode 500: Internal rotki error.

Dealing with History Events
============================================

.. http:post:: /api/(version)/history/events

   Doing a POST on this endpoint with the given filter parameters will return all history events matching the filter. All arguments are optional. If nothing is given all events will be returned.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "from_timestamp": 1500,
          "to_timestamp": 999999
      }

   .. _history_base_entry_schema_section:

   :reqjson int limit: This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson object otherargs: Check the documentation of the remaining arguments `here <filter-request-args-label_>`_.
   :reqjson list[string] state_markers: Optional. A list of state markers to filter events by. Events matching any of the specified markers will be returned. Valid values are ``customized``, ``profit adjustment``, ``matched``, ``imported from csv``, ``synthetic``. If not provided, no marker filtering is applied.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "entries": [{
                  "entry": {
                      "identifier": 1,
                      "entry_type": "evm event",
                      "asset": "ETH",
                      "amount": "0.00863351371344",
                      "counterparty": "gas",
                      "group_identifier": "10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "event_subtype": "fee",
                      "event_type": "spend",
                      "location": "ethereum",
                      "location_label": "0x6e15887E2CEC81434C16D587709f64603b39b545",
                      "auto_notes": "Burn 0.00863351371344 ETH for gas",
                      "sequence_index": 0,
                      "timestamp": 1642802807,
                      "tx_ref": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "address": null,
                      "product": null
                  },
                  "event_accounting_rule_status": "not processed",
                  "states": ["customized"],
                  "hidden": true,
                  "grouped_events_num": 1
              }, {
                  "entry": {
                      "identifier": 2,
                      "entry_type": "evm event",
                      "asset": "ETH",
                      "amount": "0.00163351371344",
                      "counterparty": "gas",
                      "group_identifier": "10x1c822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "event_subtype": "fee",
                      "event_type": "spend",
                      "location": "ethereum",
                      "location_label": "0xce15887E2CEC81434C16D587709f64603b39b545",
                      "auto_notes": "Burn 0.00863351371344 ETH for gas",
                      "sequence_index": 0,
                      "timestamp": 1642802807,
                      "tx_ref": "0x1c822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "address": null,
                      "product": null
                  },
                  "event_accounting_rule_status": "not processed",
                  "grouped_events_num": 3
              }, {
                  "entry": {
                      "identifier": 3,
                      "entry_type": "eth withdrawal event",
                      "asset": "ETH",
                      "amount": "0.00163351371344",
                      "group_identifier": "EW_1454_20453",
                      "event_subtype": "remove asset",
                      "event_type": "staking",
                      "location": "ethereum",
                      "location_label": "0xce15887E2CEC81434C16D587709f64603b39b545",
                      "auto_notes": "Withdraw 0.00163351371344 ETH from validator 1454",
                      "sequence_index": 0,
                      "timestamp": 1652802807,
                      "validator_index": 1454,
                      "is_exit": false
                  },
                  "event_accounting_rule_status": "not processed",
                  "hidden": true,
                  "grouped_events_num": 1
              }, {
                  "entry": {
                      "identifier": 4,
                      "entry_type": "eth block event",
                      "asset": "ETH",
                      "amount": "0.00163351371344",
                      "group_identifier": "evm_1_block_15534342",
                      "event_subtype": "block production",
                      "event_type": "staking",
                      "location": "ethereum",
                      "location_label": "0xce15887E2CEC81434C16D587709f64603b39b545",
                      "auto_notes": "Validator 1454 produced block 15534342 with 0.00163351371344 going to 0xce15887E2CEC81434C16D587709f64603b39b545 as the block reward",
                      "sequence_index": 0,
                      "timestamp": 1652802807,
                      "validator_index": 1454,
                      "block_number": 15534342
                  },
                  "event_accounting_rule_status": "not processed",
                  "grouped_events_num": 2
              },  {
                  "entry": {
                      "identifier": 5,
                      "entry_type": "eth deposit event",
                      "asset": "ETH",
                      "amount": "32",
                      "counterparty": "eth2",
                      "group_identifier": "10x2c822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "event_subtype": "deposit asset",
                      "event_type": "staking",
                      "location": "ethereum",
                      "location_label": "0xA215887E2CEC81434C16D587709f64603b39b545",
                      "auto_notes": "Deposit 32 ETH to validator 4242",
                      "sequence_index": 15,
                      "timestamp": 1642802807,
                      "tx_ref": "0x2c822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "address": "0x00000000219ab540356cBB839Cbe05303d7705Fa",
                      "product": "staking",
                      "validator_index": 4242
                  },
                  "event_accounting_rule_status": "not processed",
                  "grouped_events_num": 3
              }, {
                  "entry": {
                      "identifier": 6,
                      "entry_type": "asset movement event",
                      "timestamp": 1739575021000,
                      "event_type": "deposit",
                      "event_subtype": "deposit asset",
                      "location": "binanceus",
                      "location_label": "Binance US 1",
                      "asset": "eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                      "amount": "200",
                      "group_identifier": "269b64de6a51caa372a3b455341a41a9da2ae743794e81011b5da1c3b6e1195b",
                      "sequence_index": 0,
                      "extra_data": {
                          "address": "0x29aE5D9A1f28f82c358f8DF5A029bC0D5452b66E",
                          "transaction_id": "0x94a0c141c92b5acbad63aad1edea819a4aba2a39c01203eadd537436b3dd6a63"
                      },
                      "user_notes": "From my metamask wallet",
                      "auto_notes": "Deposit 200 USDC to Binance US"
                  },
                  "event_accounting_rule_status": "has rule"
              }, {
                  "entry": {
                      "identifier": 7,
                      "entry_type": "swap event",
                      "timestamp": 1732150909806,
                      "event_type": "trade",
                      "event_subtype": "spend",
                      "location": "kraken",
                      "location_label": null,
                      "asset": "USD",
                      "amount": "32.2400",
                      "group_identifier": "9e0bfb56dbe8c3d4d3a71584740826df3f901cb0c55a11ee33887afefc7a99d7",
                      "sequence_index": 0,
                      "extra_data": null,
                      "auto_notes": "Swap 32.2400 USD in Kraken"
                  },
                  "grouped_events_num": 3,
                  "event_accounting_rule_status": "has rule"
              }, {
                  "entry": {
                      "identifier": 8,
                      "entry_type": "swap event",
                      "timestamp": 1732150909806,
                      "event_type": "trade",
                      "event_subtype": "receive",
                      "location": "kraken",
                      "location_label": null,
                      "asset": "XMR",
                      "amount": "0.2000496400",
                      "group_identifier": "9e0bfb56dbe8c3d4d3a71584740826df3f901cb0c55a11ee33887afefc7a99d7",
                      "sequence_index": 1,
                      "extra_data": null,
                      "auto_notes": "Receive 0.2000496400 XMR after a swap in Kraken"
                  },
                  "grouped_events_num": 3,
                  "event_accounting_rule_status": "processed"
              }, {
                  "entry": {
                      "identifier": 9,
                      "entry_type": "swap event",
                      "timestamp": 1732150909806,
                      "event_type": "trade",
                      "event_subtype": "fee",
                      "location": "kraken",
                      "location_label": null,
                      "asset": "USD",
                      "amount": "0.1290",
                      "group_identifier": "9e0bfb56dbe8c3d4d3a71584740826df3f901cb0c55a11ee33887afefc7a99d7",
                      "sequence_index": 2,
                      "extra_data": null,
                      "auto_notes": "Spend 0.1290 USD as Kraken swap fee"
                  },
                  "grouped_events_num": 3,
                  "event_accounting_rule_status": "processed"
              }, [{
                  "entry": {
                      "timestamp": 1569924575000,
                      "event_type": "multi trade",
                      "event_subtype": "spend",
                      "location": "ethereum",
                      "location_label": null,
                      "asset": "ETH",
                      "amount": "0.123",
                      "identifier": 10,
                      "entry_type": "evm swap event",
                      "group_identifier": "10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "sequence_index": 5,
                      "extra_data": null,
                      "tx_ref": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "counterparty": null,
                      "product": null,
                      "address": null
                  },
                  "event_accounting_rule_status": "not processed"
              }, {
                  "entry": {
                      "timestamp": 1569924575000,
                      "event_type": "multi trade",
                      "event_subtype": "spend",
                      "location": "ethereum",
                      "location_label": null,
                      "asset": "eip155:1/erc20:0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
                      "amount": "0.0032",
                      "identifier": 7,
                      "entry_type": "evm swap event",
                      "group_identifier": "10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "sequence_index": 6,
                      "extra_data": null,
                      "tx_ref": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "counterparty": null,
                      "product": null,
                      "address": null
                  },
                  "event_accounting_rule_status": "not processed"
              }, {
                  "entry": {
                      "timestamp": 1569924575000,
                      "event_type": "multi trade",
                      "event_subtype": "receive",
                      "location": "ethereum",
                      "location_label": null,
                      "asset": "eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                      "amount": "120",
                      "identifier": 8,
                      "entry_type": "evm swap event",
                      "group_identifier": "10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "sequence_index": 7,
                      "extra_data": null,
                      "tx_ref": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "counterparty": null,
                      "product": null,
                      "address": null
                  },
                  "event_accounting_rule_status": "not processed"
              }, {
                  "entry": {
                      "timestamp": 1569924575000,
                      "event_type": "multi trade",
                      "event_subtype": "fee",
                      "location": "ethereum",
                      "location_label": null,
                      "asset": "ETH",
                      "amount": "0.0002",
                      "identifier": 10,
                      "entry_type": "evm swap event",
                      "group_identifier": "10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "sequence_index": 9,
                      "extra_data": null,
                      "tx_ref": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                      "counterparty": null,
                      "product": null,
                      "address": null
                  },
                  "event_accounting_rule_status": "not processed"
              }]],
              "entries_found": 95,
              "entries_found_total": 95,
              "entries_limit": 500,
              "entries_total": 1000
          },
          "message": ""
      }

   :resjson list entries: A list of history events, with some events grouped into sub-lists (for instance the spend/receive/fee events making up a swap). Each event is an object comprised of the event entry object and various metadata fields and flags. See below for the complete structure.
   :resjson string entries[].entry.identifier: Common key. This is the identifier of a single event.
   :resjson string entries[].entry.entry_type: Common key. This identifies the category of the event and determines the schema. Possible values are: ``"history event"``, ``"evm event"``, ``"eth withdrawal event"``, ``"eth block event"``, ``"eth deposit event"``.
   :resjson string entries[].entry.group_identifier: Common key. An identifier grouping multiple events under a common group. This is how we group transaction events under a transaction, staking related events under block production etc.
   :resjson string[optional] entries[].entry.actual_group_identifier: The actual group identifier of the event as stored in the DB. Used when events from different underlying groups are all joined into a single group for display in the frontend.
   :resjson int entries[].entry.sequence_index: Common key. This is an index that tries to provide the order of history entries for a single group_identifier.
   :resjson int entries[].entry.timestamp: Common key. The timestamp of the entry
   :resjson string entries[].event_accounting_rule_status: It explains the status of accounting rules for the event. Possible values are: ``has rule``: Meaning the event has a rule. ``processed``: meaning the event will be processed because it is affected by another event. ``not processed`` meaning it doesn't have any rule and won't be processed by accounting.
   :resjson string entries[].entry.location: Common key. The location of the entry. Such as "ethereum", "optimism", etc.
   :resjson string entries[].entry.asset: Common key. The asset involved in the event.
   :resjson object entries[].entry.amount: Common key. The amount of the asset involved in the event.
   :resjson string entries[].entry.event_type: Common key. The type of the event. Valid values are retrieved from the backend.
   :resjson string entries[].entry.event_subtype: Common key. The subtype of the event. Valid values are retrieved from the backend.
   :resjson string entries[].entry.location_label: Common key. The location_label of the event. This means different things depending on event category. For evm events it's the initiating address. For withdrawal events the recipient address. For block production events the fee recipient.
   :resjson string entries[].entry.user_notes: Common key. Custom notes for the event set by the user. Can be missing.
   :resjson string entries[].entry.auto_notes: Common key. Autogenerated string description of the event. Can be missing.
   :resjson string entries[].entry.tx_ref: Evm event, Solana event & eth deposit key. The transaction hash of the event.
   :resjson string entries[].entry.counterparty: Evm event & eth deposit key. The counterparty of the event. This is most of the times a protocol such as uniswap, but can also be an exchange name such as kraken. Possible values are requested by the backend.
   :resjson string entries[].entry.product: Evm event & eth deposit key. This is the product type with which the event interacts. Such as pool, staking contract etc. Possible values are requested by the backend.
   :resjson string entries[].entry.address: Evm event & eth deposit key. This is the address of the contract the event interacts with if there is one.
   :resjson int entries[].entry.validator_index: Eth staking (withdrawal + block production + eth deposit) key. The index of the validator related to the event.
   :resjson bool entries[].entry.is_exit: Eth withdrawal event key. A boolean denoting if the withdrawal is a full exit or not.
   :resjson int entries[].entry.block_number: Eth block event key. An integer representing the number of the block for which the event is made.
   :resjson object entries[].entry.extra_data: Optional. Additional data specific to the event type.
   :resjson list entries[].states: Optional. List of state tags for the event. Valid states are ``customized``, ``profit adjustment``, ``matched``, ``imported from csv``, ``synthetic``.
   :resjson bool entries[].hidden: Optional. If true, this event should be hidden in the UI due to consolidation of events.
   :resjson bool entries[].ignored_in_accounting: Optional. Set to true when the user has marked this event as ignored.
   :resjson bool entries[].has_ignored_assets: Optional. Set to true when the event group contains ignored assets, indicating that some events may have been excluded by ignored assets filtering.
   :resjson bool entries[].has_details: Optional. If true, it is possible to call /history/events/details endpoint to retrieve extra information about the event.
   :resjson int entries[].grouped_events_num: Optional. Present when ``aggregate_by_group_ids`` is true. The number of events under this group identifier. The consumer has to query this endpoint again with ``aggregate_by_group_ids`` set to false and with the ``group_identifiers`` filter set to the identifier of the events having more than 1 event.
   :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
   :resjson int entries_found_total: Only present without premium. The number of entries found for the current filter, without the limit of the free version.
   :resjson int entries_limit: The limit of entries if free version. -1 for premium.
   :resjson int entries_total: The number of total entries ignoring all filters.
   :statuscode 200: Events successfully queried
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in or failure at event addition.
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/history/events

   .. _add_event_args_label:

   Doing a PUT on this endpoint can add a new event to rotki. For each entry type, the specified arguments are different. The unique identifier for the entry is returned as success.

   .. tab:: History Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
               "entry_type": "history event",
               "group_identifier": "RE_xxxxxxxxxx",
               "location": "ethereum",
               "timestamp": 1569924574,
               "amount": "1.542",
               "sequence_index": 162,
               "event_type": "informational",
               "event_subtype": "approve",
               "asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
               "location_label": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
               "user_notes": "Approve 1 SAI of 0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12 for spending by 0xdf869FAD6dB91f437B59F1EdEFab319493D4C4cE"
            }

         :reqjson int sequence_index: This is an index that tries to provide the order of history entries for a single group_identifier.
         :reqjson string location: The location of the entry. Such as "ethereum", "optimism", etc.
         :reqjson object amount: The amount of the event.
         :reqjson string asset: The asset identifier for this entry
         :reqjson string group_identifier: The group identifier to be used for the event.
         :reqjson string event_type: The main event type of the entry. Possible event types can be seen in the `HistoryEventType enum <https://github.com/rotki/rotki/blob/59aa288dacd1776e62682e711a916f32a14c04c2/rotkehlchen/accounting/structures/types.py#L54>`_.
         :reqjson string event_subtype: The subtype for the entry. Possible event types can be seen in the `HistoryEventSubType enum <https://github.com/rotki/rotki/blob/59aa288dacd1776e62682e711a916f32a14c04c2/rotkehlchen/accounting/structures/types.py#L72>`_.
         :reqjson string[optional] location_label: location_label is a string field that allows to provide more information about the location. For example when we use this structure in blockchains can be used to specify the source address.
         :reqjson string[optional] user_notes: This is the user editable part of the description of the event entry in plain text explaining what is being done.

   .. tab:: Evm Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
               "entry_type": "evm event",
               "tx_ref": "0x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
               "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
               "sequence_index": 162,
               "timestamp": 1569924574,
               "location": "ethereum",
               "event_type": "informational",
               "asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
               "amount": "1.542",
               "location_label": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
               "user_notes": "Approve 1 SAI of 0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12 for spending by 0xdf869FAD6dB91f437B59F1EdEFab319493D4C4cE",
               "event_subtype": "approve",
               "counterparty": "0xdf869FAD6dB91f437B59F1EdEFab319493D4C4cE",
               "extra_data": {}
            }

         :reqjson string tx_ref: This is the transaction hash of the evm event
         :reqjson string[optional] group_identifier: The group identifier to be used for the event.
         :reqjson int sequence_index: This is an index that tries to provide the order of history entries for a single group_identifier.
         :reqjson string location: The location of the entry. Such as "ethereum", "optimism", etc.
         :reqjson object amount: The amount of the event.
         :reqjson string asset: The asset identifier for this entry
         :reqjson string event_type: The main event type of the entry. Possible event types can be seen in the `HistoryEventType enum <https://github.com/rotki/rotki/blob/59aa288dacd1776e62682e711a916f32a14c04c2/rotkehlchen/accounting/structures/types.py#L54>`_.
         :reqjson string event_subtype: The subtype for the entry. Possible event types can be seen in the `HistoryEventSubType enum <https://github.com/rotki/rotki/blob/59aa288dacd1776e62682e711a916f32a14c04c2/rotkehlchen/accounting/structures/types.py#L72>`_.
         :reqjson string[optional] location_label: location_label is a string field that allows to provide more information about the location. For example when we use this structure in blockchains can be used to specify the source address.
         :reqjson string[optional] user_notes: This is the user editable part of the description of the event entry in plain text explaining what is being done.
         :reqjson string[optional] counterparty: An identifier for a potential counterparty of the event entry. For a send it's the target. For a receive it's the sender. For bridged transfer it's the bridge's network identifier. For a protocol interaction it's the protocol.
         :reqjson string[optional] product: A defi product that this event is associated with (pool, gauge, etc).
         :reqjson string[optional] address: Any relevant address that this event interacted with.
         :reqjson object[optional] extra_data: An object containing any other data to be stored.

   .. tab:: Eth Block Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
               "entry_type": "eth block event",
               "group_identifier": "BLOCK_11",
               "timestamp": 1569924574,
               "amount": "1.542",
               "block_number": 11,
               "validator_index": 1,
               "fee_recipient": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
               "is_mev_reward": true
            }

         :reqjson string[optional] group_identifier: The group identifier to be used for the event.
         :reqjson object amount: The amount of the event.
         :reqjson int block_number: This is the number of the block where the event took place.
         :reqjson int validator_index: This is the index of the validator.
         :reqjson string fee_recipient: an evm address field to specify the fee recipient in an "eth block event".
         :reqjson bool is_mev_reward: true if the "eth block event" is an mev reward event.

   .. tab:: Eth Deposit Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
               "entry_type": "eth deposit event",
               "timestamp": 1569924574,
               "amount": "1.542",
               "tx_ref": "0x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
               "group_identifier": "RE_xxxxxxxxxx",
               "validator_index": 1,
               "sequence_index": 162,
               "depositor": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
               "extra_data": {}
            }

         :reqjson string tx_ref: This is the transaction hash of the evm event
         :reqjson int sequence_index: This is an index that tries to provide the order of history entries for a single group_identifier.
         :reqjson object amount: The amount of the event.
         :reqjson int validator_index: This is the index of the validator.
         :reqjson string[optional] group_identifier: The group identifier to be used for the event.
         :reqjson string depositor: an evm address field to specify the depositor in an "eth deposit event".
         :reqjson object[optional] extra_data: An object containing any other data to be stored.

   .. tab:: Eth Withdrawal Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
               "entry_type": "eth withdrawal event",
               "timestamp": 1569924574,
               "amount": "1.542",
               "is_exit": true,
               "validator_index": 1,
               "withdrawal_address": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
               "group_identifier": "EW_XX_XXXXX"
            }

         :reqjson string[optional] group_identifier: The group identifier to be used for the event.
         :reqjson object amount: The amount of the event.
         :reqjson int validator_index: This is the index of the validator.
         :reqjson string withdrawal_address: an evm address field to specify the withdrawer in an "eth withdrawal event".
         :reqjson bool is_exit: true if the "eth withdrawal event" is an exit event.

    .. tab:: Solana Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
               "entry_type": "solana event",
               "tx_ref": "58F9fNP78FiBCbVc2Gdy6on2d6pZiJcTbqib4MsTfNcgAXqS7UGp3a3eeEy7fRWnLiXaJjncUHdqtpCnEFuVsVEM",
               "timestamp": 1569924575,
               "amount": "1.5",
               "sequence_index": 1,
               "event_type": "trade",
               "event_subtype": "receive",
               "asset": "SOL",
               "location_label": "7Np41oeYqPefeNQEHSv1UDhYrehxin3NStESwCU85j7W",
               "user_notes": "received sol from swap"
            }

         :reqjson string tx_ref: This is the transaction signature of the solana event
         :reqjson int sequence_index: This is an index that tries to provide the order of history entries for a single group_identifier.
         :reqjson object amount: The amount of the event.
         :reqjson string asset: The asset identifier for this entry
         :reqjson string event_type: The main event type of the entry. Possible event types can be seen in the `HistoryEventType enum <https://github.com/rotki/rotki/blob/59aa288dacd1776e62682e711a916f32a14c04c2/rotkehlchen/accounting/structures/types.py#L54>`_.
         :reqjson string event_subtype: The subtype for the entry. Possible event types can be seen in the `HistoryEventSubType enum <https://github.com/rotki/rotki/blob/59aa288dacd1776e62682e711a916f32a14c04c2/rotkehlchen/accounting/structures/types.py#L72>`_.
         :reqjson string[optional] group_identifier: The group identifier to be used for the event.
         :reqjson string[optional] location_label: location_label is a string field that allows to provide more information about the location. For example when we use this structure in blockchains can be used to specify the source address.
         :reqjson string[optional] user_notes: This is the user editable part of the description of the event entry in plain text explaining what is being done.
         :reqjson string[optional] counterparty: An identifier for a potential counterparty of the event entry. For a send it's the target. For a receive it's the sender. For bridged transfer it's the bridge's network identifier. For a protocol interaction it's the protocol.
         :reqjson string[optional] address: Any relevant address that this event interacted with.
         :reqjson object[optional] extra_data: An object containing any other data to be stored.

   .. tab:: Asset Movement Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
                "entry_type": "asset movement event",
                "event_subtype": "receive",
                "timestamp": 1569924574,
                "amount": "0.5",
                "asset": "ETH",
                "location": "binance",
                "fee": "0.001",
                "fee_asset": "ETH",
                "address": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
                "transaction_id": "0x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
                "user_notes": ["Example note", ""],
                "group_identifier": "AM_xxxxxxxxxx"
            }

         :reqjson string event_subtype: The direction subtype of the movement. Must be ``"receive"`` or ``"spend"``.
         :reqjson object amount: The amount being moved.
         :reqjson string asset: The identifier of the asset being moved (e.g. "ETH", "BTC")
         :reqjson string location: The location/exchange where the movement occurred
         :reqjson string[optional] fee: The fee amount charged for the movement. If provided, fee_asset must also be provided
         :reqjson string[optional] fee_asset: The identifier of the asset in which the fee was paid. If provided, fee must also be provided
         :reqjson string[optional] address: The address involved in the movement
         :reqjson string[optional] transaction_id: The transaction hash of the movement.
         :reqjson string[optional] unique_id: A unique identifier for this asset movement used in conjunction with the location to generate the group_identifier. It's generally the uuid of the event in the exchange.
         :resjson list user_notes[optional]: Custom notes for each of the underlying events. Each note will be appended after the autogenerated event description.
         :reqjson string[optional] group_identifier: Custom identifier for the event (overrides the value generated from unique_id and location)

   .. tab:: Swap Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
                "entry_type": "swap event",
                "timestamp": 1569924576000,
                "location": "binance",
                "spend_amount": "0.01",
                "spend_asset": "ETH",
                "receive_amount": "20",
                "receive_asset": "USD",
                "fees": [{
                    "amount": "0.000004",
                    "asset": "ETH"
                }],
                "unique_id": "xxxxxxxxx",
                "user_notes": ["Example note", "", ""]
            }

         :reqjson string location: The location/exchange where the swap occurred
         :reqjson string spend_amount: The amount being spent
         :reqjson string spend_asset: The identifier of the asset being spent (e.g. "USD", "BTC")
         :reqjson string receive_amount: The amount being received
         :reqjson string receive_asset: The identifier of the asset being received (e.g. "USD", "BTC")
         :reqjson list[optional] fees: List of objects for each fee associated with the swap containing the ``amount`` and ``asset`` of each fee.
         :reqjson string[optional] unique_id: A unique identifier for this swap used in conjunction with the location to generate the event_identifier. It's generally the uuid of the event in the exchange if its an exchange event.
         :resjson list user_notes[optional]: Custom notes for each of the underlying events. Each note will be appended after the autogenerated event description.
         :reqjson string[optional] group_identifier: Custom identifier for the event (overrides the value generated from unique_id and location)
         :reqjson string[optional] location_label: A string field that provides more information about the location. For swaps this is the name of the specific exchange where the swap occurred (for instance "Kraken 1")

   .. tab:: Evm Swap Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
                "entry_type": "evm swap event",
                "timestamp": 1569924575000,
                "location": "ethereum",
                "spend": [{
                    "amount": "0.16",
                    "asset": "ETH",
                    "user_notes": "Swap 0.16 ETH",
                    "location_label": "0x6e15887E2CEC81434C16D587709f64603b39b545"
                }, {
                    "amount": "0.07",
                    "asset": "eip155:1/erc20:0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
                    "user_notes": "Swap 0.07 WETH",
                    "location_label": "0x6e15887E2CEC81434C16D587709f64603b39b545"
                }],
                "receive": [{
                    "amount": "0.003",
                    "asset": "eip155:1/erc20:0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
                    "user_notes": "Receive 0.003 WBTC after swap",
                    "location_label": "0x213B71067BE19cd5dBea3600Db0626859Ff15E78"
                }],
                "fee": [{
                    "amount": "0.0002",
                    "asset": "ETH",
                    "user_notes": "Pay 0.0002 ETH as swap fee",
                    "location_label": "0x6e15887E2CEC81434C16D587709f64603b39b545"
                }],
                "sequence_index": 0,
                "tx_ref": "0x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                "counterparty": "some counterparty",
                "address": "0xA090e606E30bD747d4E6245a1517EbE430F0057e"
            }

         Sub-event schema (objects in the ``spend``, ``receive``, and ``fee`` lists):

         :reqjson list[int][optional] identifier: Identifier of the existing event (only used when editing).
         :reqjson string amount: The amounts being spent
         :reqjson string asset: The identifiers of the assets being spent (e.g. "USD", "BTC")
         :reqjson string[optional] user_notes: Custom notes for the event
         :reqjson string[optional] location_label: The user address associated with the event

         Main schema:

         :reqjson string tx_ref: This is the transaction hash of the evm event
         :reqjson int sequence_index: This is an index that tries to provide the order of history entries for a single group_identifier. This value will be the index of the first event in the swap event group, and other events in the group will be given consecutive indexes after this value.
         :reqjson string location: The location/exchange where the swap occurred
         :reqjson list[object] spend: List of spend events. See above for sub-event object specification.
         :reqjson list[object] receive: List of receive events.
         :reqjson list[object][optional] fee: List of fee events.
         :reqjson string[optional] group_identifier: Custom identifier for the event.
         :reqjson string[optional] counterparty: An identifier for a potential counterparty of the event entry. For evm swaps this is the protocol that the swap interacted with.
         :reqjson string[optional] product: A defi product that this event is associated with (pool, gauge, etc).
         :reqjson string[optional] address: Any relevant address that this event interacted with.
         :reqjson object[optional] extra_data: An object containing any other data to be stored.

   .. tab:: Solana Swap Event

      **Example Request**:

      .. http:put:: /api/(version)/history/events

         .. http:example:: curl wget httpie python-requests

            PUT /api/1/history/events HTTP/1.1
            Host: localhost:5042
            Content-Type: application/json;charset=UTF-8

            {
                "entry_type": "solana swap event",
                "timestamp": 1569924575000,
                "spend": [{
                    "amount": "100",
                    "asset": "solana/token:EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                    "user_notes": "Swap 100 USDC",
                    "location_label": "7Np41oeYqPefeNQEHSv1UDhYrehxin3NStESwCU85j7W"
                }, {
                    "amount": "0.5",
                    "asset": "SOL",
                    "location_label": "8Qp42peZrPfgfORFITw2VEiZsfiyjQOUyDxFTxDVk8Y"
                }],
                "receive": [{
                    "amount": "2.5",
                    "asset": "solana/token:So11111111111111111111111111111111111111112",
                    "location_label": "JUP4LHuHiLdG1qZfzN5JYKmZvSd5mE1kEWy1UQ8K8oP"
                }],
                "fee": [{
                    "amount": "0.001",
                    "asset": "SOL"
                }],
                "sequence_index": 0,
                "tx_ref": "5BeydmN8zcpWknvki96jpQKeVz5Zdm3hS9zfzPY3MQGMPS66RjHHaKYbzt1YQmcUGcFvP8BZsXzSWt9kPDSo4o2t",
                "counterparty": "jupiter",
                "address": "7Np41oeYqPefeNQEHSv1UDhYrehxin3NStESwCU85j7W"
            }

         Sub-event schema (objects in the ``spend``, ``receive``, and ``fee`` lists):

         :reqjson list[int][optional] identifier: Identifier of the existing event (only used when editing).
         :reqjson string amount: The amounts being spent
         :reqjson string asset: The identifiers of the assets being spent (e.g. "USD", "BTC")
         :reqjson string[optional] user_notes: Custom notes for the event
         :reqjson string[optional] location_label: The user address associated with the event

         Main schema:

         :reqjson string tx_ref: This is the transaction signature of the solana event
         :reqjson int sequence_index: This is an index that tries to provide the order of history entries for a single group_identifier. This value will be the index of the first event in the swap event group, and other events in the group will be given consecutive indexes after this value.
         :reqjson list[object] spend: List of spend events. See above for sub-event object specification.
         :reqjson list[object] receive: List of receive events.
         :reqjson list[object][optional] fee: List of fee events.
         :reqjson string[optional] group_identifier: Custom identifier for the event.
         :reqjson string[optional] counterparty: An identifier for a potential counterparty of the event entry. For solana swaps this is the protocol that the swap interacted with.
         :reqjson string[optional] address: Any relevant address that this event interacted with.

   :reqjson string entry_type: The type of the event that will be processed. Different validation is used based on the value for this field. Possible values are: ``"history event"``, ``"evm event"``, ``"eth withdrawal event"``, ``"eth block event"``, ``"eth deposit event"``, ``"asset movement event"``, ``"swap event"``, ``"evm swap event"``, ``"solana swap event"``.
   :reqjson int timestamp: The timestamp of the entry **in milliseconds**.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"identifier": 243},
          "message": ""
      }

   :resjsonarr int identifier: The uniquely identifying identifier for this entry.
   :statuscode 200: Entry is successfully added.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in or failure at event addition.
   :statuscode 500: Internal rotki error

.. http:patch:: /api/(version)/history/events

   Doing a PATCH on this endpoint edits an existing base history entry in rotki's currently logged in user using the given ``identifier``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/history/events HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "entry_type": "evm event",
          "identifier": 243,
          "tx_ref": "0x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
          "sequence_index": 162,
          "timestamp": 1569924574,
          "location": "ethereum",
          "event_type": "informational",
          "asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
          "amount": "1.542",
          "location_label": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
          "user_notes": "Approve 1 SAI of 0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12 for spending by 0xdf869FAD6dB91f437B59F1EdEFab319493D4C4cE",
          "event_subtype": "approve",
          "counterparty": "0xdf869FAD6dB91f437B59F1EdEFab319493D4C4cE"
      }

   The request object uses all the same arguments for each entry type as the `add event endpoint <add_event_args_label_>`_, with the addition of the identifier which signifies which entry will be edited.
   When dealing with event types where all the events for an group_identifier are added/edited as a group (such as swap events and asset movements), use the identifier of the primary event in the group, i.e. for asset movements, the identifier of the deposit/withdrawal event, and for swap events, the identifier of the spend event.
   For events that are edited as a group but may have other events/groups with the same group_identifier (such as evm swap events), specify the identifiers of all the events in the group, for example: ``"identifiers": [1,2,3,4]``

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Event was successfully edited.
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in. Or event to edit was not found in the DB or edit is not allowed.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/history/events

   Doing a DELETE on this endpoint deletes history events from the DB for the currently logged in user. Events can be deleted by specific identifiers or by using filter parameters. All provided filters are combined (intersection) to determine which events to delete. At least one filter parameter must be provided to prevent accidental mass deletion. If any of the identifiers are the last for their transaction hash the call fails, unless the ``force_delete`` argument is given.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/history/events HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"identifiers" : [55, 65, 124]}

   **Example Request (delete by filter)**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/history/events HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"asset": "ETH", "from_timestamp": 1609459200}

   :reqjson bool force_delete: If true, then even if an event is the last event of a transaction it will be deleted. False by default.
   :reqjson object otherargs: Check the documentation of the remaining filter arguments `here <filter-request-args-label_>`_. Note that ``order_by_attributes`` and ``ascending`` are not applicable for deletion.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Events were successfully removed.
   :statuscode 400: Provided JSON is in some way malformed or no filter parameters were provided.
   :statuscode 409: No user is logged in, one of the identifiers does not exist or does not match the provided filters, or one of the identifiers was for the last event in the corresponding transaction hash and force_delete was false.
   :statuscode 500: Internal rotki error

Events imported from CSV
============================================

.. http:get:: /api/(version)/history/events/imported

   Doing a GET on this endpoint returns how many history events were imported from CSV files, per location.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/events/imported?location=kraken HTTP/1.1
      Host: localhost:5042

   :query string location: Optional. Only count the events of this location.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{"location": "kraken", "events_count": 120, "customized_events_count": 3}],
          "message": ""
      }

   :resjson string location: The location of the events.
   :resjson int events_count: The number of events imported from CSV.
   :resjson int customized_events_count: How many of them the user has customized.
   :statuscode 200: Counts returned.
   :statuscode 400: Provided query is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/history/events/imported

   Doing a DELETE on this endpoint deletes the events that were imported from CSV files, customized ones included. Events queried from exchange APIs are kept.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/history/events/imported HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"location": "kraken"}

   :reqjson string location: Optional. Only delete the events of this location. Events of every location are deleted if omitted.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: ``true`` on success.
   :statuscode 200: Events deleted.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Exporting History Events
============================================

.. http:post:: /api/(version)/history/events/export

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a POST on this endpoint with the given filter parameters will export a csv with all history events matching the filter to a file in the provided directory. Only the 'directory_path' argument is required. If no filter is used all the events will be exported.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/export HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "directory_path": "/home",
          "from_timestamp": 1500,
          "to_timestamp": 999999,
          "async_query": false
      }

   .. _history_export_schema_section:

   :reqjson bool match_exact_events: If set to true only the events that match the filter exactly will be exported otherwise the whole group of events that match the filter will be exported.
   :reqjson string directory_path: The directory in which to write the exported CSV file
   :reqjson object otherargs: Check the documentation of the remaining arguments `here <filter-request-args-label_>`_.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Events successfully exported
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in or failure at event export.
   :statuscode 500: Internal rotki error
   :statuscode 502: Couldn't fetch prices for all the events due to being rate limited.

.. http:put:: /api/(version)/history/events/export

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a PUT on this endpoint with the given filter parameters will export a csv with all history events matching the filters that can be downloaded later via the /history/events/export/download endpoint. All arguments are optional. If no filter is used all the events will be downloaded.

   .. _filter-request-args-label:

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/history/events/export HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "from_timestamp": 1500,
          "to_timestamp": 999999,
          "async_query": false
      }

   :reqjson list[string] order_by_attributes: This is the list of attributes of the transaction by which to order the results.
   :reqjson list[bool] ascending: Should the order be ascending? This is the default. If set to false, it will be on descending order.
   :reqjson bool aggregate_by_group_ids: A boolean determining if results should be grouped by common group identifiers. If true, the result will return only the first event of each group but also the number of events the group has. Default is false.
   :reqjson int from_timestamp: The timestamp from which to start querying. Default is 0.
   :reqjson int to_timestamp: The timestamp until which to query. Default is now.
   :reqjson bool inclusive_end_second: Optional. If true, events at any millisecond of the second given in ``to_timestamp`` match too. Defaults to false. Only for querying, exporting, deleting and finding the position of events.
   :reqjson list[int] identifiers: List of unique integer identifiers of the history events to retrieve.
   :reqjson list[string] group_identifiers: An optional list of group identifiers to filter for.
   :reqjson list[string] event_types: An optional list of event types by which to filter the decoded events.
   :reqjson list[string] event_subtypes: An optional list of event subtypes by which to filter the decoded events.
   :reqjson string location: An optional location identifier to filter events only for that location.
   :reqjson string location_scope: Optional. How ``location`` matches. ``exact`` (default) matches only the given location. ``subtree`` also matches every location below it in the location tree, so ``{"location": "banks", "location_scope": "subtree"}`` matches every bank. The subtree of ``total`` is every location.
   :reqjson list[string] location_labels: A list of location labels to optionally filter by. Location label is a string field that allows you to provide more information about the location. When used in blockchains, it is used to specify the user's address. For exchange events, it's the exchange name assigned by the user.
   :reqjson string notes_substring: An optional string to filter events by searching for a substring in the notes field. This searches both user notes and auto-generated notes. Auto-generated notes are matched without the asset symbol, so search for an asset with the asset filter rather than by its symbol in the notes.
   :reqjson object entry_types: An object with two keys named 'values' and 'behavior'. 'values' is a list of entry types to optionally filter by. 'behavior' is optional and is a string with the value 'include' or 'exclude' which defines the filtering behavior. It defaults to 'include'. Entry type is the event category and defines the schema. Possible values are: "history event," "evm event," "eth withdrawal event," "eth block event," "eth deposit event."
   :reqjson string asset: The asset to optionally filter by.
   :reqjson list[string] tx_refs: An optional list of transaction references to filter for. This will make it an EVM/Solana event query.
   :reqjson list[string] counterparties: An optional list of counterparties to filter by. List of strings. We currently have a special exception for "eth2" as a counterparty. It filters for all eth staking events if given. It can't be given along with other counterparties in a filter. Or with an entry types filter.
   :reqjson list[string] addresses: An optional list of EVM addresses to filter by in the set of counterparty addresses. This will make it an EVM/Solana event query.
   :reqjson list[int] validator_indices: An optional list of validator indices to filter by. This makes it an EthStakingevent query.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Events successfully exported
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in or failure at event download.
   :statuscode 500: Internal rotki error
   :statuscode 502: Couldn't fetch prices for all the events due to being rate limited.

Downloading Exported History Events
============================================

.. http:get:: /api/(version)/history/events/export/download

   Doing a GET on this endpoint will download the CSV exported in a previous call to the export endpoint and specified here with file_path.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/events/export/download HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "file_path": "/tmp/tmprg88k0co/history_events.csv"
      }

   .. _history_download_schema_section:

   :reqjson string file_path: The CSV file to be downloaded.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: text/csv

   :statuscode 200: CSV successfully downloaded
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in or failure.
   :statuscode 500: Internal rotki error

Querying online events
============================================

.. http:post:: /api/(version)/history/events/query

   Doing a POST on this endpoint will query latest online events for the given event type and save them in the DB

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/query HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": true,
          "query_type": "eth_withdrawals"
      }


   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :reqjson string query_type: The name of the type of events to query for. Valid values are: ``"eth_withdrawals"``, ``"block_productions"``, ``"monerium"``, ``"gnosis_pay"``

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": true,
         "message": ""
      }

   :resjson bool result: A boolean for success or failure
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Events were queried successfully
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 403: Logged in user does not have premium and requested a query type that is only available to premium users.
   :statuscode 409: Module for the given events is not active.
   :statuscode 424: A required external service API key, such as beaconcha.in, is missing.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as beaconchain could not be reached or returned an unexpected response.

Querying exchange history events
============================================

.. http:post:: /api/(version)/history/events/query/exchange

   Doing a POST on this endpoint will query latest events for the given exchange and save them in the DB

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/query/exchange HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": true,
          "identifier": "0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f"
      }


   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :reqjson string identifier: The connection to query. Exactly one of ``identifier`` and ``location`` is required.
   :reqjson string location: The exchange location to query every connection of.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": true,
         "message": ""
      }

   :resjson bool result: A boolean for success or failure
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Events were queried successfully
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 409: Module for the given events is not active or no market pairs are selected (when querying Binance).
   :statuscode 500: Internal rotki error.
   :statuscode 502: The exchange api could not be reached or returned an unexpected response.

Re-querying exchange history events in a range
==============================================

.. http:post:: /api/(version)/history/events/query/exchange/range

   Re-queries history events for a specific exchange between ``start_ts`` and ``end_ts`` and stores only new events.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/query/exchange/range HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": false,
          "identifier": "0b6f5c1e-3f2a-4a4e-8d1c-5e7a9b2c4d6f",
          "from_timestamp": 0,
          "to_timestamp": 1700000000
      }

   :reqjson bool async_query: Optional. Boolean denoting whether this is an asynchronous query or not (defaults to ``false``)
   :reqjson string identifier: The identifier of the exchange connection to query
   :reqjson int start_ts: Start timestamp for the re-query (seconds since epoch)
   :reqjson int end_ts: End timestamp for the re-query (seconds since epoch)

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": {
             "queried_events": 2,
             "stored_events": 2,
             "skipped_events": 0,
             "actual_end_ts": 1700000000
         },
         "message": ""
      }

   :resjson int result.queried_events: Number of events returned by the exchange
   :resjson int result.stored_events: Number of new events stored in the database
   :resjson int result.skipped_events: Number of events skipped because they already exist
   :resjson int result.actual_end_ts: Last timestamp successfully processed
   :resjson str message: Error message if any errors occurred
   :statuscode 200: Re-query completed successfully
   :statuscode 400: Provided JSON is malformed
   :statuscode 401: No user is currently logged in
   :statuscode 409: Exchange entry is missing or the provided range is invalid

Match exchange asset movements with onchain events
==================================================

.. http:put:: /api/(version)/history/events/match/asset_movements

   Matches exchange asset movement events with corresponding events, resolves an asset movement as moving to/from an untracked address, or mark the asset movement as having no corresponding event. Resolving as external turns a withdrawal into a payment (spend/payment) and a deposit into income (receive/payment), so the whole amount is accounted instead of only the movement's fee. The event stops being an asset movement and becomes a plain history event keeping its identifier, group and location, and the original direction is recorded in the event extra data. The group's fee is rewritten alongside it as a plain spend/fee, so the group does not end up half asset movement and half history event; both rules carry the same treatment, so the fee is accounted as before. Unlinking restores the original asset movement and its fee.

   .. note::
      This endpoint is only available for premium users

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/history/events/match/asset_movements HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "asset_movement": 123,
          "matched_events": [124]
      }

   :reqjson int asset_movement: DB identifier of the asset movement to match
   :reqjson list[int][optional] matched_events: List of DB identifiers of events to match with the asset movement. The asset movement is marked as having no match if this parameter is omitted or an empty list.
   :reqjson bool[optional] external: When true (and matched_events is empty) the asset movement is resolved as moving to/from an untracked address: a withdrawal becomes a payment (spend/payment) and a deposit becomes income (receive/payment), and the group's fee becomes a plain spend/fee. False by default.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: A boolean for success or failure
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Events matched successfully
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error

.. http:get:: /api/(version)/history/events/match/asset_movements

   Get a list of unmatched asset movements group identifiers.
   This endpoint does not require premium.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/events/match/asset_movements?only_ignored=false HTTP/1.1
      Host: localhost:5042

   :reqquery bool[optional] only_ignored: Flag indicating whether to return a list of the ignored asset movements, or the list of all movements that have not been matched or ignored yet.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              "ef2fcd9d69e358f184e5aae29f74b39e7613a13eaaae00717bde70a165cfd69f",
              "b4e1c0d8439c1abc501c2198f7ed86f3047d23caf7b49df6dbaa3d9b1753a934"
          ],
          "message": ""
      }

   :resjson list result: A list of group identifiers for the unmatched asset movements.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: List of group identifiers returned successfully
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in or failure
   :statuscode 500: Internal rotki error

.. http:post:: /api/(version)/history/events/match/asset_movements

   Find possible matching events for an unmatched asset movement.

   .. note::
      This endpoint is only available for premium users

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/match/asset_movements HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "asset_movement": "ef2fcd9d69e358f184e5aae29f74b39e7613a13eaaae00717bde70a165cfd69f",
          "time_range": 7200,
          "only_expected_assets": true,
          "tolerance": "0.002"
      }

   :reqjson string asset_movement: Group identifier of the asset movement to find matches for.
   :reqjson int time_range: Time range in seconds to search for matches.
   :reqjson bool[optional] only_expected_assets: Flag indicating whether to limit the possible matches to only events with assets in the same collection as the asset movement's asset. True by default.
   :reqjson string tolerance: The tolerance value used when matching asset movement amounts. Must be a positive decimal number.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "close_matches": [3, 4],
              "other_events": [2, 5]
          },
          "message": ""
      }

   :resjson list close_matches: List of event identifiers that closely match the asset movement criteria.
   :resjson list other_events: List of other event identifiers within the time range.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Possible matches returned successfully
   :statuscode 400: Provided JSON is in some way malformed or asset movement not found
   :statuscode 401: No user is logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: Failure
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/history/events/match/asset_movements

   Unlinks matched asset movements, or resets the asset movement to being simply unmatched if the asset movement is marked as having no corresponding event.

   .. note::
      This endpoint is only available for premium users

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/history/events/match/asset_movements HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "identifier": 123
      }

   :reqjson int identifier: DB identifier of an asset movement or an event matched with an asset movement to unlink.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: A boolean for success or failure
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Events unlinked successfully
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: Failure.
   :statuscode 500: Internal rotki error

Match the two legs of cross-chain bridge transfers
==================================================

.. http:put:: /api/(version)/history/events/match/bridges

   Matches a source chain bridge deposit event with its destination chain event(s), resolves a bridge leg as involving an external (untracked) counterpart, creates a synthetic counterpart event for it, or marks it as having no match. Resolving as external turns a deposit into a bridge spend (spend/bridge, a payment to an untracked address) and a withdrawal into a bridge receive (receive/bridge, income from an untracked source), so the events stay recognizable and filterable as bridging events while accounted as plain outgoing/incoming transfers. The original bridge leg and its direction are recorded in the event extra data. Unlinking restores the original event. Creating a counterpart manufactures the missing mirror leg on the other chain from the leg's own bridge data — for counterparts that can never be pulled, e.g. a chain whose API shut down — marks it with the ``synthetic`` state and links the two like a normal match. Unlinking such a pair deletes the synthetic event instead of restoring it.

   .. note::
      This endpoint is only available for premium users

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/history/events/match/bridges HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "bridge_event": 123,
          "matched_events": [124]
      }

   :reqjson int bridge_event: DB identifier of the bridge deposit event to match
   :reqjson list[int][optional] matched_events: List of DB identifiers of destination chain events to match with the deposit. When omitted or empty the deposit is marked as having no match.
   :reqjson bool[optional] external: When true (and matched_events is empty) the bridge leg is resolved as involving an external (untracked) counterpart: a deposit becomes a bridge spend (spend/bridge) accounted as a payment and a withdrawal becomes a bridge receive (receive/bridge) accounted as income. False by default. Cannot be combined with create_counterpart.
   :reqjson bool[optional] create_counterpart: When true (and matched_events is empty) a synthetic counterpart event mirroring the bridge leg is created on the other chain and linked to it. The counterpart chain is derived from the leg's bridge extra data, so the call fails if that data has no usable chain. False by default. Cannot be combined with external.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: A boolean for success or failure
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Events matched successfully
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error

.. http:get:: /api/(version)/history/events/match/bridges

   Get a list of unmatched bridge legs as event identifier / group identifier pairs. Contains both source chain
   deposits awaiting their destination leg and destination chain withdrawals whose source
   leg is unknown. Legs are reported individually since a single transaction group can carry
   several bridge legs that are matched or ignored independently. This endpoint does not require premium.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/events/match/bridges?only_ignored=false HTTP/1.1
      Host: localhost:5042

   :reqquery bool[optional] only_ignored: Flag indicating whether to return a list of the ignored bridge legs, or the list of all bridge legs that have not been matched or ignored yet.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {"identifier": 123, "group_identifier": "10x0a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8"},
              {"identifier": 456, "group_identifier": "421610x9f8e7d6c5b4a30219f8e7d6c5b4a30219f8e7d6c5b4a30219f8e7d6c5b4a3021"}
          ],
          "message": ""
      }

   :resjson list result: A list of entries, one per unmatched bridge leg, each holding the leg event's DB identifier and its group identifier.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: List of group identifiers returned successfully
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 409: No user is logged in or failure
   :statuscode 500: Internal rotki error

.. http:post:: /api/(version)/history/events/match/bridges

   Find possible destination chain matches for an unmatched bridge deposit.

   .. note::
      This endpoint is only available for premium users

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/match/bridges HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "bridge_event": 123,
          "time_range": 7200,
          "only_expected_assets": true,
          "tolerance": "0.01"
      }

   :reqjson int bridge_event: DB identifier of the bridge leg (deposit or withdrawal) to find matches for.
   :reqjson int time_range: Time range in seconds to search for matches.
   :reqjson bool[optional] only_expected_assets: Flag indicating whether to limit the possible matches to only events with assets in the same collection as the deposit's asset. True by default.
   :reqjson string tolerance: The tolerance value used when matching amounts. Must be a positive decimal number.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "close_matches": [3, 4],
              "other_events": [2, 5]
          },
          "message": ""
      }

   :resjson list close_matches: List of event identifiers that closely match the bridge deposit criteria (destination chain bridge withdrawals or plausible plain receives).
   :resjson list other_events: List of other event identifiers within the time range.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Possible matches returned successfully
   :statuscode 400: Provided JSON is in some way malformed or bridge deposit not found
   :statuscode 401: No user is logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: Failure
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/history/events/match/bridges

   Unlinks a matched bridge transfer restoring both legs to their pre-match state, or clears a no-match/external-payment resolution.

   .. note::
      This endpoint is only available for premium users

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/history/events/match/bridges HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "identifier": 123
      }

   :reqjson int identifier: DB identifier of either side of a matched bridge transfer, or of a bridge event marked as ignored/external.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: A boolean for success or failure
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Events unlinked successfully
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in
   :statuscode 403: Logged in user does not have premium.
   :statuscode 409: Failure.
   :statuscode 500: Internal rotki error

Customized history event duplicates
===================================

.. http:get:: /api/(version)/history/events/duplicates/customized

   Get group identifiers for customized event duplicate candidates.

   Supports async execution via the `async_query` query parameter.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/events/duplicates/customized?async_query=false HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "auto_fix_group_ids": [
                  "0x7f9b1d9b3d6c80b6f699a25f3e91c408155cbff965d0f3a0df4d3a4f8f4b73c7"
              ],
              "manual_review_group_ids": [
                  "0xa8e4c2f6b79a1b9d6288a763dc6243cbce1e2c35c8b65ec79a9d35a1f4ec6a20"
              ],
              "ignored_group_ids": [
                  "0xc3d7e1a5b2f84096dab8e3c7f1a294d5e6b83c71f9a0d2e4b5c6d7e8f9a0b1c2"
              ]
          },
          "message": ""
      }

   :reqquery bool[optional] async_query: Whether to execute as an async task.
   :resjson list result.auto_fix_group_ids: Group identifiers where a customized EVM/Solana event has a non-customized duplicate that only differs by sequence index.
   :resjson list result.manual_review_group_ids: Group identifiers where customized and non-customized EVM/Solana events share asset and direction but are not exact matches.
   :resjson list result.ignored_group_ids: Group identifiers that have been marked as ignored false positives.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Group identifiers returned successfully
   :statuscode 401: No user is currently logged in
   :statuscode 500: Internal rotki error

.. http:post:: /api/(version)/history/events/duplicates/customized

   Remove non-customized duplicates from auto-fixable groups and return updated groups.
   If any pair in a group requires manual review, all events in that group are preserved,
   even when the request explicitly includes its group identifier.
   Supports async execution via the `async_query` query parameter.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/duplicates/customized?async_query=false HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "group_identifiers": [
              "0x7f9b1d9b3d6c80b6f699a25f3e91c408155cbff965d0f3a0df4d3a4f8f4b73c7"
          ]
      }

   :reqquery bool[optional] async_query: Whether to execute as an async task.
   :reqjson list[optional] group_identifiers: Optional list of group identifiers to auto-fix. If omitted, all auto-fixable groups are processed.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "removed_event_identifiers": [123, 124],
              "auto_fix_group_ids": [],
              "manual_review_group_ids": [
                  "0xa8e4c2f6b79a1b9d6288a763dc6243cbce1e2c35c8b65ec79a9d35a1f4ec6a20"
              ]
          },
          "message": ""
      }

   :resjson list result.removed_event_identifiers: Event identifiers removed by the auto-fix operation.
   :resjson list result.auto_fix_group_ids: Remaining auto-fixable group identifiers after removal.
   :resjson list result.manual_review_group_ids: Remaining manual review group identifiers after removal.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Auto-fix operation completed successfully
   :statuscode 401: No user is currently logged in
   :statuscode 409: Auto-fix failed due to a deletion constraint
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/history/events/duplicates/customized

   Mark the given group identifiers as ignored false positives. Returns the current list of all ignored group identifiers.

   Supports async execution via the `async_query` query parameter.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/history/events/duplicates/customized HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "group_identifiers": [
              "0x7f9b1d9b3d6c80b6f699a25f3e91c408155cbff965d0f3a0df4d3a4f8f4b73c7"
          ]
      }

   :reqquery bool[optional] async_query: Whether to execute as an async task.
   :reqjson list group_identifiers: List of group identifiers to mark as ignored false positives. Must contain at least one entry.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              "0x7f9b1d9b3d6c80b6f699a25f3e91c408155cbff965d0f3a0df4d3a4f8f4b73c7"
          ],
          "message": ""
      }

   :resjson list result: All currently ignored group identifiers.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Groups ignored successfully
   :statuscode 400: Provided group identifiers are already ignored
   :statuscode 401: No user is currently logged in
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/history/events/duplicates/customized

   Remove the ignored false positive markers for the given group identifiers. Returns the current list of all ignored group identifiers.

   Supports async execution via the `async_query` query parameter.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/history/events/duplicates/customized HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "group_identifiers": [
              "0x7f9b1d9b3d6c80b6f699a25f3e91c408155cbff965d0f3a0df4d3a4f8f4b73c7"
          ]
      }

   :reqquery bool[optional] async_query: Whether to execute as an async task.
   :reqjson list group_identifiers: List of group identifiers to un-ignore. Must contain at least one entry.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [],
          "message": ""
      }

   :resjson list result: All currently ignored group identifiers after removal.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Groups un-ignored successfully
   :statuscode 400: Provided group identifiers are not currently ignored
   :statuscode 401: No user is currently logged in
   :statuscode 500: Internal rotki error

Querying messages to show to the user
=====================================

.. http:get:: /api/(version)/messages

   Doing a GET on the messages endpoint pops and returns every message the backend held because no websocket client received it: the send failed, no client was connected, or the client disconnected before receiving it. A client should read it whenever it connects and while it is disconnected.

   How a message is held depends on its type. Progress and status messages are dropped, since they only mean something to a connected client. A message that reports something that happened once, such as ``new_token_detected``, is held in order. A message that reports a state, such as ``premium_status_update`` or ``refresh_balances`` for one chain, is held only in its latest form. A failure that tends to repeat, such as ``oracle_penalized`` or a ``user_message``, is held once per distinct message, with a count of how many times it was sent. User messages are held apart from the other repeating failures, since their text varies, except for rejected credentials (``key`` ``auth``), which are held like a state. Each of these four stores is bounded (500 events, 200 states, 200 repeating failures and 200 user messages) and drops its oldest entry when full.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/messages HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "messages": [
                  {
                      "type": "user_message",
                      "data": {
                          "verbosity": "error",
                          "value": "Failed to deserialize a kucoin balance. Ignoring it.",
                          "key": "bad_data",
                          "subject": "kucoin",
                          "fields": {"record": "balance", "error": "Missing key: amount"},
                          "group": ["error", "bad_data", "kucoin", "balance"]
                      },
                      "count": 3,
                      "last_sent": 1790773550
                  },
                  {"type": "balance_snapshot_error", "data": {"location": "kraken", "error": "Could not reach kraken"}, "count": 1, "last_sent": 1790773560},
                  {
                      "type": "user_message",
                      "data": {"verbosity": "warning", "value": "Tag foo with invalid color code found in the DB. Skipping tag", "key": "local_db", "subject": null, "fields": {"entry": "tag"}, "group": ["warning", "local_db", null, "tag"]},
                      "count": 1,
                      "last_sent": 1790773570
                  }
              ],
              "dropped": 0
          },
          "message": ""
      }

   :resjson list[object] messages: The held messages, ordered by when each was last sent. Each entry is a message in the same ``{"type": ..., "data": ...}`` shape the websocket sends, plus ``count``, how many times it was sent while held, and ``last_sent``, the timestamp in seconds of the last time it was sent.
   :resjson int dropped: How many messages were dropped to keep the stores within their bounds since the last read. Each dropped message is written to the backend log.

   A ``user_message`` message carries ``verbosity`` (``"error"`` or ``"warning"``) and ``value``, the rendered text. It also carries ``key`` (why it happened, e.g. ``"bad_data"``, ``"network"``) and ``fields`` (the data specific to that key), which every message has, and ``subject`` (the location it happened to, e.g. ``"kucoin"``), which is ``null`` for a message about no single location. ``group`` is its identity: repeats with the same ``group`` are held as one entry with a ``count`` and the newest ``value``. See the ``user_message`` websocket message for what each key groups by.

   :statuscode 200: Messages popped and read successfully.
   :statuscode 500: Internal rotki error.

Querying complete action history
================================

.. http:get:: /api/(version)/history

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also accepts parameters as query arguments.

   Doing a GET on the history endpoint will trigger a query and processing of the history of all actions (trades, deposits, withdrawals, loans, eth transactions) within a specific time range. Passing them as a query arguments here would be given as: ``?async_query=true&from_timestamp=1514764800&to_timestamp=1572080165``. Will return the id of the generated report to query.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1514764800, "to_timestamp": 1572080165, "async_query": true}

   :reqjson int from_timestamp: The timestamp after which to return action history. If not given zero is considered as the start.
   :reqjson int to_timestamp: The timestamp until which to return action history. If not given all balances until now are returned.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :param int from_timestamp: The timestamp after which to return action history. If not given zero is considered as the start.
   :param int to_timestamp: The timestamp until which to return action history. If not given all balances until now are returned.
   :param bool async_query: Boolean denoting whether this is an asynchronous query or not


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": 15,
          "message": ""
      }

   :resjson int result: The id of the generated report to later query

   :statuscode 200: History processed and returned successfully
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Fatal accounting error while processing the report. Another report is already being generated.
   :statuscode 500: Internal rotki error.


Export PnL report debug data
============================

.. http:post:: /api/(version)/history/debug

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a POST on the PnL report debug endpoint will trigger a query and export of the history of all actions (trades, deposits, withdrawals, loans, eth transactions) within a specific time range alongside the user settings and ignored events identifiers.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/debug HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
            "from_timestamp": 1514764800,
            "to_timestamp": 1572080165,
            "async_query": false
        }

   :reqjson int from_timestamp: The timestamp after which to return action history. If not given zero is considered as the start.
   :reqjson int to_timestamp: The timestamp until which to return action history. If not given all balances until now are returned.
   :reqjson path directory_path: Optional. The directory the PnL debug data should be written to.
   :reqjson bool async_query: Optional boolean denoting whether this is an asynchronous query or not. Defaults to false.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
            "events": [
                {
                "identifier": 12,
                "group_identifier": "0xb626d9d9e3a5b9ecbe0c2194cf96ab7561063c6d31e0e6799d56a589b8094609",
                "sequence_index": 0,
                "timestamp": 1651258550,
                "location": "blockchain",
                "asset": "ETH",
                "amount": "3.55448345",
                "event_type": "receive",
                "accounting_event_type": "history base entry",
                "event_subtype": null,
                "location_label": "0x19e4057A38a730be37c4DA690b103267AAE1d75d",
                "notes": "Receive 3.55448345 ETH 0xaBEA9132b05A70803a4E85094fD0e1800777fBEF -> 0x19e4057A38a730be37c4DA690b103267AAE1d75d",
                "counterparty": "0xaBEA9132b05A70803a4E85094fD0e1800777fBEF"
                },
                {
                "identifier": 8,
                "group_identifier": "0xa9905f5eaa664a53e6513f7ba2147dcebc3e54d4062df9df1925116b6a220014",
                "sequence_index": 0,
                "timestamp": 1651259834,
                "location": "blockchain",
                "accounting_event_type": "history base entry",
                "asset": "ETH",
                "amount": "0.009",
                "event_type": "spend",
                "event_subtype": "fee",
                "location_label": "0x19e4057A38a730be37c4DA690b103267AAE1d75d",
                "notes": "Burn 0.001367993179812 ETH for gas",
                "counterparty": "gas"
                }
            ],
            "settings": {
                "have_premium": false,
                "version": 32,
                "last_write_ts": 1654528773,
                "premium_should_sync": false,
                "include_crypto2crypto": true,
                "last_data_upload_ts": 0,
                "ui_floating_precision": 2,
                "taxfree_after_period": 31536000,
                "balance_save_frequency": 24,
                "include_gas_costs": true,
                "ksm_rpc_endpoint": "http://localhost:9933",
                "dot_rpc_endpoint": "",
                "main_currency": "USD",
                "date_display_format": "%d/%m/%Y %H:%M:%S %Z",
                "last_balance_save": 0,
                "submit_usage_analytics": true,
                "active_modules": [
                    "uniswap",
                    "eth2",
                    "aave",
                    "balancer",
                    "yearn_vaults_v2",
                    "makerdao_vaults",
                    "compound",
                    "liquity",
                    "pickle_finance",
                    "nfts",
                    "sushiswap"
                ],
                "frontend_settings": "{\"defi_setup_done\":false,\"timeframe_setting\":\"REMEMBER\",\"visible_timeframes\":[\"All\",\"1Y\",\"3M\",\"1M\",\"2W\",\"1W\"],\"last_known_timeframe\":\"2W\",\"query_period\":5,\"profit_loss_report_period\":{\"year\":\"2022\",\"quarter\":\"ALL\"},\"thousand_separator\":\",\",\"decimal_separator\":\".\",\"currency_location\":\"after\",\"refresh_period\":-1,\"explorers\":{},\"items_per_page\":10,\"amount_rounding_mode\":0,\"value_rounding_mode\":1,\"dark_mode_enabled\":false,\"light_theme\":{\"primary\":\"#7e4a3b\",\"accent\":\"#e45325\",\"graph\":\"#96DFD2\"},\"dark_theme\":{\"primary\":\"#ff5722\",\"accent\":\"#ff8a50\",\"graph\":\"#E96930\"},\"graph_zero_based\":false,\"nfts_in_net_value\":true,\"dashboard_tables_visible_columns\":{\"ASSETS\":[\"percentage_of_total_net_value\"],\"LIABILITIES\":[\"percentage_of_total_net_value\"],\"NFT\":[\"percentage_of_total_net_value\"]},\"date_input_format\":\"%d/%m/%Y %H:%M:%S\",\"version_update_check_frequency\":24,\"enable_ens\":true}",
                "btc_derivation_gap_limit": 20,
                "calculate_past_cost_basis": true,
                "display_date_in_localtime": true,
                "current_price_oracles": [
                    "coingecko",
                    "cryptocompare",
                    "uniswapv2",
                    "uniswapv3"
                ],
                "historical_price_oracles": ["cryptocompare", "coingecko", "uniswapv3", "defillama", "alchemy"],
                "pnl_csv_with_formulas": true,
                "pnl_csv_have_summary": false,
                "ssf_graph_multiplier": 0,
                "last_data_migration": 3,
                "non_syncing_exchanges": [],
                "evmchains_to_skip_detection": []
            },
            "ignored_events_ids": ["0xfoo", "0xboo"],
            "pnl_settings": {
                "from_timestamp": 0,
                "to_timestamp": 1656608820
            }
            },
          "message": ""
      }

   :resjson object result: This returns the requested Pnl debug data. ``"events"`` represent the history events created within specified timestamps. ``"settings"`` represent the user settings at the point when the pnl debug was exported. ``"ignored_events_ids"`` represent action identifiers ignored by the user.

   :statuscode 200: Debugging history data returned successfully
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 409: No user is currently logged in. Error occurred when creating history events for pnl debug data. A PnL report is already being generated. The export file could not be written or replaced in the given directory.
   :statuscode 500: Internal rotki error.


Import PnL report debug data
============================

.. http:put:: /api/(version)/history/debug
.. http:patch:: /api/(version)/history/debug

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a PUT on the PnL report debug endpoint with a path to the debug PnL json file will import the history events, settings and ignored action identifiers.
   Doing a PATCH on the PnL report debug endpoint with the debug PnL json file will import the history events, settings and ignored action identifiers uploaded as multipart/form-data.
   Both methods preserve the receiving profile's ``annual_close_enabled`` preference.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/history/debug HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
            "filepath": "/home/user/Documents/pnl_debug.json",
            "async_query": true
        }

   :reqjson str file: The path to the exported debug PnL JSON file.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure of the query.

   :statuscode 200: Import of debug history data successfully
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 409: No user is currently logged in. Import history data does not contain required keys. Import history data contains some invalid data types. Error importing history debug data. A PnL report is already being generated.
   :statuscode 500: Internal rotki error.


Export Accounting rules
============================

.. http:post:: /api/(version)/accounting/rules/export

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a POST on the Export Accounting rules endpoint will trigger an export of all the accounting rules from the DB into a file on the given ``directory_path``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/accounting/rules/export HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"directory_path": "/home/user/Documents"}

   :reqjson string directory_path: The directory in which to write the exported JSON file

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure of the export. If ``directory_path`` is not present, it will return the JSON data directly.
   :statuscode 200: File was exported successfully
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 409: No user is currently logged in. No permissions to write in the given directory. Check error message.
   :statuscode 500: Internal rotki error.


Import Accounting rules
============================

.. http:put:: /api/(version)/accounting/rules/import
.. http:patch:: /api/(version)/accounting/rules/import

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a PUT on the Import Accounting rules endpoint with a path to the exported accounting rules json file will import the accounting rules from it.
   Doing a PATCH on the Import Accounting rules endpoint with the exported accounting rules json as multipart/form-data will import the accounting rules from it.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/accounting/rules/import HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

       {
            "filepath": "/home/user/Documents/accounting_rules.json",
            "async_query": false
        }

   :reqjson str file: The path to the exported accounting rules JSON file.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure of the import

   :statuscode 200: Import of accounting rules successfully
   :statuscode 400: Provided JSON is in some way malformed. Import JSON contains some invalid data types.
   :statuscode 409: No user is currently logged in. JSON does not contain required keys. Error importing accounting rules. Check error message.
   :statuscode 500: Internal rotki error.


Get missing acquisitions and prices
====================================

.. http:get:: /api/(version)/history/actionable_items

   .. note::
      This endpoint should be called after getting a PnL report data.

   Doing a GET on the this endpoint will return all missing acquisitions and missing prices encountered during generation of the last PnL report.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/actionable_items HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
            "report_id": 42,
            "missing_acquisitions": [
              {
                "asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
                "time": 1428994442,
                "found_amount": "0",
                "missing_amount": "0.1",
                "originating_event_id": 424242
              },
              {
                "asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
                "time": 1439048640,
                "found_amount": "0",
                "missing_amount": "14.36963",
                "originating_event_id": 424243
              },
              {
                "asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
                "time": 1439994442,
                "found_amount": "0",
                "missing_amount": "0.0035000000",
                "originating_event_id": 424244
              },
              {
                "asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
                "time": 1439994442,
                "found_amount": "0",
                "missing_amount": "1.7500",
                "originating_event_id": 424245
              }
            ],
          "missing_prices": [
            {
              "from_asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
              "to_asset": "AVAX",
              "time": 1439994442,
              "rate_limited": false
            },
            {
              "from_asset": "eip155:1/erc20:0x89d24A6b4CcB1B6fAA2625fE562bDD9a23260359",
              "to_asset": "USD",
              "time": 1439995442,
              "rate_limited": true
            }
          ],
          "events_skipped_no_rule": 5
        },
        "message": ""
      }

   :resjson object result: An object with missing acquisitions and prices data.
   :resjson int report_id: [Optional -- missing if no report was ran]. The id of the PnL report for which the actionable items were generated.
   :resjson list missing_prices: A list that contains entries of missing prices found during PnL reporting.
   :resjsonarr str from_asset: The asset whose price is missing.
   :resjsonarr str to_asset: The asset in which we want the price of from_asset.
   :resjsonarr int time: The timestamp for which the price is missing.
   :resjsonarr bool rate_limited: True if we couldn't get the price and any of the oracles got rate limited.
   :resjson list missing_acquisitions: A list that contains entries of missing acquisitions found during PnL reporting.
   :resjsonarr str asset: The asset that is involved in the event.
   :resjsonarr int time: The timestamp this event took place in.
   :resjsonarr str found_amount: The matching amount found from an acquisition event for a spend.
   :resjsonarr str missing_amount: The corresponding acquisition amount we can't find for a particular spend.
   :resjsonarr int originating_event_id: The identifier of the history event of the spend.
   :resjson int events_skipped_no_rule: The number of events that were skipped because no accounting rule applies to them.

   :statuscode 200: Data were queried successfully.
   :statuscode 409: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Querying history progress status
=================================

.. http:get:: /api/(version)/history/status


   Doing a GET on the history's query current status will return information about the progress of the current historical query process.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/status HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "processing_state": "Querying kraken exchange history",
              "total_progress": "50%"
          },
          "message": ""
      }

   :resjson str processing_state: The name of the task that is currently being executed for the history query and profit/loss report.
   :resjson str total_progress: A percentage showing the total progress of the profit/loss report.

   When no report is being generated, ``processing_state`` is an empty string and ``total_progress`` is ``"0"``.

   :statuscode 200: Data were queried successfully.
   :statuscode 409: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Query saved PnL Reports
=================================

.. http:get:: /api/(version)/reports
.. http:get:: /api/(version)/reports/(report_id)


   Doing a GET on the PnL reports endpoint with an optional report id will return information for that report or for all reports. Free users can only query up to 20 saved reports.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/reports/4 HTTP/1.1
      Host: localhost:5042

   :reqjson int report_id: An optional id to limit the query to that specific report.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result":{
          "entries":[
            {
              "identifier":2,
              "timestamp":1637931305,
              "start_ts":15,
              "end_ts":1637928988,
              "first_processed_timestamp":null,
              "last_processed_timestamp": 1602042717,
              "settings": {
                  "profit_currency": "USD",
                  "taxfree_after_period": 365,
                  "include_crypto2crypto": true,
                  "calculate_past_cost_basis": true,
                  "include_gas_costs": true,
                  "cost_basis_method": "lifo",
                  "eth_staking_taxable_after_withdrawal_enabled": true
              },
              "overview": {
                  "trade": {"free": "0", "taxable": "60.1"},
                  "transaction event": {"free": "0", "taxable": "40.442"},
                  "fee": {"free": "10", "taxable": "55.5"}
              }
            },
            {
              "identifier":3,
              "timestamp":1637931305,
              "start_ts":0,
              "end_ts":1637928988,
              "first_processed_timestamp":null,
              "last_processed_timestamp": 1602042717,
              "settings": {
                  "profit_currency": "USD",
                  "taxfree_after_period": 365,
                  "include_crypto2crypto": true,
                  "calculate_past_cost_basis": true,
                  "include_gas_costs": true,
                  "cost_basis_method": "fifo",
                  "eth_staking_taxable_after_withdrawal_enabled": false
              },
              "overview": {
                  "trade": {"free": "0", "taxable": "60.1"},
                  "fee": {"free": "10", "taxable": "55.5"}
              }
            },
            {
              "identifier":4,
              "timestamp":1647931305,
              "start_ts":0,
              "end_ts":1637928988,
              "first_processed_timestamp":null,
              "last_processed_timestamp": 1602042717,
              "settings": {
                  "profit_currency": "USD",
                  "taxfree_after_period": 365,
                  "include_crypto2crypto": true,
                  "calculate_past_cost_basis": true,
                  "include_gas_costs": true,
                  "cost_basis_method": "fifo",
                  "eth_staking_taxable_after_withdrawal_enabled": false
              },
              "overview": {
                  "asset movement": {"free": "0", "taxable": "5"},
                  "fee": {"free": "10", "taxable": "55.5"}
              }
            }
          ],
          "entries_found":3,
          "entries_limit":20
        },
        "message":""
      }

   :resjson int identifier: The identifier of the PnL report
   :resjson int start_ts: The end unix timestamp of the PnL report
   :resjson int end_ts: The end unix timestamp of the PnL report
   :resjson int first_processed_timestamp: The timestamp of the first even we processed in the PnL report or 0 for empty report.

   :resjson object overview: The overview contains an entry for totals per event type. Each entry contains pnl breakdown (free/taxable for now).
   :resjson int last_processed_timestamp: The timestamp of the last processed action. This helps us figure out when was the last action the backend processed and if it was before the start of the PnL period to warn the user WHY the PnL is empty.
   :resjson int processed_actions: The number of actions processed by the PnL report. This is not the same as the events shown within the report as some of them may be before the time period of the report started. This may be smaller than "total_actions".
   :resjson int total_actions: The total number of actions to be processed  by the PnL report. This is not the same as the events shown within the report as some of them they may be before or after the time period of the report.
   :resjson int entries_found: The number of reports found if called without a specific report id.
   :resjson int entries_limit: -1 if there is no limit (premium). Otherwise the limit of saved reports to inspect is 20.

   **Settings**
   This object contains an entry per PnL report setting.
   :resjson str profit_currency: The identifier of the asset used as profit currency in the PnL report.
   :resjson integer taxfree_after_period: An optional integer for the value of taxfree_after_period setting. Can be either null or an integer.
   :resjson bool include_crypto2crypto: The value of the setting used in the PnL report.
   :resjson bool calculate_past_cost_basis: The value of the setting used in the PnL report.
   :resjson bool include_gas_costs: The value of the setting used in the PnL report.
   :resjson str cost_basis_method: The method for cost basis calculation. Either fifo or lifo.
   :resjson bool eth_staking_taxable_after_withdrawal_enabled: A boolean indicating whether the staking of ETH is taxable only after the merge and withdrawals are enabled (true) or (false) if each eth staking event is considered taxable at the point of receiving if you can't yet withdraw.
   :statuscode 200: Data were queried successfully.
   :statuscode 409: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Get saved events of a PnL Report
====================================

.. http:post:: /api/(version)/reports/(report_id)/data


   Doing a POST on the PnL reports data endpoint with a specific report id and optional pagination and timestamp filtering will query the events of the given report.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/reports/4/data HTTP/1.1
      Host: localhost:5042

   :reqjson int report_id: Optional. The id of the report to query as a view arg.
   :reqjson int limit: Optional. This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson str from_timestamp: Optional. A filter for the from_timestamp of the range of events to query.
   :reqjson str to_timestamp: Optional. A filter for the to_timestamp of the range of events to query.
   :reqjson list[string][optional] order_by_attributes: Optional. Default is ["timestamp"]. The list of the attributes to order results by. The attributes accepted for sorting are: asset, pnl_free, pnl_taxable and timestamp.
   :reqjson list[bool][optional] ascending: Optional. Default is [false]. The order in which to return results depending on the order by attribute.
   :reqjson str event_type: Optional. Not used yet. In the future will be a filter for the type of event to query.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
            "entries": [{
                "asset": "BTC",
                "cost_basis": {
                    "is_complete": true,
                    "matched_acquisitions": [
                        {
                            "amount": "0.001",
                            "event": {
                                "full_amount": "1",
                                "index": 11,
                                "rate": "100.1",
                                "timestamp": 1458994442
                            },
                            "taxable": false}
                     ]},
                "free_amount": "1E-11",
                "location": "bitmex",
                "notes": "bitmex withdrawal",
                "pnl_free": "-1.0010E-9",
                "pnl_taxable": "0.00",
                "price": "9367.55",
                "taxable_amount": "0",
                "timestamp": 1566572401,
                "type": "asset movement"
            }, {
                "asset": "XMR",
                "cost_basis": null,
                "free_amount": "0",
                "location": "poloniex",
                "notes": "Buy XMR(Monero) with ETH(Ethereum).Amount in",
                "pnl_free": "0",
                "pnl_taxable": "0",
                "price": "12.47924607060",
                "taxable_amount": "1.40308443",
                "timestamp": 1539713238,
                "type": "trade"
        }],
        "entries_found": 2,
        "entries_total": 10,
        "entries_limit": 2
       },
       "message": ""
      }

   :resjson str asset: The asset that is involved in the event.
   :resjson object cost_basis: Can be null. An object describing the cost basis of the event if it's a spend event. Contains a boolean attribute ``"is_complete"`` to denoting if we have complete cost basis information for the spent asset or not. If not then this means that rotki does not know enough to properly calculate cost basis. The other attribute is ``"matched_acquisitions"`` a list of matched acquisition events from which the cost basis is calculated. Each event has an ``"amount"`` attribute denoting how much of the acquisition event this entry uses. A ``"taxable"`` attribute denoting if this acquisition concerns taxable or tax-free spend. Then there is also an event which shows the full event. It's attributes show the full amount bought, when, at what rate and the index of the event in the PnL report.
   :resjson str free_amount: The amount of the event that counts as tax free.
   :resjson str taxable_amount: The amount of the event that counts as taxable.
   :resjson str location: The location this event took place in.
   :resjson str notes: A description of the event.
   :resjson str pnl_free: The non-taxable profit/loss caused by this event.
   :resjson str pnl_taxable: The taxable profit/loss caused by this event.
   :resjson str price: The price in profit_currency for asset used
   :resjson str taxable_amount: The amount of the event that counts as taxable.
   :resjson int timestamp: The timestamp this event took place in.
   :resjson str type: The type of event. Can be any of the possible accounting event types.
   :resjson str group_id: Optional. Can be missing. An id signifying events that should be grouped together in the frontend. If missing no grouping needs to happen.
   :resjson int entries_found: The number of entries matching the requested report id and any supplied filters. Additionally, for free users this is limited by FREE_PNL_EVENTS_LIMIT.
   :resjson int entries_total: The total number of entries in the database, ignoring any filters or pagination.
   :resjson int entries_limit: The limit of entries that can be returned.

   :statuscode 200: Report event data was successfully queried.
   :statuscode 400: Report id does not exist.
   :statuscode 409: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Export PnL report CSV
======================

.. http:get:: /api/(version)/reports/(report_id)/export

   .. note::
      This exports the CSV for a specific saved PnL report using data from the
      transient DB, so it works after app restart.

   Doing a GET on this endpoint will export the PnL report for the given report id
   to CSV files and save them in the given directory.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/reports/4/export HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"directory_path": "/home/username/path/to/csvdir"}

   :reqjson str directory_path: The directory in which to write the exported CSV files
   :param str directory_path: The directory in which to write the exported CSV files

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure of the export
   :statuscode 200: File exported successfully
   :statuscode 409: No user is currently logged in. Report not found. No permissions to write in the given directory. Check error message.
   :statuscode 500: Internal rotki error.


Download PnL report CSV
========================

.. http:get:: /api/(version)/reports/(report_id)/download

   .. note::
      This downloads the CSV for a specific saved PnL report using data from the
      transient DB, so it works after app restart.

   Doing a GET on this endpoint will download the PnL report for the given report id
   as a zip file. If no report exists, an error is returned.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/reports/4/download HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8


Purge PnL report and all its data
====================================

.. http:delete:: /api/(version)/reports/(report_id)


   Doing a DELETE on the PnL reports endpoint with a specific report will remove the given report and all of its saved events from the DB.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/reports/4 HTTP/1.1
      Host: localhost:5042

   :reqjson int report_id: The id of the report to delete as a view arg.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Report was deleted.
   :statuscode 400: Report id does not exist.
   :statuscode 409: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Querying periodic data
======================

.. http:get:: /api/(version)/periodic


   Doing a GET on the periodic data endpoint will return data that would be usually frequently queried by an application. Check the example response to see what these data would be.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/periodic HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "last_balance_save": 1572345881,
              "connected_nodes": {
                  "eth": ["nodeX", "nodeY"],
                  "optimism": ["nodeW", "nodeZ"],
                  "polygon_pos": ["nodeA", "nodeB"]
              },
              "failed_to_connect": {
                  "eth": ["nodeZ"]
              },
              "cooling_down_nodes": {
                  "eth": ["nodeX"]
              },
              "running_tasks": [{"id": 1, "kind": "evm_transactions", "name": "Query ethereum transactions for 0x...", "started_at": 1572345800, "subject": {"chain": "eth", "address": "0x..."}}],
              "last_data_upload_ts": 0
          },
          "message": ""
      }

   :resjson int last_balance_save: The last time (unix timestamp) at which balances were saved in the database.
   :resjson int last_data_upload_ts: The last time (unix timestamp) at which a new DB was pushed to the remote as backup.
   :resjson object connected_nodes: A dictionary containing the chain and a list of connected nodes.
   :resjson object failed_to_connect [Optional]: A dictionary containing the chain and the nodes that rotki couldn't connect with. If nothing failed for a chain we don't include it in the mapping.
   :resjson object cooling_down_nodes [Optional]: A dictionary containing the chain and the nodes that are skipped for a while after failing.
   :resjson list running_tasks: The tasks currently running in the background task manager, each with its ``id``, ``kind``, ``name``, ``subject`` and the unix timestamp ``started_at`` at which it was spawned. Tasks started by an API request and upkeep tasks of kind ``other`` are not included. The fields and the same tasks are described in the ``background_task_status`` websocket message.
   :resjson object cost_basis_stalled [Optional]: Present when cost basis processing is paused waiting for an automatic retry after a transient price-oracle failure. Contains ``reason`` (``"rate_limited"`` or ``"network"``), ``since`` (the unix timestamp when the current stall began), and ``retry_at`` (the unix timestamp when the next automatic retry is scheduled).
   :resjson object premium_backup_failure [Optional]: Present when automatic premium backups keep failing while the local database has writes that no backup holds. It is only reported once this session attempted an upload, and only while automatic backup is on. A failure while it is off starts no streak, and turning it off ends one. Contains ``since`` (the unix timestamp when the streak of failures began) and ``reason``, why the latest attempt failed: ``"server_error"``, ``"authentication_failed"``, ``"local_db_corrupt"``, ``"export_failed"``, ``"backup_too_large"`` or ``"size_discrepancy"``.
   :statuscode 200: Data were queried successfully.
   :statuscode 409: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Getting blockchain account data
===============================
.. http:get:: /api/(version)/blockchains/(blockchain)/accounts

   .. note::
      Supported blockchains: ``"BTC", "BCH", "DOGE", "ETH", "KSM", "DOT", "AVAX", "OPTIMISM"``

   Doing a GET on the blockchains endpoint with a specific blockchain queries account data information for that blockchain.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/accounts HTTP/1.1
      Host: localhost:5042

   .. _blockchain_accounts_result:

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result" : [{
              "address": "0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B",
              "label": "my new metamask",
              "tags": ["public", "metamask"]
           }, {
              "address": "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b",
              "label": null,
              "tags": ["private"]
           }, {
              "address": "G7UkJAutjbQyZGRiP8z5bBSBPBJ66JbTKAkFDq3cANwENyX",
              "label": "my Kusama account",
              "tags": null
           }],
           "message": ""
      }

   :resjson list result: A list with the account data details
   :resjsonarr string address: The address, which is the unique identifier of each account. For BTC blockchain query and if the entry is an xpub then this attribute is missing.
   :resjsonarr string xpub: The extended public key. This attribute only exists for BTC blockchain query and if the entry is an xpub
   :resjsonarr string label: The label to describe the account. Can also be null.
   :resjsonarr list tags: A list of tags associated with the account. Can also be null. Should never by an empty list.

   :statuscode 200: Account data successfully queried.
   :statuscode 409: User is not logged in.
   :statuscode 500: Internal rotki error

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/BTC/accounts HTTP/1.1
      Host: localhost:5042

   .. _btc_accounts_result:

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result" : {
              "standalone": [{
                  "address": "bc1qc3qcxs025ka9l6qn0q5cyvmnpwrqw2z49qwrx5",
                  "label": null,
                  "tags": ["private"]
                  }, {
                  "address": "bc1qr4r8vryfzexvhjrx5fh5uj0s2ead8awpqspqra",
                  "label": "some label",
                  "tags": null
              }],
              "xpubs": [{
                  "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
                  "derivation_path": "m/0/0",
                  "label": "ledger xpub",
                  "tags": ["super secret", "awesome"],
                  "addresses": [{
                      "address": "1LZypJUwJJRdfdndwvDmtAjrVYaHko136r",
                      "label": "derived address",
                      "tags": ["super secret", "awesome", "derived"]
                      }, {
                      "address": "1AMrsvqsJzDq25QnaJzX5BzEvdqQ8T6MkT",
                      "label": null,
                      "tags": null
                      }]
                  }, {
                  "xpub": "zpub6quTRdxqWmerHdiWVKZdLMp9FY641F1F171gfT2RS4D1FyHnutwFSMiab58Nbsdu4fXBaFwpy5xyGnKZ8d6xn2j4r4yNmQ3Yp3yDDxQUo3q",
                  "derivation_path": null,
                  "label": "some label",
                  "tags": null,
                  "addresses": null
              }]
          },
           "message": ""
      }

   :resjson list result: An object with the account data details. Has two attributes. ``"standalone"`` for standalone addresses. That follows the same response format as above. And ``"xpub"`` for bitcoin xpubs. Below we will see the format of the xpub response.
   :resjsonarr string xpub: The extended public key string
   :resjsonarr string derivation_path: [Optional] If existing this is the derivation path from which to start deriving accounts from the xpub.
   :resjsonarr string label: [Optional] The label to describe the xpub. Can also be null.
   :resjsonarr list tags: [Optional] A list of tags associated with the account. Can also be null. Should never be an empty list.
   :resjsonarr list addresses: [Optional] A list of address objects  derived by the account. Can also be null. The attributes of each object are as seen in the previous response.

   :statuscode 200: Account data successfully queried.
   :statuscode 409: User is not logged in.
   :statuscode 500: Internal rotki error


Getting Liquity balances
========================

.. http:get:: /api/(version)/blockchains/eth/modules/liquity/balances

   Doing a GET on the liquity balances resource will return the balances that the user has in troves and the Total Collateral Ratio.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also accepts parameters as query arguments.

   .. note::
      This endpoint will provide different information if called with a premium account or not. With premium accounts information about staking is provided.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/modules/liquity/balances HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
            "balances": {
               "0x063c26fF1592688B73d8e2A18BA4C23654e2792E": {
                  "collateral": {
                     "asset": "ETH",
                     "amount": "5.3100000000000005",
                     "value": "16161.675300000001521815"
                  },
                  "debt": {
                     "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                     "amount": "6029.001719188487",
                     "value": "6089.29173638037187"
                  },
                  "collateralization_ratio": "268.0655281381374051287323733",
                  "liquidation_price": "1261.435199626818912670885158",
                  "active": true,
                  "trove_id": 148
               }
            },
            "total_collateral_ratio": "279754357977226400"
          },
          "message": ""
      }

   :resjson object result: A mapping of all accounts that currently have Liquity positions to ``trove`` information.
   :resjson object balances:  A mapping of all accounts that currently have Liquity positions to ``trove`` information.
   :resjson integer total_collateral_ratio: Information about the Total Collateral Ratio in the protocol. Can be null in case of an error.

   :statuscode 200: Liquity balances successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Liquity module is not activated.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as etherscan could not be reached or returned unexpected response.


Getting Solana stake accounts
=============================

.. http:get:: /api/(version)/blockchains/solana/stake/accounts

   Doing a GET on this endpoint returns the stake accounts of every tracked solana address, grouped by the address that owns them (the withdrawer authority). The amount is the SOL held by the stake account, including its rent-exempt reserve. The validator is the vote account the stake is delegated to, or null if it is not delegated.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also accepts parameters as query arguments.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/solana/stake/accounts HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "accounts": {
                  "updtkJ8HAhh3rSkBCd3p9Z1Q74yJW4rMhSbScRskDPM": [{
                      "address": "StakeAcc1111111111111111111111111111111111111",
                      "amount": "8.5",
                      "validator": "7Sys29UqSSRwczo8N4VZ3phNUtGhGdYTkKMGCR4bx6wH"
                  }]
              },
              "failed": ["FkzRQKW8Mzip4xXHamibLZB28sjqN9ZLFacQdbuVEYxa"]
          },
          "message": ""
      }

   :resjson object accounts: The stake accounts grouped by owner. Owners without any are left out.
   :resjson list failed: The tracked addresses whose stake accounts could not be queried. The query fails with a 502 only if it failed for every address.

   :statuscode 200: The balances were successfully returned.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query could not be reached or returned unexpected response.


Getting Hyperliquid staking summaries
=====================================

.. http:get:: /api/(version)/blockchains/hyperliquid/stake/summary

   Doing a GET on this endpoint returns the HYPE in the Hyperliquid core staking account of every tracked hyperliquid address that has any, split into the amount delegated to validators, the amount in the staking account that is not delegated and the amount queued for withdrawal back to spot.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also accepts parameters as query arguments.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/hyperliquid/stake/summary HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "accounts": {
                  "0x000000000056f99d36B6F2e0c51FD41496BbacB8": {
                      "delegated": "10000.5",
                      "undelegated": "100.17358863",
                      "pending_withdrawal": "18"
                  }
              },
              "failed": ["0x5A0b54D5dc17e0AadC383d2db43B0a0D3E029c4c"]
          },
          "message": ""
      }

   :resjson object accounts: The staking summary of each address that has any, keyed by address.
   :resjson list failed: The tracked addresses whose staking summary could not be queried. The query fails with a 502 only if it failed for every address.

   :statuscode 200: The balances were successfully returned.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query could not be reached or returned unexpected response.


Getting Liquity staked amount
=============================

.. http:get:: /api/(version)/blockchains/eth/modules/liquity/staking

   Doing a GET on the liquity balances resource will return the balances that the user has staked.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also accepts parameters as query arguments.

   .. note::
      This endpoint requires a premium account.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/modules/liquity/staking HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
            "0x063c26fF1592688B73d8e2A18BA4C23654e2792E": {
                "balances": {
                  "staked": {
                    "asset": "ETH",
                    "amount": "43.180853032438783295",
                    "value": "43.180853032438783295"
                  },
                  "lusd_rewards": {
                    "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                    "amount": "94477.70111867384658505",
                    "value": "94477.70111867384658505"
                  },
                  "eth_rewards": {
                    "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                    "amount": "10211401.723115634393264567",
                    "value": "10211401.723115634393264567"
                  }
                },
                "proxies": {
                    "0x063c26fF1592688B73d8e2A18BA4C23654e2792E": {
                      "staked": {
                        "asset": "ETH",
                        "amount": "43.180853032438783295",
                        "value": "43.180853032438783295"
                      },
                      "lusd_rewards": {
                        "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                        "amount": "94477.70111867384658505",
                        "value": "94477.70111867384658505"
                      },
                      "eth_rewards": {
                        "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                        "amount": "10211401.723115634393264567",
                        "value": "10211401.723115634393264567"
                      }
                }
            }
              }
          },
          "message": ""
      }

   :resjson object optional[balances]: A mapping of the category to the amount & value of assets staked in the protocol.
   :resjson object optional[proxies]: A mapping of proxy addresses to the amount and value of assets staked in the protocol.

   :statuscode 200: Liquity staking information successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Liquity module is not activated.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as etherscan could not be reached or returned unexpected response.


Getting Liquity stability pool information
==========================================

.. http:get:: /api/(version)/blockchains/eth/modules/liquity/pool

   Doing a GET on the liquity stability pool resource will return the balances deposited in it and the rewards accrued.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint requires a premium account.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/modules/liquity/pool HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
            "0x063c26fF1592688B73d8e2A18BA4C23654e2792E": {
                "balances": {
                  "gains": {
                    "asset": "ETH",
                    "amount": "43.180853032438783295",
                    "value": "43.180853032438783295"
                  },
                  "rewards": {
                    "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                    "amount": "94477.70111867384658505",
                    "value": "94477.70111867384658505"
                  },
                  "deposited": {
                    "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                    "amount": "10211401.723115634393264567",
                    "value": "10211401.723115634393264567"
                  }
                },
                "proxies": {
                    "0x063c26fF1592688B73d8e2A18BA4C23654e2792E": {
                      "gains": {
                        "asset": "ETH",
                        "amount": "43.180853032438783295",
                        "value": "43.180853032438783295"
                      },
                      "rewards": {
                        "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                        "amount": "94477.70111867384658505",
                        "value": "94477.70111867384658505"
                      },
                      "deposited": {
                        "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                        "amount": "10211401.723115634393264567",
                        "value": "10211401.723115634393264567"
                      }
                }
            }
              }
          },
          "message": ""
      }

   :resjson object balances: A mapping of the category to the amount & value of assets staked in the protocol.
   :resjson object proxies: A mapping of proxy addresses to the amount and value of assets staked in the protocol.
   :resjson object deposited: Information about the amount and usd value of the LUSD deposited.
   :resjson object gains: Information about the amount and usd value of the ETH gained as reward for liquidations.
   :resjson object rewards: Information about the amount and usd value of the LQTY rewards gained.

   :statuscode 200: Liquity information successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Liquity module is not activated.
   :statuscode 500: Internal rotki error.


Getting Liquity staking information
====================================

.. http:get:: /api/(version)/blockchains/eth/modules/liquity/stats

   Doing a GET on the liquity stats resource will return the statistics for staking in the stability pool and the LQTY staking service.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint requires a premium account.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/modules/liquity/stats HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "global_stats": {
            "total_value_gains_stability_pool": "41902.74041824219",
            "total_value_gains_staking": "190.09104568340678",
            "total_deposited_stability_pool": "1915600.7290263602",
            "total_withdrawn_stability_pool": "914454.5094041774",
            "total_deposited_stability_pool_value": "0.0",
            "total_withdrawn_stability_pool_value": "0.0",
            "staking_gains": [
              {
                "asset": "ETH",
                "amount": "0.19015022103888912",
                "value": "23.001055387590114"
              },
              {
                "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                "amount": "168.7710091203543",
                "value": "167.08999029581668"
              },
              {
                "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                "amount": "1445.7823568041297",
                "value": "0.0"
              }
            ],
            "stability_pool_gains": [
              {
                "asset": "ETH",
                "amount": "14.0767134582469",
                "value": "31051.389153894255"
              },
              {
                "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                "amount": "11887.091269011284",
                "value": "10851.35126434794"
              }
            ]
          },
          "by_address": {
            "0xF662f831361c8Ab48d807f7753eb3d641be25d24": {
              "total_value_gains_stability_pool": "0.0",
              "total_value_gains_staking": "0.0",
              "total_deposited_stability_pool": "1519146.7290263602",
              "total_withdrawn_stability_pool": "914454.5094041774",
              "total_deposited_stability_pool_value": "0.0",
              "total_withdrawn_stability_pool_value": "0.0",
              "staking_gains": [
                {
                  "asset": "ETH",
                  "amount": "0.18236022449762773",
                  "value": "0.0"
                },
                {
                  "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                  "amount": "2.23017071973649",
                  "value": "0.0"
                },
                {
                  "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                  "amount": "1445.7823568041297",
                  "value": "0.0"
                }
              ],
              "stability_pool_gains": [
                {
                  "asset": "ETH",
                  "amount": "1.7820064710306824",
                  "value": "0.0"
                },
                {
                  "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                  "amount": "7646.741845927703",
                  "value": "0.0"
                }
              ]
            },
            "0xbB8311c7bAD518f0D8f907Cad26c5CcC85a06dC4": {
              "total_value_gains_stability_pool": "41902.74041824219",
              "total_value_gains_staking": "190.09104568340678",
              "total_deposited_stability_pool": "396454.0",
              "total_withdrawn_stability_pool": "0",
              "total_deposited_stability_pool_value": "0.0",
              "total_withdrawn_stability_pool_value": "0",
              "staking_gains": [
                {
                  "asset": "ETH",
                  "amount": "0.007789996541261418",
                  "value": "23.001055387590114"
                },
                {
                  "asset": "eip155:1/erc20:0x5f98805A4E8be255a32880FDeC7F6728C6568bA0",
                  "amount": "166.54083840061782",
                  "value": "167.08999029581668"
                }
              ],
              "stability_pool_gains": [
                {
                  "asset": "ETH",
                  "amount": "12.294706987216218",
                  "value": "31051.389153894255"
                },
                {
                  "asset": "eip155:1/erc20:0x6DEA81C8171D0bA574754EF6F8b412F2Ed88c54D",
                  "amount": "4240.34942308358",
                  "value": "10851.35126434794"
                }
              ]
            }
          }
        },
        "message": ""
      }

   :resjson object result: A mapping with the keys ``global_stats`` and ``by_address``.
   :resjson object global_stats: Stats aggregating the information for all the addresses tracked in the liquity module.
   :resjson object global_stats: Breakdown by tracked address of the stats.
   :resjson string total_value_gains_stability_pool: Sum of all the gains valued at the moment of the event for the stability pool in the user's main currency.
   :resjson string total_value_gains_staking: Sum of all the gains valued at the moment of the event for liquity staking in the user's main currency.
   :resjson string total_deposited_stability_pool: Total amount of LUSD deposited in the stability pool.
   :resjson string total_withdrawn_stability_pool: Total amount of LUSD withdrawn from the stability pool.
   :resjson string total_deposited_stability_pool_value: Sum of the value deposited in the stability pool at the time of the events in the user's main currency.
   :resjson string total_withdrawn_stability_pool_value: Sum of the value withdrawn from the stability pool at the time of the events in the user's main currency.
   :resjson list[object] staking_gains: Breakdown by asset of the gains claimed by staking.
   :resjson list[object] stability_pool_gains: Breakdown by asset of the gains claimed by depositing in the stability pool.

   :statuscode 200: Liquity staking stats successfully queried.
   :statuscode 400: Requested module is not allowed to query statistics.
   :statuscode 401: User is not logged in.
   :statuscode 409: Liquity module is not activated.
   :statuscode 500: Internal rotki error.


Getting Uniswap balances
==============================

.. http:get:: /api/(version)/blockchains/eth/modules/uniswap/v2/balances

   Doing a GET on the uniswap balances resource will return the balances locked in Uniswap Liquidity Pools (LPs or pools).

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/modules/uniswap/v2/balances HTTP/1.1
      Host: localhost:5042

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "0xcf2B8EeC2A9cE682822b252a1e9B78EedebEFB02": [
            {
              "address": "0x318BE2AA088FFb991e3F6E61AFb276744e36F4Ae",
              "assets": [
                {
                  "asset": "eip155:1/erc20:0x364A7381A5b378CeD7AB33d1CDf6ff1bf162Bfd6",
                  "total_amount": "9588317.030426553444567747",
                  "user_balance": {
                    "amount": "4424094.631122964837017895643",
                    "value": "1334263.191525095084350185834"
                  }
                },
                {
                  "asset": "eip155:1/erc20:0xdAC17F958D2ee523a2206206994597C13D831ec7",
                  "total_amount": "2897321.681999",
                  "user_balance": {
                    "amount": "1336837.868136041506994516873",
                    "value": "1338174.706004177548501511390"
                  }
                }
              ],
              "total_supply": "5.255427314262137581",
              "user_balance": {
                "amount": "2.424878911648769806",
                "value": "2672437.897529272632851697224"
              }
            }
          ]
        },
        "message": ""
      }

   :resjson object result: A mapping between accounts and their Uniswap balances (represented by a list where each item is a LP).
   :resjson string address: The LP contract address.
   :resjson list[object] assets: A list with the LP underlying tokens data. ``"asset"`` is the identifier of the token. ``"total_amount"`` is the total amount of this token the pool has. ``"total_amount"`` is only available to premium users. For free users ``null`` is returned. ``"user_balance"`` contains the user token balance and its estimated USD value.
   :resjson optional[string] total_supply: The total amount of liquidity tokens the LP has. Only available for premium users via the graph query. For free users ``null`` is returned.
   :resjson object user_balance: The liquidity token user balance and its USD value.

   :statuscode 200: Uniswap balances successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Uniswap module is not activated.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as etherscan or the graph node could not be reached or returned unexpected response.


Getting Sushiswap and Balancer balances
=======================================

.. http:get:: /api/(version)/blockchains/eth/modules/(module)/balances

   Doing a GET on this endpoint returns the balances that the tracked accounts have in the liquidity pools of the given module. The only supported modules are ``"sushiswap"`` and ``"balancer"``.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth/modules/sushiswap/balances HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {},
          "message": ""
      }

   :resjson object result: A mapping of accounts to their pools, in the format of `Getting Uniswap balances`_. Empty if there are none.

   :statuscode 200: Balances successfully queried.
   :statuscode 400: The module is not supported.
   :statuscode 401: User is not logged in.
   :statuscode 409: The module is not activated.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query could not be reached or returned an unexpected response.


Getting eth2 staking performance
=======================================


.. http:put:: /api/(version)/blockchains/eth2/stake/performance

   Doing a PUT on the ETH2 stake performance endpoint will return the performance for all validators (or the filtered ones) in a paginated manner.

   .. note::
      This endpoint is only available for premium users

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/eth2/stake/performance HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1451606400, "to_timestamp": 1571663098, "validator_indices": [0, 15, 23542], "only_cache": false, "status": "all", "limit": 10, "offset": 10}

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :reqjson bool only_cache: If false then we skip any cached values
   :reqjson int limit: Optional. This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int[optional] from_timestamp: The timestamp from which to query. Can be missing in which case we query from 0.
   :reqjson int[optional] to_timestamp: The timestamp until which to query. Can be missing in which case we query until now.
   :reqjson list[optional] validator_indices: The indices of the validators to filter for
   :reqjson list[optional] addresses: The associated addresses for which to filter the results. These will associate with a validator if the address is a depositor, a withdrawal address or a fee recipient.
   :reqjson string[optional] status: The status by which to filter. By default and if missing it's ``"all"`` validators. Can also filter by ``"active"`` or ``"exited"``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "sums": {
                  "apr": "0.0597652039949379861158979362586657031468575710584143257025001370766265371913491",
                  "execution_blocks": "0.451964836013963505",
                  "execution_mev": "0.31964836013963505",
                  "exits": "0.0014143880000005993",
                  "outstanding_consensus_pnl": "0.000829238",
                  "sum": "3.2351487110139639043",
                  "withdrawals": "2.2809402489999998"
              },
              "validators": {
                  "432840": {
                      "apr": "0.0466762036714707128052091929912369373004480648295118244406922158753010413605874",
                      "execution_blocks": "0.63361811418473",
                      "execution_mev": "0.361811418473",
                      "exits": "0.0014143880000005993",
                      "sum": "2.5266283731847305993",
                      "withdrawals": "1.591595871"
                  },
                  "624729": {
                      "apr": "0.0130890003234672733106887432674287658464095062289025012618079212013254958307617",
                      "execution_blocks": "0.016346721829233505",
                      "execution_mev": "0.012346721829233505",
                      "outstanding_consensus_pnl": "0.000829238",
                      "sum": "0.708520337829233305",
                      "withdrawals": "0.6893443779999998"
                  }
              },
              "entries_found": 2,
              "entries_total": 402
          },
          "message": ""
      }

   :resjson object sums: Sums of all the pages of the results
   :resjson object validator: Mapping of validator index to performance for the current page
   :resjson string apr: The APR of returns for the given timerange for the validator.
   :resjson string execution_blocks: The sum of the block rewards of the validator sent to the fee recipient if that recipient is tracked.
   :resjson string execution_mev: The sum of MEV rewards for blocks proposed by the validator if the MEV fee recipient is tracked.
   :resjson string withdrawals: The sum of consensus layer withdrawals ETH pnl for the validator
   :resjson string exits: The sum of the exit ETH PnL for the validator
   :resjson string outstanding_consensus_pnl: If a recent timerange is queried we also take into account not yet withdrawn ETH gathering in the consensus layer.
   :resjson int entries_found: The validators found for the current filter
   :resjson int entries_total: The total number of validators found

   :statuscode 200: Eth2 validator performance successfully returned.
   :statuscode 401: User is not logged in.
   :statuscode 403: Eth staking limit reached. Response should contain the keys ``current_staked`` and ``staking_limit``.
   :statuscode 409: eth2 module is not activated.
   :statuscode 500: Internal rotki error.
   :statuscode 502: Error connecting to a remote to query data.


Adding an Eth2 validator
==========================

.. http:put:: /api/(version)/blockchains/eth2/validators

   Doing a PUT on the eth2 validators endpoint will input information and track an ETH2 validator.


   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/eth2/validators HTTP/1.1
      Host: localhost:5042

   :reqjson validator_index int: An optional integer representing the validator index of the validator to track. If this is not given then the public key of the validator has to be given!
   :reqjson public_key str: An optional string representing the hexadecimal string of the public key of the validator to track. If this is not given the validator index has to be given!
   :resjson ownership_percentage: An optional string representing the amount of the validator owned by the user in the range of 0 to 100. If not provided a default value of 100 is assigned.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

   :statuscode 200: Eth2 validator successfully added.
   :statuscode 403: Can't add the validator since adding it would go over their premium staking limit. Response should contain the keys ``current_staked`` and ``staking_limit``.
   :statuscode 401: User is not logged in.
   :statuscode 409: eth2 module is not activated.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as beaconcha.in could not be reached or returned unexpected response.


Deleting Eth2 validators
===========================

.. http:delete:: /api/(version)/blockchains/eth2/validators

   Doing a DELETE on the eth2 validators endpoint will delete information and stop tracking a number of ETH2 validator/s.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/blockchains/eth2/validators HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
        "validators": [1, 23423, 3233]
      }

   :reqjson list[int] validators: A list of indices of eth2 validators to delete

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

   :statuscode 200: Eth2 validator/s successfully delete.
   :statuscode 401: User is not logged in.
   :statuscode 409: eth2 module is not activated.
   :statuscode 500: Internal rotki error.


Editing an Eth2 validator
==========================

.. http:patch:: /api/(version)/blockchains/eth2/validators

   Doing a PATCH on the eth2 validators endpoint will allow to edit the ownership percentage of a validator identified by its index.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/eth2/validators HTTP/1.1
      Host: localhost:5042

   :reqjson validator_index int: An integer representing the validator index of the validator to edit.
   :resjson ownership_percentage: A float representing the amount of the validator owned by the user in the range of 0 to 100. If not provided a default value of 100 is assigned.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

   :statuscode 200: Eth2 validator successfully edited.
   :statuscode 401: User is not logged in.
   :statuscode 403: editing the validator exceeded the eth staking limit. Response should contain the keys ``current_staked`` and ``staking_limit``.
   :statuscode 409: eth2 module is not activated or validator doesn't exist.
   :statuscode 500: Internal rotki error.


Getting tracked Eth2 validators
===============================

.. http:get:: /api/(version)/blockchains/eth2/validators

   Doing a GET on the ETH2 validators endpoint will get information on the tracked ETH2 validators. If the user is not premium they will see up to a certain limit of validators. If ignore cache is false, only DB data is return. If it's true then all validator data will be refreshed and new validators will be detected.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/eth2/validators HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"ignore_cache": true, "async_query": true}

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :reqjson bool ignore_cache: Boolean denoting whether to ignore the DB cache and refresh all validator data.
   :reqjson list(string)[optional] validator_indices: Optionally filter entries validator indices. If missing data for all validators are returned.
   :reqjson list(string)[optional] addresses: The associated addresses for which to filter the results. These will associate with a validator if the address is a depositor, a withdrawal address or a fee recipient.
   :reqjson string[optional] status: The status by which to filter. By default and if missing it's ``"all"`` validators. Can also filter by ``"active"`` or ``"exited"``.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result":{
          "entries":[
            {
              "index":1,
              "public_key":"0xa1d1ad0714035353258038e964ae9675dc0252ee22cea896825c01458e1807bfad2f9969338798548d9858a571f7425c",
              "withdrawal_address": "0x23a3283f9f538a54d49139cd35c2fe0443cad3db",
              "status": "pending"
            }, {
              "index":1532,
              "public_key":"0xa509dec619e5b3484bf4bc1c33baa4c2cdd5ac791876f4add6117f7eded966198ab77862ec2913bb226bdf855cc6d6ed",
              "ownership_percentage": "50",
              "activation_timestamp": 1701971000,
              "status": "active"
            }, {
              "index":5421,
              "public_key":"0xa64722f93f37c7da8da67ee36fd2a763103897efc274e3accb4cd172382f7a170f064b81552ae77cdbe440208a1b897e",
              "ownership_percentage": "25.75",
              "withdrawal_address": "0xfa13283f9e538a84d49139cd35c2fe0443caa34f",
              "activation_timestamp": 1701972000,
              "withdrawable_timestamp": 1702572000,
              "exited_timestamp": 1702584000,
              "status": "exited"
            }
          ],
          "entries_found":3,
          "entries_limit":4
        },
        "message":""
      }

   :resjson object entries: The resulting entries list
   :resjson integer index: The index of the validator
   :resjson string public_key: The public key of the validator
   :resjson string status: The status of the validator. Can be one of ``"pending"``, ``"active"``, ``"exiting"``, ``"consolidated"`` and ``"exited"``.
   :resjson string[optional] ownership_percentage: The ownership percentage of the validator. If missing assume 100%.
   :resjson string[optional] withdrawal_address: The withdrawal address for the validator if set.
   :resjson integer[optional] activation_timestamp: If existing this is the timestamp the validator will (or has been) activate/d. If not then this is a pending validator not yet fully deposited or not yet processed by the consensus layer.
   :resjson integer[optional] withdrawable_timestamp: If existing this is the timestamp the validator will (or has been) able to be completely withdrawn. In other words from which point on a full exit will happen next time it's skimmed by withdrawals. If this key exists this mean we are dealing with a validator that is exiting or has exited.
   :resjson integer[optional] exited_timestamp: If existing this is the timestamp the validator has exited the beaconchain.
   :resjson integer[optional] consolidated_into: The validator index in which it was consolidated into. Only present if the validator is ``"consolidated"``


   :statuscode 200: Eth2 validator defaults successfully returned.
   :statuscode 401: User is not logged in.
   :statuscode 409: eth2 module is not activated.
   :statuscode 500: Internal rotki error.
   :statuscode 502: Error contacting to a remote to query data.


Querying ethereum airdrops
==============================

.. http:get:: /api/(version)/blockchains/eth/airdrops

   Doing a GET on the ethereum airdrops endpoint will return how much and of which token any of the tracked ethereum addresses are entitled to.

   **Example Request**

   .. http:example:: curl wget httpie python-requests

    GET /api/1/blockchains/eth/airdrops HTTP/1.1
    Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": {
            "0xe5B3330A43CeC5A01A80E75ebaB2d3bc17e70819": {
                  "1inch": {
                     "amount": "675.55",
                     "asset": "eip155:1/erc20:0x111111111117dC0aa78b770fA6A738034120C302",
                     "link": "https://app.uniswap.org/",
                     "claimed": false,
                     "cutoff_time": 1719697503,
                     "has_decoder": true
                  }
            },
            "0x0B89f648eEcCc574a9B7449B5242103789CCD9D7": {
                  "1inch": {
                     "amount": "1823.23",
                     "asset": "eip155:1/erc20:0x111111111117dC0aa78b770fA6A738034120C302",
                     "link": "https://1inch.exchange/",
                     "claimed": false,
                     "has_decoder": false
                  },
                  "uniswap": {
                     "amount": "400",
                     "asset": "eip155:1/erc20:0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984",
                     "link": "https://app.uniswap.org/",
                     "claimed": true,
                     "icon_url": "https://raw.githubusercontent.com/rotki/data/main/airdrops/icons/uniswap.svg",
                     "has_decoder": true
                  }
            }
         },
         "message": ""
      }


   :reqjson object result: A mapping of addresses to protocols for which claimable airdrops exist

   :statuscode 200: Tags successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error
   :statuscode 502: Could not query an airdrop file
   :statuscode 507: Failed to store CSV files for airdrops.

Get addresses to query per protocol
=======================================

.. http:get:: /api/(version)/queried_addresses

   Doing a GET on this endpoint will return a mapping of which addresses are set for querying for each protocol. If a protocol is not returned or has no addresses then
   all addresses are queried

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/queried_addresses HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "liquity": ["0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B", "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"],
              "makerdao_dsr": ["0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"]
          },
          "message": ""
      }

   :resjson list result: A mapping of modules/protocols for which an entry exists to the list of addresses to query.
   :statuscode 200: The addresses have been queried successfully
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error


Add address to query per protocol
==================================

.. http:put:: /api/(version)/queried_addresses

   Doing a PUT on this endpoint will add a new address for querying by a protocol/module. Returns all the queried addresses per module after the addition.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/queried_addresses HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "module": "liquity",
          "address": "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "liquity": ["0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B", "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"],
              "makerdao_dsr": ["0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"]
          },
          "message": ""
      }

   :resjson list result: A mapping of modules/protocols for which an entry exists to the list of addresses to query.
   :statuscode 200: The address has been added successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is logged in.
   :statuscode 409: The address already exists in the addresses to query for that protocol.
   :statuscode 500: Internal rotki error

Remove an address to query per protocol
=========================================

.. http:delete:: /api/(version)/queried_addresses

   Doing a DELETE on this endpoint will remove an address for querying by a protocol/module. Returns all the queried addresses per module after the deletion.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/queried_addresses HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "module": "liquity",
          "address": "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"
      }

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "liquity": ["0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B"],
              "makerdao_dsr": ["0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"]
          },
          "message": ""
      }

   :resjson list result: A mapping of modules/protocols for which an entry exists to the list of addresses to query.
   :statuscode 200: The address has been removed successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is logged in.
   :statuscode 409: The address is not in the addresses to query for that protocol.
   :statuscode 500: Internal rotki error


Adding EVM accounts to all EVM chains
=======================================

.. http:put:: /api/(version)/blockchains/evm/accounts

   Doing a PUT on the EVM accounts endpoint functions just like the add blockchain accounts endpoint but adds the addresses for all evm chains. It will follow the following logic. Take ethereum mainnet as the parent chain. If it's a contract there, it will only add it to the mainnet. If it's an EoA it will try all chains one by one and see if they have any transactions/activity and add it to the ones that do.

   .. note::
     This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/evm/accounts HTTP/1.1
      Host: localhost:5042

      {
          "accounts": [{
                  "address": "0x9008D19f58AAbD9eD0D60971565AA8510560ab41",
                  "label": "my new metamask",
                  "tags": ["public", "metamask"]
              }, {
                  "address": "0x9531C059098e3d194fF87FebB587aB07B30B1306"
              }, {
                  "address": "0x106B62Fdd27B748CF2Da3BacAB91a2CaBaeE6dCa"
              }, {
                  "address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65"
              }, {
                  "address": "0x7277F7849966426d345D8F6B9AFD1d3d89183083"
              }]
      }

   For request details check `here <blockchain_account_addition_section_>`__

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
            "added":{
               "0x9531C059098e3d194fF87FebB587aB07B30B1306": ["all"],
               "0x9008D19f58AAbD9eD0D60971565AA8510560ab41": ["eth"]
            },
            "failed":{
               "0xc37b40ABdB939635068d3c5f13E7faF686F03B65": [
                  "polygon_pos",
                  "arbitrum_one",
                  "base",
                  "gnosis"
               ]
            },
            "existed":{
               "0x7277F7849966426d345D8F6B9AFD1d3d89183083": ["gnosis"]
            },
            "no_activity":{
               "0x106B62Fdd27B748CF2Da3BacAB91a2CaBaeE6dCa": ["all"],
               "0x7277F7849966426d345D8F6B9AFD1d3d89183083": [
                  "eth",
                  "optimism",
                  "avax",
                  "polygon_pos",
                  "arbitrum_one",
                  "base"
               ]
            }
        },
        "message": ""
      }

   .. note::
     When a result includes all the chains instead of listing them all we use the special symbol ``all``

   :resjson object added: A mapping containing addresses and what chains they were added to.
   :resjson object existed: A mapping containing addresses and in what chains they were already tracked before the api call so no action was taken on them.
   :resjson object failed: A mapping containing which chains failed to get added for each address due to some error contacting remote APIs.
   :resjson object no_activity: A mapping containing addresses and in which chains they had no activity so no action was taken for them.
   :statuscode 200: Accounts successfully added
   :statuscode 400: Provided JSON or data is in some way malformed. The accounts to add contained invalid addresses or were an empty list.
   :statuscode 401: User is not logged in.
   :statuscode 409: Provided tags do not exist. Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Remote error occurred when attempted to connect to an Avalanche or Polkadot node and only if it's the first account added. Check message for details.


.. http:post:: /api/(version)/blockchains/evm/accounts

   Doing a POST on the EVM accounts endpoint will re-detect evm accounts on all supported chains. Rotki will go through already added addresses and for each address, if it is an EOA (not a smart contract) and has activity on some chain, will add it to that chain.

   .. note::
     This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/evm/accounts HTTP/1.1
      Host: localhost:5042

      {}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

   :resjson bool result: true in case of success, null otherwise.
   :statuscode 200: Accounts successfully added
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 409: Node that was queried is not synchronized.
   :statuscode 500: Internal rotki error
   :statuscode 502: Remote error occurred.


Adding blockchain accounts
===========================

.. http:put:: /api/(version)/blockchains/(blockchain)/accounts

   .. note::
      Supported blockchains: ``"BTC", "BCH", "DOGE", "KSM", "DOT", "SOLANA"`` and all supported EVM chains.

      Supported blockchains with ENS domains: ``"BTC", "BCH", "ETH", "KSM", "DOT"``

      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a PUT on the blockchains endpoint with a specific blockchain URL and a list of account data in the json data will add these accounts to the tracked accounts for the given blockchain and the current user. A list of accounts' addresses that were added during a request is returned. This data is returned so that if you add an ens name, you get its name's resolved address for the further usage.
   If one of the given accounts to add is invalid the entire request will fail.

.. _blockchain_account_addition_section:

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/eth/accounts HTTP/1.1
      Host: localhost:5042

      {
          "accounts": [{
                  "address": "0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B",
                  "label": "my new metamask",
                  "tags": ["public", "metamask"]
              }, {
                  "address": "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"
              }]
      }

   :reqjson list[object] accounts: A list of account data to add for the given blockchain
   :reqjsonarr string address: The address of the account to add. Can either be a hexadecimal address or an ENS name.
   :reqjsonarr string[optional] label: An optional label to describe the new account. Cannot be empty string.
   :reqjsonarr list[optional] tags: An optional list of tags to attach to the new account. Can be null. Should never be an empty list.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": [
            "0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B",
            "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b"
        ],
        "message": ""
      }

   :resjson list result: A list containing accounts' addresses that were added during a request.
   :statuscode 200: Accounts successfully added
   :statuscode 400: Provided JSON or data is in some way malformed. The accounts to add contained invalid addresses or were an empty list.
   :statuscode 401: User is not logged in.
   :statuscode 409: Provided tags do not exist. Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Remote error occurred when attempted to connect to an Avalanche or Polkadot node and only if it's the first account added. Check message for details.

Adding BTC/BCH xpubs
========================

.. http:put:: /api/(version)/blockchains/(blockchain)/xpub

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      Only ``"BCH"`` and ``"BTC"`` are the supported blockchain values for Xpubs.

   Doing a PUT on the xpubs endpoint will add an extended public key for bitcoin/bitcoin cash mainnet.
   All derived addresses that have ever had a transaction from this xpub and derivation path will be found and added for tracking in rotki.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/blockchains/BTC/xpub HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
          "xpub_type": "p2sh_p2wpkh",
          "derivation_path": "m/0/0",
          "label": "my electrum xpub",
          "tags": ["public", "old"]
      }

   :reqjson string xpub: The extended public key to add
   :reqjsonarr string derivation_path: The derivation path from which to start deriving addresses relative to the xpub.
   :reqjsonarr string[optional] xpub_type: An optional type to denote the type of the given xpub. If omitted the prefix xpub/ypub/zpub is used to determine the type. The valid xpub types are: ``"p2pkh"``, ``"p2sh_p2wpkh"``, ``"wpkh"`` and ``"p2tr"``.
   :reqjsonarr string[optional] label: An optional label to describe the new extended public key
   :reqjsonarr list[optional] tags: An optional list of tags to attach to the xpub. Can be null. Should never be an empty list.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Xpub successfully added
   :statuscode 400: Provided JSON or data is in some way malformed. The accounts to add contained invalid addresses or were an empty list.
   :statuscode 401: User is not logged in.
   :statuscode 409: Some error occurred when re-querying the balances after addition. Provided tags do not exist. Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Error occurred with some external service query such as blockstream or haskoin. Check message for details.

Editing BTC/BCH xpubs
========================

.. http:patch:: /api/(version)/blockchains/(blockchain)/xpub

   .. note::
      Only ``"BCH"`` and ``"BTC"`` are the supported blockchain values for Xpubs.

   Doing a PATCH on the xpubs endpoint will edit the label and tag of an extended public key for bitcoin/bitcoin cash mainnet.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/blockchains/BTC/xpub HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
          "derivation_path": "m/0/0",
          "label": "my electrum xpub",
          "tags": ["public", "old"]
      }

   :reqjson string xpub: The extended public key to edit
   :reqjsonarr string derivation_path: The derivation path from which to start deriving addresses relative to the xpub.
   :reqjsonarr string[optional] label: An optional label to describe the new extended public key
   :reqjsonarr list[optional] tags: An optional list of tags to attach to the xpub. Can be null. Should never be an empty list.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "standalone": [{
                  "address": "bc1qc3qcxs025ka9l6qn0q5cyvmnpwrqw2z49qwrx5",
                  "label": null,
                  "tags": ["private"]
              }],
              "xpubs": [{
                  "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
                  "blockchain": "btc",
                  "derivation_path": "m/0/0",
                  "label": "my electrum xpub",
                  "tags": ["public", "old"],
                  "addresses": null
              }]
          },
          "message": ""
      }

   :resjson object result: The accounts of the blockchain after the edit, as described `here <btc_accounts_result_>`_.
   :statuscode 200: Xpub successfully edited
   :statuscode 400: Provided JSON or data is in some way malformed. The accounts to add contained invalid addresses or were an empty list.
   :statuscode 401: User is not logged in.
   :statuscode 409: Some error occurred when re-querying the balances after addition. Provided tags do not exist. Check message for details.
   :statuscode 500: Internal rotki error

Deleting BTC/BCH xpubs
========================

.. http:delete:: /api/(version)/blockchains/(blockchain)/xpub

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      Only ``"BCH"`` and ``"BTC"`` are the supported blockchain values for Xpubs.

   Doing a DELETE on the xpubs endpoint will remove an extended public key for bitcoin/bitcoin cash mainnet. All derived addresses from the xpub will also be deleted.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/blockchains/BTC/xpub HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
          "derivation_path": "m/0/0"
      }

   :reqjson string xpub: The extended public key to remove
   :reqjsonarr string derivation_path: The derivation path from which addresses were derived.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure.
   :statuscode 200: Xpub successfully removed
   :statuscode 400: Provided JSON or data is in some way malformed. The accounts to add contained invalid addresses or were an empty list.
   :statuscode 401: User is not logged in.
   :statuscode 409: Some error occurred when re-querying the balances after addition. Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Error occurred with some external service query such as blockstream/haskoin. Check message for details.


Querying BTC/BCH xpub balances
===============================

.. http:get:: /api/(version)/blockchains/(blockchain)/xpub

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      Only ``"BCH"`` and ``"BTC"`` are the supported blockchain values for Xpubs.

   Doing a GET on the xpub endpoint will query balances for all addresses derived from the specified extended public key.

   When ``ignore_cache`` is true, the endpoint will first check for newly derived addresses from the xpub and include them in the balance query. When false, it uses only existing derived addresses stored in the database.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/BTC/xpub?xpub=xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk&derivation_path=m/0/0&ignore_cache=true&async_query=false HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

   :query string xpub: The extended public key to query balances for
   :query string derivation_path: [Optional] The derivation path used with the xpub
   :query bool ignore_cache: [Optional] Whether to check for new derived addresses. Defaults to false
   :query bool async_query: [Optional] Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "per_account": {
                  "btc": {
                      "xpubs": [{
                          "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
                          "derivation_path": "m/0/0",
                          "addresses": {
                              "1LZypJUwJJRdfdndwvDmtAjrVYaHko136r": {"amount": "0.5", "value": "3770.075"}
                          }
                      }]
                  }
              },
              "totals": {
                  "assets": {"BTC": {"address": {"amount": "0.5", "value": "3770.075"}}},
                  "liabilities": {}
              }
          },
          "message": ""
      }

   :resjson object result: An object containing balance information for all addresses derived from the xpub. Uses the same format as blockchain balance queries with ``"per_account"`` and ``"totals"`` keys as defined `here <blockchain_balances_result_>`_.

   :statuscode 200: Xpub balances successfully queried
   :statuscode 400: Provided parameters are malformed or the xpub is invalid
   :statuscode 401: User is not logged in
   :statuscode 502: Error occurred with some external service query such as blockstream/haskoin. Check message for details.


Editing blockchain account data
=================================

.. http:patch:: /api/(version)/blockchains/(blockchain)/accounts

   .. note::
      Supported blockchains: ``"BTC", "BCH", "DOGE", "KSM", "DOT", "SOLANA"`` and all supported EVM chains.

      Supported blockchains with ENS domains: ``"BTC", "BCH", "ETH", "KSM", "DOT"``

   Doing a PATCH on the blockchains endpoint with a specific blockchain URL and a list of accounts to edit will edit the label and tags for those accounts.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/blockchains/eth/accounts HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "accounts": [
              {
                  "address": "0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B",
                  "label": "my new metamask",
                  "tags": [
                      "public",
                      "metamask"
                  ]
              },
              {
                  "address": "johndoe.eth",
                  "label": "my hardware wallet"
              }
          ]
      }


   :reqjson list[object] accounts: A list of account data to edit for the given blockchain
   :reqjsonarr string address: The address of the account to edit. Can either be a hexadecimal address or an ENS name.
   :reqjsonarr string[optional] label: An optional label to edit for the account. Cannot be empty string.
   :reqjsonarr list[optional] tags: An optional list of tags to attach to the account. Can be null. Should never be an empty list.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result" : [{
              "address": "0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B",
              "label": "my new metamask",
              "tags": ["public", "metamask"]
           }, {
              "address": "0x19b0AD50E768D2376C6BA7de32F426ecE4e03e0b",
              "label": "my hardware wallet",
              "tags": null
           }],
           "message": ""
      }

   :resjson list result: A list containing the blockchain account data as also defined `here <blockchain_accounts_result_>`_. Result is different depending on the blockchain type.

   :statuscode 200: Accounts successfully edited
   :statuscode 400: Provided JSON or data is in some way malformed. Given list to edit is empty.
   :statuscode 401: User is not logged in.
   :statuscode 409: An account given to edit does not exist or a given tag does not exist.
   :statuscode 500: Internal rotki error


Account operations by chain type
==================================

.. http:patch:: /api/(version)/blockchains/type/(chain_type)/accounts

   .. note::
      Supported blockchains types: ``EVM, BITCOIN, SUBSTRATE, SOLANA, DOGECOIN``

   .. note::
      This endpoint doesn't support ENS resolution

      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a PATCH on this endpoint with a list of accounts to edit will edit the label and tags for those accounts in all the chains of the same type where they are tracked.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/blockchains/type/evm/accounts HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "accounts": [
              {
                  "address": "0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B",
                  "label": "my new metamask",
                  "tags": [
                      "public",
                      "metamask"
                  ]
              },
              {
                  "address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
                  "label": "my hardware wallet"
              }
          ]
      }


   :reqjson string chain_type: The type of blockchain where the address was added. ``EVM``, ``BITCOIN``, ``SUBSTRATE``, ``SOLANA`` or ``DOGECOIN``
   :reqjson list[object] accounts: A list of account data to edit.
   :reqjsonarr string address: The address of the account to edit. It doesn't allow ENS names.
   :reqjsonarr string[optional] label: An optional label to edit for the account. Cannot be empty string.
   :reqjsonarr list[optional] tags: An optional list of tags to attach to the account. Can be null. Should never be an empty list.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson list result: Okay result if all the accounts were edited correctly.

   :statuscode 200: Accounts successfully edited
   :statuscode 400: Provided JSON or data is in some way malformed. Given list to edit is empty.
   :statuscode 401: User is not logged in.
   :statuscode 409: An account given to edit does not exist or a given tag does not exist.
   :statuscode 500: Internal rotki error


.. http:delete:: /api/(version)/blockchains/type/(chain_type)/accounts

   .. note::
      Supported blockchains types: ``EVM, BITCOIN, SUBSTRATE, SOLANA, DOGECOIN``

   .. note::
      This endpoint doesn't support ENS resolution

      This endpoint can also be queried asynchronously by using ``"async_query": true``


   Doing a DELETE on this endpoint with a list of accounts in the json data will remove these accounts from the tracked accounts for the all the chains of the ``chain_type`` provided.
   If one of the given accounts to add is invalid the entire request will fail.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/blockchains/type/evm/accounts HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"accounts": ["0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B"]}

   :reqjson string chain_type: The type of blockchain where the address was added. ``EVM``, ``BITCOIN``, ``SUBSTRATE``, ``SOLANA`` or ``DOGECOIN``
   :reqjson list[string] accounts: A list of accounts to delete for the given blockchain. Each account Can only an address. ENS is not supported.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson list result: Okey result if all the accounts were deleted correctly.

   :statuscode 200: Accounts successfully deleted
   :statuscode 400: Provided JSON or data is in some way malformed. Given list to delete is empty.
   :statuscode 401: User is not logged in.
   :statuscode 409: An account given to be deleted does not exist.
   :statuscode 500: Internal rotki error

Removing blockchain accounts
==============================

.. http:delete:: /api/(version)/blockchains/(blockchain)/accounts

   .. note::
      Supported blockchains: ``"BTC", "BCH", "DOGE", "KSM", "DOT", "SOLANA"`` and all supported EVM chains.

      Supported blockchains with ENS domains: ``"BTC", "BCH", "ETH", "KSM", "DOT"``

      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a DELETE on the blockchains endpoint with a specific blockchain URL and a list of accounts in the json data will remove these accounts from the tracked accounts for the given blockchain and the current user. The updated balances after the account deletions are returned.
    If one of the given accounts to add is invalid the entire request will fail.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/blockchains/eth/accounts HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"accounts": ["0x78b0AD50E768D2376C6BA7de33F426ecE4e03e0B"]}

   :reqjson list[string] accounts: A list of accounts to delete for the given blockchain. Each account Can either be a hexadecimal address or an ENS name.
   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "per_account": {
                  "btc": {
                      "standalone": {
                          "3Kb9QPcTUJKspzjQFBppfXRcWew6hyDAPb": {"amount": "0.5", "value": "3770.075"}
                      },
                      "xpubs": [{
                          "xpub": "xpub68V4ZQQ62mea7ZUKn2urQu47Bdn2Wr7SxrBxBDDwE3kjytj361YBGSKDT4WoBrE5htrSB8eAMe59NPnKrcAbiv2veN5GQUmfdjRddD1Hxrk",
                          "derivation_path": "m/0/0",
                          "addresses": {
                              "1LZypJUwJJRdfdndwvDmtAjrVYaHko136r": {"amount": "0.5", "value": "3770.075"}
                          }
                      }]
                  }
              },
              "totals": {
                  "assets": {"BTC": {"address": {"amount": "1", "value": "7540.15"}}},
                  "liabilities": {}
              }
          },
          "message": ""
      }

   :resjson object result: An object containing the ``"per_account"`` and ``"totals"`` keys as also defined `here <blockchain_balances_result_>`_.
   :statuscode 200: Accounts successfully deleted
   :statuscode 400: Provided JSON or data is in some way malformed. The accounts to remove contained invalid addresses or were an empty list.
   :statuscode 401: User is not logged in.
   :statuscode 409: Some error occurred when re-querying the balances after addition. Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Error occurred with some external service query such as Etherscan. Check message for details.

Getting manually tracked balances
====================================
.. http:get:: /api/(version)/balances/manual

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a GET on the manually tracked balances endpoint will return all the manually tracked balance accounts from the database.
   If a value threshold is provided, only balances with value greater than the threshold are returned (in user's main currency).

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/balances/manual?value_threshold=1000 HTTP/1.1
      Host: localhost:5042

   :query decimal value_threshold: Optional. If provided, only returns balances with value greater than this threshold (in user's main currency).

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
          "balances": [{
                  "identifier": 1,
                  "asset": "XMR",
                  "label": "My monero wallet",
                  "amount": "50.315",
                  "value": "2370.13839",
                  "tags": ["public"],
                  "location": "blockchain"
              }, {
                  "identifier": 2,
                  "asset": "BTC",
                  "label": "My XPUB BTC wallet",
                  "amount": "1.425",
                  "value": "9087.22",
                  "location": "blockchain"
              }, {
                  "identifier": 3,
                  "asset": "ZEC",
                  "label": "My favorite wallet",
                  "amount": "76.2",
                  "value": "6067.77",
                  "tags": ["private", "inheritance"],
                  "location": "blockchain"
              }]
          },
          "message": ""
      }

   :resjson object result: An object containing all the manually tracked balances as defined `here <manually_tracked_balances_section_>`__ with additionally a current value in user's main currency per account.
   :statuscode 200: Balances successfully queried
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error

Adding manually tracked balances
====================================

.. http:put:: /api/(version)/balances/manual

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a PUT on the manually tracked balances endpoint you can add a balance for an asset that rotki can't automatically detect, along with a label identifying it for you and any number of tags.

   .. _manually_tracked_balances_section:


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/balances/manual HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "balances": [{
                  "asset": "XMR",
                  "label": "My monero wallet",
                  "amount": "50.315",
                  "tags": ["public"],
                  "location": "blockchain",
                  "balance_type": "asset"
              }, {
                  "asset": "BTC",
                  "label": "My XPUB BTC wallet",
                  "amount": "1.425",
                  "location": "blockchain",
                  "balance_type": "liability"
              }]
      }

   :reqjson list[object] balances: A list of manually tracked balances to add to rotki
   :reqjsonarr string asset: The asset that is being tracked
   :reqjsonarr string label: A label to describe where is this balance stored. Must be unique between all manually tracked balance labels.
   :reqjsonarr string amount: The amount of asset that is stored.
   :reqjsonarr list[optional] tags: An optional list of tags to attach to the this manually tracked balance. Can be null. Should never be an empty list.
   :reqjsonarr string location: The location where the balance is saved. Can be one of: ["external", "kraken", "poloniex", "bittrex", "binance", "bitmex", "coinbase", "banks", "blockchain", "coinbasepro", "gemini", "ftx", "ftxus", "independentreserve"]
   :reqjsonarr string[optional] balance_type: The type of the balance. Either "asset" or "liability". By default it's an asset.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
          "balances": [{
                  "identifier": 1,
                  "asset": "XMR",
                  "label": "My monero wallet",
                  "amount": "50.315",
                  "value": "2370.13839",
                  "tags": ["public"],
                  "location": "blockchain",
                   "balance_type": "asset"
              }, {
                  "identifier" :2,
                  "asset": "BTC",
                  "label": "My XPUB BTC wallet",
                  "amount": "1.425",
                  "value": "9087.22",
                  "location": "blockchain",
                  "balance_type": "asset"
              }, {
                  "identifier": 3,
                  "asset": "ZEC",
                  "label": "My favorite wallet",
                  "amount": "76.2",
                  "value": "6067.77",
                  "tags": ["private", "inheritance"],
                  "location": "blockchain",
                  "balance_type": "asset"
              }]
          },
          "message": ""
      }

   :resjson object result: An object containing all the manually tracked balances as defined `here <manually_tracked_balances_section_>`__ with additionally a current usd equivalent value per account.
   :statuscode 200: Balances successfully added
   :statuscode 400: Provided JSON or data is in some way malformed. The balances to add contained invalid assets or were an empty list. One of the balance labels already exist.
   :statuscode 401: User is not logged in.
   :statuscode 409: Provided tags do not exist. Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Error occurred with some external service query such as Cryptocompare. Check message for details.

Editing manually tracked balances
====================================

.. http:patch:: /api/(version)/balances/manual

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a PATCH on the manual balances endpoint allows you to edit a number of manually tracked balances by identifier.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/balances/manual HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "balances": [{
                  "identifier": 1,
                  "asset": "XMR",
                  "label": "My monero wallet",
                  "amount": "4.5",
                  "location": "blockchain",
                  "balance_type": "asset"
                  },{
                  "identifier": 3,
                  "asset": "ETH",
                  "label": "My favorite wallet",
                  "amount": "10",
                  "location": "kraken",
                  "balance_type": "liability"
              }]
      }

   :reqjson list[object] accounts: A list of manual balances to edit. As defined `here <manually_tracked_balances_section_>`__.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
          "balances": [{
                  "identifier": 1,
                  "asset": "XMR",
                  "label": "My monero wallet",
                  "amount": "4.5",
                  "value": "210.548",
                  "tags": ["public"],
                  "location": "blockchain",
                  "balance_type": "asset"
              }, {
                  "identifier": 2,
                  "asset": "BTC",
                  "label": "My XPUB BTC wallet",
                  "amount": "1.425",
                  "value": "9087.22",
                  "location": "blockchain",
                  "balance_type": "asset"
              }, {
                  "identifier": 3,
                  "asset": "ZEC",
                  "label": "My favorite wallet",
                  "amount": "10",
                  "value": "1330.85",
                  "location": "kraken",
                  "balance_type": "asset"
              }]
          },
          "message": ""
      }

   :resjson object result: An object containing all the manually tracked balances as defined `here <manually_tracked_balances_section_>`__ with additionally a current usd equivalent value per account.
   :statuscode 200: Balances successfully edited
   :statuscode 400: Provided JSON or data is in some way malformed. The balances to add contained invalid assets or were an empty list.
   :statuscode 401: User is not logged in.
   :statuscode 409: Provided tags do not exist. Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Error occurred with some external service query such as Cryptocompare. Check message for details.

Deleting manually tracked balances
======================================

.. http:delete:: /api/(version)/balances/manual

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a DELETE on the manual balances endpoint with a list of identifiers of manually tracked balances will remove these balances from the database for the current user.
    If one of the given ids to remove is invalid the entire request will fail.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/balances/manual HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"ids": [1, 3]}

   :reqjson list[string] balances: A list of labels of manually tracked balances to delete

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
          "balances": [{
                  "identifier": 2,
                  "asset": "BTC",
                  "label": "My XPUB BTC wallet",
                  "amount": "1.425",
                  "value": "9087.22",
                  "location": "blockchain",
                  "balance_type": "asset"
              }]
          },
          "message": ""
      }

   :resjson object result: An object containing all the manually tracked balances as defined `here <manually_tracked_balances_section_>`__ with additionally a current usd equivalent value per account.
   :statuscode 200: Balances successfully delete
   :statuscode 400: Provided JSON or data is in some way malformed. One of the labels to remove did not exist.
   :statuscode 401: User is not logged in.
   :statuscode 409: Check message for details.
   :statuscode 500: Internal rotki error
   :statuscode 502: Error occurred with some external service query such as Cryptocompare. Check message for details.

Getting watchers
=====================================
.. http:get:: /api/(version)/watchers

   .. note::
      This endpoint is only available for premium users

   Doing a GET on the watchers endpoint, will return the currently installed watchers from the rotki server.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/watchers HTTP/1.1
      Host: localhost:5042

   .. _watchers_schema_section:

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
            "identifier": "6h3m7vRrLLOipwNmzhAVdo6FaGlr0XKGYLyjHqWa2KQ=",
            "type": "makervault_collateralization_ratio",
            "args": {"ratio": "200.5", "op": "gt", "vault_id": "24"}
            }, {
             "identifier": "7a4m7vRrLLOipwNmzhAVdo6FaGgr0XKGYLyjHqWa2KQ=",
             "type": "makervault_collateralization_ratio",
             "args": {"ratio": "185.55", "op": "lt","vault_id": "456"}
            }],
          "message": ""
      }

   :resjson object result: An list containing all the watcher results.
   :reqjson string identifier: The identifier with which to identify this vault. It's unique per user and vault args + watcher combination. The client needs to keep this identifier. If the entry is edited, the identifier changes.
   :reqjson string type: The type of the watcher. Valid types are: "makervault_collateralization_ratio".
   :reqjson object args: An object containing the args for the vault. Depending on the vault type different args are possible. Check `here <watcher_types_section_>`__ to see the different options.
   :statuscode 200: Watchers successfully queried
   :statuscode 401: No user is currently logged in.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error
   :statuscode 502: Could not connect to or got unexpected response format from rotki server


   .. _watcher_types_section:

   For makervault ratio the possible arguments are:
    - vault_id: The id of the vault to watcher
    - ratio: The target ratio to watch for
    - op: The comparison operator:
        * lt: less than the given ratio
        * le: less than or equal to the given ratio
        * gt: greater than the given ratio
        * ge: greater than or equal to the given ratio

Adding new watcher
====================

.. http:put:: /api/(version)/watchers

   .. note::
      This endpoint is only available for premium users

   Doing a PUT on the watchers endpoint you can install new watchers for watching to the server.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/watchers HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "watchers": [{
            "type": "makervault_collateralization_ratio",
            "args": {"ratio": "200.5", "op": "gt", "vault_id": "24"}
            }, {
             "type": "makervault_collateralization_ratio",
             "args": {"ratio": "185.55", "op": "lt","vault_id": "456"}
            }]
      }

   :reqjson list[object] watchers: A list of watchers to add as defined in the `above section <watchers_schema_section>`__ but without an identifier. The identifier is created server-side and returned in the response.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
            "identifier": "6h3m7vRrLLOipwNmzhAVdo6FaGlr0XKGYLyjHqWa2KQ=",
            "type": "makervault_collateralization_ratio",
            "args": {"ratio": "200.5", "op": "gt", "vault_id": "24"}
            }, {
             "identifier": "7a4m7vRrLLOipwNmzhAVdo6FaGgr0XKGYLyjHqWa2KQ=",
             "type": "makervault_collateralization_ratio",
             "args": {"ratio": "185.55", "op": "lt","vault_id": "456"}
            }],
          "message": ""
      }

   :resjson object result: An object containing all the watchers, including the ones that were added. The watchers follow the schema defined `above <watchers_schema_section_>`__.
   :statuscode 200: Watchers successfully added
   :statuscode 400: Provided JSON or data is in some way malformed. Or the same watcher already exists for this user in the DB.
   :statuscode 401: No user is currently logged in.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error
   :statuscode 502: Could not connect to or got unexpected response format from rotki server

Editing watchers
==================

.. http:patch:: /api/(version)/watchers

   .. note::
      This endpoint is only available for premium users

   Doing a PATCH on the watchers endpoint allows you to edit a number of watchers by identifier. If one of the identifier is not found, the whole method fails.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/watchers HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "watchers": [{
            "identifier": "6h3m7vRrLLOipwNmzhAVdo6FaGlr0XKGYLyjHqWa2KQ=",
            "type": "makervault_collateralization_ratio",
            "args": {"ratio": "200.5", "op": "gt", "vault_id": "24"}
            }, {
             "identifier": "7a4m7vRrLLOipwNmzhAVdo6FaGgr0XKGYLyjHqWa2KQ=",
             "type": "makervault_collateralization_ratio",
             "args": {"ratio": "185.55", "op": "lt","vault_id": "456"}
            }]
      }

   :reqjson list[object] watchers: A list of watcher to edit. As defined `here <watchers_schema_section>`__.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
            "identifier": "6h3m7vRrLLOipwNmzhAVdo6FaGlr0XKGYLyjHqWa2KQ=",
            "type": "makervault_collateralization_ratio",
            "args": {"ratio": "200.5", "op": "gt", "vault_id": "24"}
            }, {
             "identifier": "7a4m7vRrLLOipwNmzhAVdo6FaGgr0XKGYLyjHqWa2KQ=",
             "type": "makervault_collateralization_ratio",
             "args": {"ratio": "185.55", "op": "lt","vault_id": "456"}
            }],
          "message": ""
      }

   :resjson object result: An object containing all the watchers as defined `here <watchers_schema_section_>`__
   :statuscode 200: Watchers successfully edited
   :statuscode 400: Provided JSON or data is in some way malformed. Or a given identifier does not exist in the DB.
   :statuscode 401: No user is currently logged in.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error
   :statuscode 502: Could not connect to or got unexpected response format from rotki server

Deleting watchers
==================

.. http:delete:: /api/(version)/watchers

   .. note::
      This endpoint is only available for premium users

   Doing a DELETE on the watchers endpoint with a list of identifiers will delete either all or none of them.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/watchers HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"watchers": ["6h3m7vRrLLOipwNmzhAVdo6FaGlr0XKGYLyjHqWa2KQ", "92Jm7vRrLLOipwNXzhAVdo6XaGAr0XKGYLyjHqWa2KA"]}


   :reqjson list[string] watchers: A list of identifier of watchers to delete

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
            "identifier": "6h3m7vRrLLOipwNmzhAVdo6FaGlr0XKGYLyjHqWa2KQ=",
            "type": "makervault_collateralization_ratio",
            "args": {"ratio": "200.5", "op": "gt", "vault_id": "24"}
           }],
          "message": ""
      }

   :resjson object result: An object containing all the watchers after deletion. The watchers follow the schema defined `above <watchers_schema_section_>`__.
   :statuscode 200: Watchers successfully delete
   :statuscode 400: Provided JSON or data is in some way malformed. One of the identifiers  to remove did not exist.
   :statuscode 401: No user is currently logged in.
   :statuscode 403: Logged in user does not have premium.
   :statuscode 500: Internal rotki error
   :statuscode 502: Could not connect to or got unexpected response format from rotki server

Dealing with ignored assets
===========================

.. http:get:: /api/(version)/assets/ignored

   Doing a GET on the ignored assets endpoint will return a list of all assets that the user has set to have ignored.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/ignored HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["eip155:1/erc20:0xAf30D2a7E90d7DC361c8C4585e9BB7D2F6f15bc7", "eip155:1/erc20:0xBB9bc244D798123fDe783fCc1C72d3Bb8C189413"],
          "message": ""
      }

   :resjson list result: A list of asset names that are currently ignored.
   :statuscode 200: Assets successfully queried
   :statuscode 400: Provided JSON or data is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/assets/ignored

   Doing a PUT on the ignored assets endpoint will add new assets to the ignored assets list. Returns the new list with the added assets in the response.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/ignored HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"assets": ["eip155:1/erc20:0x6810e776880C02933D47DB1b9fc05908e5386b96"]}

   :reqjson list assets: A list of asset symbols to add to the ignored assets.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"successful":[],"no_action":["eip155:1/erc20:0x255Aa6DF07540Cb5d3d297f0D0D4D84cb52bc8e6"]},
          "message": ""
      }

   :resjson list successful: A list of asset identifiers that were added to the list of ignored assets.
   :resjson list no_action: A list of assets that were already ignored and no action was taken on them.
   :statuscode 200: Assets successfully added
   :statuscode 400: Provided JSON or data is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/assets/ignored

   Doing a DELETE on the ignored assets endpoint will remove the given assets from the ignored assets list. Returns the new list without the removed assets in the response.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/ignored HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"assets": ["eip155:1/erc20:0xBB9bc244D798123fDe783fCc1C72d3Bb8C189413"]}

   :reqjson list assets: A list of asset symbols to remove from the ignored assets.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"successful":[],"no_action":["ETH"]},
          "message": ""
      }

   :resjson list successful: A list of asset identifiers that were removed from the list of ignored assets.
   :resjson list no_action: A list of assets that weren't ignored and no action was taken on them.
   :statuscode 200: Assets successfully removed
   :statuscode 400: Provided JSON or data is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error


Excluding assets from current valuation
=======================================

An asset excluded from current valuation keeps its balances, history events, historical prices and accounting, but rotki stops looking up its current price. Current price queries return a zero price for it, attributed to the blockchain oracle, so it adds nothing to the current portfolio value. Only valuing the asset as a holding is skipped: a price quoted in an excluded asset, such as an NFT priced in it, or a pool token holding it, is still worked out normally.

.. http:get:: /api/(version)/assets/valuation_excluded

   Doing a GET on this endpoint returns the identifiers of the assets excluded from current valuation.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/valuation_excluded HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5"],
          "message": ""
      }

   :resjson list result: The identifiers of the assets excluded from current valuation.
   :statuscode 200: Assets successfully queried
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error

.. http:put:: /api/(version)/assets/valuation_excluded

   Doing a PUT on this endpoint excludes the given assets from current valuation. Fiat assets can not be excluded.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/valuation_excluded HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"assets": ["eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5"]}

   :reqjson list assets: The identifiers of the assets to exclude from current valuation.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"successful": ["eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5"], "no_action": []},
          "message": ""
      }

   :resjson list successful: The assets that were excluded from current valuation.
   :resjson list no_action: The assets that were already excluded, on which no action was taken.
   :statuscode 200: Assets successfully excluded
   :statuscode 400: Provided JSON or data is in some way malformed, an asset is unknown or an asset is fiat.
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/assets/valuation_excluded

   Doing a DELETE on this endpoint includes the given assets in current valuation again. Their cached current prices are dropped, so they are priced afresh. The identifiers are not checked against the asset database, so the exclusion of a since deleted asset can still be removed.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/valuation_excluded HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"assets": ["eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5"]}

   :reqjson list assets: The identifiers of the assets to include in current valuation again.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"successful": ["eip155:1/erc20:0xCFEAead4947f0705A14ec42aC3D44129E1Ef3eD5"], "no_action": []},
          "message": ""
      }

   :resjson list successful: The assets that are included in current valuation again.
   :resjson list no_action: The assets that were not excluded, on which no action was taken.
   :statuscode 200: Assets successfully included again
   :statuscode 400: Provided JSON or data is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 500: Internal rotki error


False positive in spam assets
==============================

.. http:post:: /api/(version)/assets/ignored/whitelist

   Doing a POST on this endpoint will mark the provided token as a false positive spam asset. This will remove it from the list of ignored assets, remove the spam value from the protocol field and add it to the list of false positives.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/ignored/whitelist HTTP/1.1
      Host: localhost:5042

      {"token": "eip155:1/erc20:0x6B3595068778DD592e39A122f4f5a5cF09C90fE2"}


  :reqjsonarr string token: The identifier of the evm token that will be marked as false positive

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Asset added to spam whitelist successfully.
  :statuscode 401: No user is currently logged in.
  :statuscode 500: Internal rotki error.

.. http:get:: /api/(version)/assets/ignored/whitelist

   Doing a GET on this endpoint will return a list of the assets that are whitelisted.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/ignored/whitelist HTTP/1.1
      Host: localhost:5042


  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"],
          "message": ""
      }

  :resjson bool result: list of the assets whitelisted.
  :statuscode 200: Assets listed successfully.
  :statuscode 409: No user is currently logged in.
  :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/assets/ignored/whitelist

   Doing a DELETE on this endpoint will remove the provided token from the list of false positives.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/ignored/whitelist HTTP/1.1
      Host: localhost:5042

      {"token": "eip155:1/erc20:0x6B3595068778DD592e39A122f4f5a5cF09C90fE2"}


  :reqjsonarr string token: The identifier of the evm token that will be removed from the false positive whitelist

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Asset removed from spam whitelist successfully.
  :statuscode 409: No user is currently logged in.
  :statuscode 500: Internal rotki error.


Toggle spam status of tokens
==================================

.. http:post:: /api/(version)/assets/spam

   Doing a POST on this endpoint will mark the provided tokens as spam. It will move each token to the list of ignored assets and remove it from the list of whitelisted tokens. Any protocol value that the token might have will be overwritten. Supports both EVM and Solana tokens.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/spam HTTP/1.1
      Host: localhost:5042

      {"tokens": ["eip155:1/erc20:0x6B3595068778DD592e39A122f4f5a5cF09C90fE2"]}


  :reqjsonarr list[string] tokens: The identifiers of the tokens that will be marked as spam. Accepts EVM token and Solana token identifiers.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Assets marked as spam successfully.
  :statuscode 401: No user is currently logged in.
  :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/assets/spam

   Doing a DELETE on this endpoint will remove the spam protocol from the token setting it to null. It will also remove the token from the list of ignored assets. Supports both EVM and Solana tokens.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/spam HTTP/1.1
      Host: localhost:5042

      {"token": "eip155:1/erc20:0x6B3595068778DD592e39A122f4f5a5cF09C90fE2"}


  :reqjsonarr string token: The identifier of the token that will be updated removing the protocol value of spam. Accepts EVM token and Solana token identifiers.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Asset updated correctly.
  :statuscode 401: No user is currently logged in.
  :statuscode 500: Internal rotki error.


Dealing with ignored actions
==============================

.. http:put:: /api/(version)/actions/ignored

   Doing a PUT on the ignored actions endpoint will add action identifiers for ignoring of history event type during accounting. Returns the list of all ignored action identifiers of history events after the addition.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/actions/ignored HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"data": ["Z231-XH23K"]}

   :reqjson list data: The data to ignore. For type "evm_transaction" it's an object with the following keys: ``"evm_chain"`` with the name of the evm chain the transaction happened in and ``"tx_hash"`` the string of the transaction hash to ignore. For all other types it's a list of strings representing the identifier of the action to ignore.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.
   :statuscode 200: Action ids successfully added
   :statuscode 400: Provided JSON or data is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 409: One of the action ids provided is already on the list.
   :statuscode 500: Internal rotki error

.. http:delete:: /api/(version)/actions/ignored

   Doing a DELETE on the ignored actions endpoint removes action ids from the list of actions of history event to be ignored during accounting.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/actions/ignored HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "data": ["ethereum-0x34d9887286d8c427e5bf18004c464d150190780e83e89a47906cc63a07267780", "jwonowifewe"]
      }

   :reqjson list data: As defined in ``PUT`` above.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.
   :statuscode 200: Action ids successfully removed
   :statuscode 400: Provided JSON or data is in some way malformed.
   :statuscode 401: User is not logged in.
   :statuscode 409: One of the action ids provided is not on the list.
   :statuscode 500: Internal rotki error


Querying general information
==============================

.. http:get:: /api/(version)/info

   Doing a GET on the info endpoint will return general information about rotki. Under the version key we get info on the current version of rotki. When ``check_for_updates`` is ``true`` if there is a newer version then ``"download_url"`` will be populated. If not then only ``"our_version"`` and ``"latest_version"`` will be. There is a possibility that latest version may not be populated due to github not being reachable. Also we return the data directory and other information.

   .. note::
      This endpoint also accepts parameters as query arguments.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/info HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"check_for_updates": true}

   :reqjson bool check_for_updates: If true will perform an external query to check the latest version available and get the download link.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
                "version": {
                        "our_version": "1.0.3",
                        "latest_version": "1.0.4",
                        "download_url": "https://github.com/rotki/rotki/releases/tag/v1.0.4"
                },
                "data_directory": "/home/username/.local/share/rotki/data",
                "log_level": "DEBUG",
                "accept_unauthenticated_api": false,
                "session_auth": false,
                "backend_default_arguments": {
                        "max_logfiles_num": 3,
                        "max_size_in_mb_all_logs": 300,
                        "sqlite_instructions": 100000
                }
        },
        "message": ""
      }

   :resjson str our_version: The version of rotki present in the system
   :resjson str latest_version: The latest version of rotki available
   :resjson str download_url: URL link to download the latest version
   :resjson str data_directory: The rotki data directory
   :resjson str log_level: The log level used in the backend. Can be ``DEBUG``, ``INFO``, ``WARN``, ``ERROR`` or ``CRITICAL``.
   :resjson bool accept_unauthenticated_api: A boolean indicating if the backend process was given the ``ROTKI_ACCEPT_UNAUTHENTICATED_API`` environment variable, by which the operator acknowledges that the API is reachable without authentication: https://github.com/rotki/rotki/issues/5176. This replaces the retired ``accept_docker_risk``/``ROTKI_ACCEPT_DOCKER_RISK`` pair, which is no longer read.
   :resjson bool session_auth: A boolean indicating whether the deployment runs behind session-cookie authentication, which is the case when the backend process is given the ``ROTKI_SESSION_KEY`` environment variable. When true the API rejects requests without a valid session cookie, so there is no unauthenticated exposure to acknowledge.
   :resjson object backend_default_arguments: A mapping of backend arguments to their default values so that the frontend can know about them.

   :statuscode 200: Information queried successfully
   :statuscode 500: Internal rotki error


Sending a Ping
====================

.. http:get:: /api/(version)/ping

   Doing a GET on the ping endpoint will return true. It serves as a very fast way to check the connection to the API and that everything necessary for other calls has initialized.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/ping HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.

   :statuscode 200: Ping successful
   :statuscode 500: Internal rotki error

Data imports
=============

.. http:put:: /api/(version)/import
.. http:post:: /api/(version)/import

   Doing a PUT on the data import endpoint will facilitate importing data from external sources. The arguments are the source of data import and the filepath to the data for importing.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   .. note::
      If you want to provide a stream of data instead of a path, you can call POST on this endpoint and provide the stream in the ``file`` form field.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/import HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"source": "cointracking", "file": "/path/to/data/file", "timestamp_format": "%d/%m/%Y %H:%M:%S", "timezone": "Europe/Madrid"}

   :reqjson str source: The source of the data to import. Valid values are ``"cointracking"``, ``"cryptocom"``, ``"blockfi_transactions"``, ``"blockfi_trades"``, ``"nexo"``,  ``"shapeshift_trades"``, ``"uphold_transactions"``, ``"bitmex_wallet_history"``, ``"bisq_trades"``, ``"binance"``, ``"rotki_events"``, ``"rotki_trades"``, ``"bitcoin_tax"``, ``"bitstamp"``, ``"bittrex"``, ``"kucoin"``, ``"blockpit"``.
   :reqjson str file: The filepath to the data for importing
   :reqjson str timestamp_format: Optional. Custom format to use for dates in the CSV file. Should follow rules at `Datetime docs <https://docs.python.org/3/library/datetime.html#strftime-and-strptime-format-codes>`__.
   :reqjson str timezone: Optional. IANA timezone name to use for dates in the CSV file that do not include timezone information. Defaults to ``"UTC"``. Example: ``"Europe/Madrid"``.
   :reqjson object location_mappings: Optional. Only for ``"rotki_events"`` and ``"rotki_trades"``, whose rows name their location. Maps values of the ``Location`` column to location identifiers, for values that do not resolve by themselves. Keys are trimmed; use ``{"": "external"}`` to map empty or whitespace-only locations to External. Destinations must still be active, assignable locations. A multipart POST sends it as a JSON string. See `Check the locations of an import`_ for how values resolve.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: The result field in this response is a simple boolean value indicating success or failure.
   :statuscode 200: Data imported. Check user messages for warnings.
   :statuscode 400: Provided JSON or data is in some way malformed, or a mapping points at a location data can not be assigned to.
   :statuscode 409: User is not logged in, or a location value of the file is unknown or ambiguous and not mapped. Nothing is imported then, and the result holds ``locations`` exactly like `Check the locations of an import`_.
   :statuscode 500: Internal rotki error

Check the locations of an import
================================

.. http:put:: /api/(version)/import/preflight
.. http:post:: /api/(version)/import/preflight

   Doing a PUT on this endpoint with the same ``source`` and ``file`` as an import reports what every distinct value of the file's ``Location`` column resolves to, before importing it. Only ``"rotki_events"`` and ``"rotki_trades"`` files have such a column; for other sources the list is empty. A POST takes the file as a multipart upload instead.

   A value resolves in this order: a location identifier, a saved location alias, then the case-insensitive name of exactly one location. Only locations data can be assigned to count, so ``total`` and archived locations never match. A value matching the names of several locations is ambiguous and never resolves on its own. A value no rule resolves used to be imported at ``external``; it now has to be mapped.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/import/preflight HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"source": "rotki_events", "file": "/path/to/events.csv", "location_mappings": {"luno": "external"}}

   :reqjson str source: The source of the data, as for the import
   :reqjson str file: The file to check
   :reqjson object location_mappings: Optional. Mappings to check together with the file, as for the import

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"locations": [
              {"value": "ING", "status": "ambiguous", "location": null, "candidates": ["custom:1b0c...", "custom:9f3e..."]},
              {"value": "kraken", "status": "resolved", "location": "kraken", "candidates": []},
              {"value": "luno", "status": "resolved", "location": "external", "candidates": []},
              {"value": "My old exchange", "status": "unresolved", "location": null, "candidates": []}
          ]},
          "message": ""
      }

   :resjson list locations: One entry per distinct value, sorted by value. ``status`` is ``resolved`` (``location`` is where its rows go), ``ambiguous`` (``candidates`` are the locations with that name) or ``unresolved``.
   :statuscode 200: Locations checked
   :statuscode 400: Provided JSON or file is malformed, or a mapping points at a location data can not be assigned to
   :statuscode 401: No user is logged in
   :statuscode 500: Internal rotki error

ERC20 token info
====================

.. http:get:: /api/(version)/blockchains/evm/erc20details

   Doing a GET to this endpoint will return basic information about a token by calling the ``decimals/name/symbol`` methods.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.


   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/evm/erc20details HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"address": "0x6B175474E89094C44Da98b954EedeAC495271d0F", "evm_chain": "optimism"}

   :reqjson str address: The checksummed address of a contract
   :reqjson str evm_chain: The name of the evm chain to check for token info e.g. ``"ethereum"``, ``"optimism"`` etc.
   :reqjson bool async_query: A boolean denoting whether the query should be made asynchronously or not. Missing defaults to false.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
             "decimals": 18,
             "symbol": "DAI",
             "name": "Dai Stablecoin"
           },
          "message": ""
      }

   :resjson object result: The result field in this response is a object with a minimum of one attribute.
   :resjson int decimals: Number of decimals for the requested contract. ``null`` if this information is not available on chain.
   :resjson str symbol: Symbol for the requested contract. ``null`` if this information is not available on chain.
   :resjson str name: Name for the requested contract. ``null`` if this information is not available on chain.
   :resjson str message: Empty string if there is no issues with the contract, for example, it not existing on the chain.
   :statuscode 200: No critical error found.
   :statuscode 409: There is an error with the address.
   :statuscode 500: Internal rotki error.

All Binance markets
======================

.. http:get:: /api/(version)/exchanges/binance/pairs

   Doing a GET to this endpoint will return all the market pairs available at binance.

   .. note::
      This endpoint will only return information if either Binance or Binance US are configured

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchanges/binance/pairs?location=binance HTTP/1.1
      Host: localhost:5042


   :query string location: Either ``binance`` or ``binanceus`` locations. This argument will filter the result based on the exchange type.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["BTCUSD", "ETHUSD", "XRPUSD"],
          "message": ""
      }

   :statuscode 200: Pairs successfully queried
   :statuscode 502: Failed to query pairs from the binance API and the database.

User selected Binance markets
================================

.. http:get:: /api/(version)/exchanges/binance/pairs/(connection identifier)

   Doing a GET to this endpoint will return the market pairs that the user has selected to be queried by a binance or binance US connection.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchanges/binance/pairs/c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": ["BTCUSD", "ETHUSD"],
          "message": ""
      }


Start of the Binance history
============================

.. http:get:: /api/(version)/exchanges/binance/history-start

   Doing a GET on this endpoint returns the timestamp from which a new Binance connection should query its history: the end of the latest Binance CSV import, or the current time if there was none.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/exchanges/binance/history-start HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": 1600000000,
          "message": ""
      }

   :resjson int result: The suggested start timestamp.

   :statuscode 200: Timestamp successfully returned.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Querying  NFTs
==============

.. http:get:: /api/(version)/nfts

   .. note::
      This endpoint also accepts parameters as query arguments.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a GET on the NFTs endpoint returns the NFTs that the tracked addresses held on chain in the last balance query. Names and images come from the metadata that the contract of each NFT links to, which is fetched if it is not known yet. It is not fetched for spam and ignored NFTs, nor from the domains that the settings ``nft_media_policy`` and ``nft_media_whitelist`` don't allow. If there is an API key for OpenSea, prices come from there, as well as the names and images that are still missing.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/nfts HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false, "ignore_cache": true}

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :param bool ignore_cache: Boolean denoting whether to ignore the cache for this query or not.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "addresses": {
            "0xeE3766e4F996DC0e0F8c929954EAAFef3441de87": [
              {
                "token_identifier": "_nft_0x31385d3520bCED94f77AaE104b406994D8F2168C_8636",
                "name": "BASTARD GAN PUNK V2 #8636",
                "background_color": null,
                "image_url": "ipfs://QmPbxeGcXhYQQNgsC6a36dDyYUcHgMLnGKnF8pVFmGsvqi/8636.png",
                "external_link": null,
                "permalink": "https://etherscan.io/nft/0x31385d3520bCED94f77AaE104b406994D8F2168C/8636",
                "price_in_asset": "0.025",
                "price_asset": "ETH",
                "price": "250",
                "price_source": "opensea_last_sale",
                "amount": "1",
                "collection": {
                  "address": "0x31385d3520bCED94f77AaE104b406994D8F2168C",
                  "name": "BASTARD GAN PUNKS V2"
                },
                "blocked_domain": null
              }
            ]
          },
          "collections": [
            {
              "address": "0x31385d3520bCED94f77AaE104b406994D8F2168C",
              "name": "BASTARD GAN PUNKS V2",
              "owner": "0xeE3766e4F996DC0e0F8c929954EAAFef3441de87",
              "nfts": 3,
              "shown": 1,
              "value": "750"
            }
          ],
          "entries_found": 95,
          "entries_limit": 500
        },
        "message": ""
      }


   :resjson object addresses: A mapping of ethereum addresses to list of owned NFTs. Without premium these are the ``entries_limit`` most valuable ones.
   :resjson list collections: What each address holds of each collection, counting also the NFTs that are not in ``addresses`` without premium. A collection is the contract of its NFTs.
   :resjson string address: The contract of the collection, for an entry of ``collections``.
   :resjson string owner: The address that holds the NFTs, for an entry of ``collections``.
   :resjson int nfts: How many NFTs of the collection the owner holds. An ERC1155 token counts once, whatever its amount.
   :resjson int shown: How many of those NFTs are in ``addresses``.
   :resjson string value: The price times the amount of all those NFTs, in the user's preferred currency.
   :resjson int entries_found: The number of NFTs that the addresses hold. Without premium it can be more than the ones in ``addresses``, which are up to ``entries_limit``.
   :resjson int entries_limit: The free limit for NFTs.
   :resjson string token_identifier: The identifier of the NFT, which for an ERC1155 token also has its owner.
   :resjson string background_color: Always null.
   :resjson string image_url: [Optional]. Link to the image of the NFT. Can be Null. It can be an ``ipfs://`` link, and for an image that is stored on chain it is ``stored:<file_name>``, which is at ``/nfts/images/<file_name>``.
   :resjson string name: [ Optional] The name of the NFT. Can be Null.
   :resjson string external_link: Always null, since the creator of the NFT chooses it and it can lead to a scam.
   :resjson string permalink: A link to the NFT in etherscan.
   :resjson string blocked_domain: [Optional]. The domain that has the metadata of the NFT, if the settings don't allow to contact it. Null otherwise.
   :resjson string price_in_asset: The last known price of the NFT in `price_asset`. Can be zero.
   :resjson string price_asset: The identifier of the asset used for `price_in_asset`.
   :resjson string price: The last known price of the NFT in the user's preferred currency. Can be zero.
   :resjson string price_source: Where a price that the user did not set comes from: ``"opensea_last_sale"`` for the last sale of the NFT on OpenSea, ``"opensea_floor"`` for the floor price of its collection on OpenSea (the higher of the two is used when OpenSea has both), ``"opensea"`` for a price of OpenSea saved before rotki knew which of the two it was, or ``"floor"`` for the floor price of the NFT's collection on CoinGecko, which an ERC721 NFT gets if it has no manual price and OpenSea has none for it. Null for a manual price or no price.
   :resjson string amount: How many of the NFT the address holds. More than one only for an ERC1155 token. The prices are of one.
   :resjson object collection: The ``address`` of the contract of the NFT and its ``name``, which can be null.
   :statuscode 200: NFTs successfully queried
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: nft module is not activated.
   :statuscode 500: Internal rotki error


Get the image of an NFT that is stored on chain
===============================================

.. http:get:: /api/(version)/nfts/images/<file_name>

   Doing a GET on this endpoint returns the image of an NFT whose metadata has the image itself instead of a link to it. The file name is the one after ``stored:`` in the ``image_url`` of the NFT. If successful, responses include an `ETag` header for caching.

   **Example Request**

    .. http:example:: curl wget httpie python-requests

      GET /api/1/nfts/images/4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945.svg HTTP/1.1
      Host: localhost:5042

   :param str file_name: The name of the file.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: image/svg+xml
      Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; sandbox

   :statuscode 200: The image was successfully found and returned.
   :statuscode 304: The image has not changed. This is returned if the given `If-Match` or `If-None-Match` header match the `ETag` of the previous response.
   :statuscode 400: Invalid file name.
   :statuscode 401: User is not logged in.
   :statuscode 404: There is no such image.


Show NFT Balances
=======================

.. http:get:: /api/(version)/nfts/balances

   .. note::
      This endpoint also accepts parameters as query arguments.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Doing a GET on the NFTs balances endpoint returns the NFTs that the tracked addresses held on chain in the last balance query. With ``ignore_cache`` the prices of OpenSea are updated if there is an API key for it, any NFTs it knows that are new are checked on chain, and missing names and images are fetched. The price of each NFT is the one that the balances use for its token.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/nfts/balances HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false, "ignore_cache": false, "offset": 3, "limit": 1}

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not
   :param bool ignore_cache: Boolean denoting whether to ignore the cache for this query or not.
   :reqjson list[string][optional] owner_addresses: A list of evm addresses. If provided, only nfts owned by these addresses will be returned.
   :reqjson string[optional] name: Optional nfts name to filter by.
   :reqjson string[optional] collection_name: Optional nfts collection_name to filter by.
   :reqjson string[optional] ignored_assets_handling: A flag to specify how to handle ignored assets. Possible values are `'none'`, `'exclude'` and `'show_only'`. You can write 'none' in order to not handle them in any special way (meaning to show them too). This is the default. You can write 'exclude' if you want to exclude them from the result. And you can write 'show_only' if you want to only see the ignored assets in the result.
   :reqjson int limit: This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson list[string][optional] order_by_attributes: This is the list of attributes of the nft by which to order the results. By default we sort using ``name``.
   :reqjson list[bool][optional] ascending: Should the order be ascending? This is the default. If set to false, it will be on descending order.
   :reqjson string[optional] lps_handling: A flag to specify how to handle LP NFTs. Possible values are `'all_nfts'` (default), `'only_lps'` and `'exclude_lps'`. You can use 'only_lps' if you want to only include LPs NFTs in the result or you can use 'exclude_lps' if you want NFTs not marked as LP positions.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

        {
            "result": {
                "entries": [
                  {
                    "id": "unique id",
                    "amount": "1",
                    "name": "a name",
                    "collection_name": "A collection name",
                    "manually_input": true,
                    "price_source": null,
                    "price_asset": "ETH",
                    "price_in_asset": "1",
                    "price": "2501.15",
                    "image_url": "https://storage.opensea.io/files/305952feb5321a50d5d4f6ab6c16da1f.mov",
                    "is_lp": false
                  }, {
                    "id": "unique id 2",
                    "amount": "2",
                    "name": null,
                    "collection_name": "A collection name",
                    "manually_input": false,
                    "price_source": "opensea_last_sale",
                    "price_asset": "USD",
                    "price_in_asset": "150.55",
                    "price": "150.55",
                    "image_url": "https://lh3.googleusercontent.com/xJpOAw7P96jdPgs91w7ZQMTq91tvcCva4J2RYHh7LjFufod_UP9FE0bVjhp1cYpbx2p1qFFj2NDFf3oS0eEcNI3L5w",
                    "is_lp": true
                  }
                ],
                "entries_found": 2,
                "entries_total": 10,
                "total_value": "2802.25"
            },
            "message": ""
        }


   :resjson object entries: A list of nfts balances. ``amount`` is the number of units held, which can only be more than one for an ERC1155 token, and the prices are for a single unit. ``name`` can also be null. ``collection_name`` can be null if nft does not have a collection. ``price_source`` is ``"opensea_last_sale"``, ``"opensea_floor"``, ``"opensea"`` or ``"floor"`` for a price that the user did not set, as for the NFTs of the gallery, and null otherwise.
   :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
   :resjson int entries_total: The number of total entries ignoring all filters.
   :resjson int total_value: Total value (in user's preferred currency) of the nfts in the filter, counting all units of each.
   :statuscode 200: NFT balances successfully queried
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: User is not logged in.
   :statuscode 409: nft module is not activated.
   :statuscode 500: Internal rotki error


Querying database information
=================================

.. http:get:: /api/(version)/database/info


   Doing a GET on the database information will query information about the global database. If a user is logged in it will also query info on the user's DB and potential backups.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/database/info HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "globaldb": {"globaldb_assets_version": 10, "globaldb_schema_version": 2},
              "userdb": {
                  "info": {
                      "filepath": "/home/username/.local/share/rotki/data/user/rotkehlchen.db",
                      "size": 5590482,
                      "version": 30
                  },
                  "backups": [{
                      "size": 323441, "time": 1626382287, "version": 27
                  }, {
                      "size": 623441, "time": 1623384287, "version": 24
                  }]
              }
          },
          "message": ""
      }

   :resjson object globaldb: An object with information on the global DB
   :resjson int globaldb_assets_version: The version of the global database's assets.
   :resjson int globaldb_schema_version: The version of the global database's schema.
   :resjson object userdb: An object with information on the currently logged in user's DB. If there is no currently logged in user this is an empty object.
   :resjson object info: Under the userdb this contains the info of the currently logged in user. It has the path to the DB file, the size in bytes and the DB version.
   :resjson list backups: Under the userdb this contains the list of detected backups (if any) for the user db. Each list entry is an object with the size in bytes of the backup, the unix timestamp in which it was taken and the user DB version.
   :statuscode 200: Data were queried successfully.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Creating a database backup
=================================

.. http:put:: /api/(version)/database/backups


   Doing a PUT on the database backups endpoint will immediately create a backup of the current user's database.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/database/backups HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": "/path/to/created/1633042045_rotkehlchen_db_v28.backup",
          "message": ""
      }

   :resjson string result: The full path of the newly created database backup

   :statuscode 200: Backup was created successfully.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Failure to create the DB backup.
   :statuscode 500: Internal rotki error.

Deleting a database backup
=================================

.. http:delete:: /api/(version)/database/backups


   Doing a DELETE on the database backups endpoint with the backup filepath will delete it.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/database/backups HTTP/1.1
      Host: localhost:5042

      {"file": "/path/to/created/1633042045_rotkehlchen_db_v28.backup"}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: True for success

   :statuscode 200: Backup was deleted successfully.
   :statuscode 400: The given filepath does not exist
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Failure to delete the backup or the requested file to delete is not in the user's data directory.
   :statuscode 500: Internal rotki error.

Downloading a database backup
=================================

.. http:get:: /api/(version)/database/backups


   Doing a GET on the database backups endpoint with the backup filepath will download it.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/database/backups HTTP/1.1
      Host: localhost:5042

      {"file": "/path/to/created/1633042045_rotkehlchen_db_v28.backup"}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/octet-stream


   :statuscode 200: Backup was downloaded successfully.
   :statuscode 400: The given filepath does not exist
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Failure to download the backup or the requested file to download is not in the user's data directory.
   :statuscode 500: Internal rotki error.

Location tree
=============

Locations form a tree rooted at ``total``. rotki ships the built-in locations, which can not be modified. Users can add custom locations below any active location, including below a built-in leaf. A custom location identifier looks like ``custom:<uuid>``, is generated by the backend and never changes, while its name can. Identifiers in the URLs below must be URL encoded (for example ``evm%20chains``).

.. http:get:: /api/(version)/locations

   Returns every location of the tree, archived ones included.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/locations HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [{
              "identifier": "ethereum",
              "name": "Ethereum Mainnet",
              "parent_identifier": "evm chains",
              "is_builtin": true,
              "is_active": true,
              "icon": null,
              "image": "ethereum.svg"
          }, {
              "identifier": "custom:550e8400-e29b-41d4-a716-446655440000",
              "name": "ING",
              "parent_identifier": "banks",
              "is_builtin": false,
              "is_active": true,
              "icon": "lu-landmark",
              "image": null
          }],
          "message": ""
      }

   :resjsonarr string identifier: The immutable identifier of the location.
   :resjsonarr string name: The display name. Unique among the location's siblings, ignoring case.
   :resjsonarr string parent_identifier: The parent location. ``null`` only for ``total``.
   :resjsonarr bool is_builtin: Whether rotki ships the location. Built-in locations can not be modified.
   :resjsonarr bool is_active: False for an archived location. Archived locations keep their data but should not be offered for new data.
   :resjsonarr string icon: Optional name of an icon of the frontend icon library.
   :resjsonarr string image: Optional image. For a built-in location the name of an image packaged with the frontend. For a custom location the name of its uploaded image, served by ``/locations/<identifier>/image``. The name changes whenever the image is replaced. An image takes precedence over an icon.
   :statuscode 200: Locations successfully queried.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:post:: /api/(version)/locations

   Creates a custom location.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/locations HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"name": "ING", "parent_identifier": "banks", "icon": "lu-landmark"}

   :reqjson string name: The display name.
   :reqjson string parent_identifier: The active location to create it below.
   :reqjson string icon: Optional. The name of an icon of the frontend icon library, such as ``lu-landmark``.
   :resjson object result: The created location, in the format of ``GET /locations``.
   :statuscode 200: Location created.
   :statuscode 400: Invalid input, the parent does not exist or is archived, or a sibling already has the name.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:patch:: /api/(version)/locations/(identifier)

   Renames, moves, changes the icon of, archives or unarchives a custom location. Only the given fields change. Moving a location changes where its history is aggregated, so a client can first send the edit with ``dry_run`` to show the old and new paths before committing it.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/locations/custom:550e8400-e29b-41d4-a716-446655440000 HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"parent_identifier": "other", "dry_run": true}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "location": {"identifier": "custom:550e8400-e29b-41d4-a716-446655440000", "name": "ING", "parent_identifier": "other", "is_builtin": false, "is_active": true, "icon": "lu-landmark", "image": null},
              "old_path": ["Total", "Banks", "ING"],
              "new_path": ["Total", "Other", "ING"]
          },
          "message": ""
      }

   :reqjson string name: Optional. The new display name.
   :reqjson string parent_identifier: Optional. The new parent. It can not be the location itself or one of its descendants.
   :reqjson string icon: Optional. The new icon name, or ``null`` to remove the icon.
   :reqjson bool is_active: Optional. False archives the location, which requires its children to be archived first. An active location can not be below an archived one.
   :reqjson bool dry_run: Optional, default false. If true the edit is only checked and nothing is saved.
   :resjson object location: The location after the edit.
   :resjson list[string] old_path: The display names from the root to the location before the edit.
   :resjson list[string] new_path: The display names from the root to the location after the edit.
   :statuscode 200: Location edited, or the dry run found the edit valid.
   :statuscode 400: The location is built-in or the edit breaks a tree rule.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The location does not exist.
   :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/locations/(identifier)

   Deletes a custom location that has no children and no data, together with its uploaded image. Archive a location that is still used instead.

   :statuscode 200: Location deleted.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The location does not exist.
   :statuscode 409: The location is built-in, has children or is used by data.
   :statuscode 500: Internal rotki error.

.. http:get:: /api/(version)/locations/(identifier)/usage

   Returns what prevents deleting a location.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": {"usage": {"history_events": 12, "children": 1}, "deletable": false}, "message": ""}

   :resjson object usage: Number of rows directly using the location per table, and its number of children under ``children``. Only non zero counts are listed.
   :resjson bool deletable: Whether the location can be deleted. Built-in locations never can.
   :statuscode 200: Usage successfully queried.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The location does not exist.
   :statuscode 500: Internal rotki error.

.. http:post:: /api/(version)/locations/(identifier)/image

   Uploads or replaces the image of a custom location as a multipart ``file`` field. Accepted file types are the ones of custom asset icons: ``.png``, ``.svg``, ``.jpeg``, ``.jpg`` and ``.webp``. Paths on the backend's filesystem and remote URLs are not accepted.

   :resjson string image: The name of the stored image, also returned as ``image`` by ``GET /locations``.
   :statuscode 200: Image stored.
   :statuscode 400: Unsupported file type, or the location is built-in.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The location does not exist.
   :statuscode 409: The image could not be stored.
   :statuscode 500: Internal rotki error.

.. http:get:: /api/(version)/locations/(identifier)/image

   Returns the uploaded image of a custom location, with an ``ETag`` so that a request with a matching ``If-None-Match`` header gets ``304``.

   :statuscode 200: The image.
   :statuscode 304: The image did not change.
   :statuscode 404: The location has no uploaded image.

.. http:delete:: /api/(version)/locations/(identifier)/image

   Removes the uploaded image of a custom location, which then shows its icon or the generic location icon.

   :statuscode 200: Image removed.
   :statuscode 400: The location is built-in.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The location does not exist.
   :statuscode 500: Internal rotki error.

Location aliases
================

.. http:get:: /api/(version)/locations/aliases

   Doing a GET on this endpoint returns every location alias. An alias is another name a location is known by in imported files, such as a bank's name in its CSV export. It resolves imported values to its location after exact identifiers and before names, see `Check the locations of an import`_.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": [{"alias": "ING Diba", "location_identifier": "custom:1b0c..."}], "message": ""}

   :statuscode 200: Aliases returned
   :statuscode 401: No user is logged in

.. http:put:: /api/(version)/locations/aliases

   Doing a PUT on this endpoint makes an alias resolve to a location, replacing the location it resolved to before. Aliases compare case-insensitively and are deleted with their location.

   :reqjson str alias: The alias
   :reqjson str location_identifier: The location, one data can be assigned to
   :statuscode 200: Alias saved
   :statuscode 400: The alias is empty or the location is the total, archived or does not exist
   :statuscode 401: No user is logged in

.. http:delete:: /api/(version)/locations/aliases

   Doing a DELETE on this endpoint removes an alias.

   :reqjson str alias: The alias
   :statuscode 200: Alias removed
   :statuscode 404: The alias does not exist
   :statuscode 401: No user is logged in

Get associated locations
========================

.. http:get:: /api/(version)/locations/associated

   Doing a GET on this endpoint will return the locations where the user has information: locations of history events and margin positions, and locations of connected exchanges and banks. ``locations`` lists only the locations the data is directly assigned to. ``ancestors`` lists the further locations needed to display their paths in the location tree. A parent is not directly used merely because one of its descendants is.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/locations/associated HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "locations": ["ethereum", "kraken", "nexo"],
              "ancestors": ["blockchain", "evm chains", "exchanges", "total"]
          },
          "message": ""
      }

   :resjson list[string] locations: Identifiers of the locations data is directly assigned to.
   :resjson list[string] ancestors: Identifiers of every further ancestor of those locations.
   :statuscode 200: Locations successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Other error. Check error message for details.
   :statuscode 500: Internal Rotki error


Get location labels
========================

.. http:get:: /api/(version)/locations/labels

   Doing a GET on this endpoint will return a list of all unique location labels with their corresponding locations from the user's history events. Results are ordered with the most frequently occurring labels first.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/locations/labels HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {
                  "location_label": "0x616B71067BE19BdbdBea3600Db0626859Ff25A75",
                  "location": "ethereum"
              },
              {
                  "location_label": "Kraken 1",
                  "location": "kraken"
              },
              {
                  "location_label": "Binance Account",
                  "location": "binance"
              }
          ],
          "message": ""
      }

   :resjsonarr string location_label: A unique location label from the history events. An account address, exchange name, etc.
   :resjsonarr string location: The location of events with this label.

   :statuscode 200: Location labels successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Other error. Check error message for details.
   :statuscode 500: Internal Rotki error


 Lido CSM staking
 =================

.. http:get:: /api/(version)/lido-csm/node-operators

   Return the list of tracked Lido Community Staking Module (CSM) node operators.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/lido-csm/node-operators HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {
                  "address": "0xbB8311c7bAD518f0D8f907Cad26c5CcC85a06dC4",
                  "node_operator_id": 7,
                  "staking_module_id": 3,
                  "metrics": {
                      "operatorType": {"id": 0, "label": "Permissionless"},
                      "bond": {"current": "1.5", "required": "2.0", "claimable": "0.2"},
                      "keys": {"totalDeposited": 64},
                      "rewards": {"pending": "0.15"}
                  }
              }
          ],
          "message": ""
      }

   :resjson list result: Tracked node operator entries.
   :resjson string result[].address: Checksummed Ethereum address.
   :resjson int result[].node_operator_id: Node operator identifier.
   :resjson int result[].staking_module_id: Lido StakingRouter id of the module the operator belongs to. ``3`` is the original CSM and ``5`` is CSM 0x02.
   :resjson object result[].metrics: Cached metrics for the node operator (may be ``null``).
   :statuscode 200: Query succeeded.

.. http:put:: /api/(version)/lido-csm/node-operators

   Add a new tracked Lido CSM node operator. The backend persists the association and attempts to compute metrics immediately. The provided address must already be registered as an Ethereum blockchain account in ``/api/(version)/blockchains/accounts``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/lido-csm/node-operators HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript
      Content-Type: application/json;charset=UTF-8

      {
          "address": "0xbB8311c7bAD518f0D8f907Cad26c5CcC85a06dC4",
          "node_operator_id": 7
      }

   :reqjson string address: Checksummed Ethereum address that owns the node operator. It must be registered as an Ethereum EVM account.
   :reqjson int node_operator_id: Non-negative node operator identifier. Identifiers are numbered per staking module.
   :reqjson int staking_module_id: Optional Lido StakingRouter id of the operator's module. ``3`` for the original CSM (default) or ``5`` for CSM 0x02.
   :statuscode 200: Node operator stored and metrics computed when possible.
   :statuscode 400: Malformed payload.
   :statuscode 409: Address is not registered as an Ethereum EVM account or node operator already tracked.
   :statuscode 502: Operator stored but metrics could not be fetched from the blockchain.

.. http:delete:: /api/(version)/lido-csm/node-operators

   Remove a tracked node operator.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/lido-csm/node-operators HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript
      Content-Type: application/json;charset=UTF-8

      {
          "address": "0xbB8311c7bAD518f0D8f907Cad26c5CcC85a06dC4",
          "node_operator_id": 7
      }

   :reqjson string address: Address that owns the node operator.
   :reqjson int node_operator_id: Identifier to remove.
   :reqjson int staking_module_id: Optional Lido StakingRouter id of the operator's module. ``3`` (default) or ``5``.
   :statuscode 200: Node operator removed.
   :statuscode 400: Malformed payload.
   :statuscode 409: Node operator not found.

.. http:post:: /api/(version)/lido-csm/metrics

   Recompute metrics for all tracked node operators and return the refreshed entries.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/lido-csm/metrics HTTP/1.1
      Host: localhost:5042
      Accept: application/json, text/javascript

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": [
              {
                  "address": "0xbB8311c7bAD518f0D8f907Cad26c5CcC85a06dC4",
                  "node_operator_id": 7,
                  "staking_module_id": 3,
                  "metrics": {
                      "operatorType": {"id": 0, "label": "Permissionless"},
                      "bond": {"current": "1.6", "required": "2.0", "claimable": "0.2"},
                      "keys": {"totalDeposited": 64},
                      "rewards": {"pending": "0.05"}
                  }
              }
          ],
          "message": ""
      }

   :resjson list result: Updated node operator entries.
   :statuscode 200: Metrics refreshed successfully.
   :statuscode 500: Refresh failed; see message for details.
   :statuscode 502: Refresh partially succeeded but at least one operator's metrics failed to update.


Staking events
==============

.. http:post:: /api/(version)/staking/kraken

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   .. note::
      This endpoint also accepts parameters as query arguments.

   Doing a POST on this endpoint will return all staking events for the desired location. At the moment
   the only valid location is kraken. If the retrieval of new information fails the information at the
   database will be returned

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/staking/kraken HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1451606400, "to_timestamp": 1571663098, "only_cache": false}

   :reqjson int limit: Optional. This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson list[string] order_by_attributes: Optional. This is the list of attributes of the history by which to order the results. If none is given 'timestamp' is assumed. Valid values are: ['timestamp', 'location', 'amount'].
   :reqjson list[bool] ascending: Optional. False by default. Defines the order by which results are returned depending on the chosen order by attribute.
   :reqjson int from_timestamp: The timestamp from which to query. Can be missing in which case we query from 0.
   :reqjson int to_timestamp: The timestamp until which to query. Can be missing in which case we query until now.
   :reqjson bool only_cache: Optional.If this is true then the equivalent exchange/location is not queried, but only what is already in the DB is returned.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "entries": [
                {
                    "event_type": "unstake asset",
                    "asset": "ETH2",
                    "timestamp": 1636740198,
                    "location": "kraken",
                    "amount": "0.0600000000"
                },
                {
                  "event_type": "get reward",
                  "asset": "ETH2",
                  "timestamp": 1636864588,
                  "location": "kraken",
                  "amount": "0.0000103220"
                },
                {
                    "event_type": "stake asset",
                    "asset": "ETH",
                    "timestamp": 1636738550,
                    "location": "kraken",
                    "amount": "0.0600000000"
                }
              ],
              "entries_found": 3,
              "entries_total": 3,
              "entries_limit": -1,
              "total_value": "0.02",
              "assets": ["ETH2", "ETH"],
              "received": [
                  {
                      "asset": "ETH2",
                      "amount": "0.0000103220",
                      "value": "0.21935353362"
                  }
              ]
          },
          "message": ""
      }

   :resjsonarr int timestamp: The timestamp at which the event occurred
   :resjsonarr string location: A valid location at which the event happened
   :resjsonarr string amount: The amount related to the event
   :resjsonarr string asset: Asset involved in the event
   :resjsonarr string event_type: Type of event. Can be `reward`, `deposit asset` or  `remove asset`.
   :resjsonarr string message: It won't be empty if the query to external services fails for some reason.
   :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
   :resjson int entries_limit: The limit of entries if free version. -1 for premium.
   :resjson int entries_total: The number of total entries ignoring all filters.
   :resjsonarr string total_value: Sum of the value for the assets received computed at the time of acquisition of each event in the user's main currency.
   :resjson list[string] assets: Assets involved in events ignoring all filters.
   :resjson list[object] received: Assets received with the total amount received for each asset and the aggregated value at time of acquisition in the user's main currency.

   :statuscode 200: Events are successfully returned
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in.
   :statuscode 409: Kraken is not active or some parameter for filters is not valid.
   :statuscode 500: Internal rotki error


Export assets added by the user
===============================

.. http:put:: /api/(version)/assets/user

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   Calling this endpoint with PUT will create a zip file with the assets that are not included by default with vanilla rotki. If a destination folder is provided, the file is saved there and the result is ``true``. If no destination folder is provided, the result contains a ``file_path`` that can be used to download the file via the ``/assets/user/download`` endpoint.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/user HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"destination": "/home/user/Downloads", "async_query": true}


   **Example Response (with destination)**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   **Example Response (without destination)**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
                "file_path": "/tmp/tmpxxxxxx/assets.zip"
          },
          "message": ""
      }

   :reqjson string destination: Optional folder where the generated files will be saved

   :statuscode 200: Response file is correctly generated
   :statuscode 401: No user is logged in.
   :statuscode 507: Failed to create the file.

Downloading Exported User Assets
================================

.. http:get:: /api/(version)/assets/user/download

   Doing a GET on this endpoint will download the zip file exported in a previous call to the export endpoint and specified here with file_path.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/user/download HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "file_path": "/tmp/tmpxxxxxx/assets.zip"
      }

   :reqjson string file_path: The zip file to be downloaded.


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/zip

   :statuscode 200: Zip file successfully downloaded
   :statuscode 400: Provided JSON is in some way malformed
   :statuscode 401: No user is logged in.
   :statuscode 500: Internal rotki error


Import assets added by the user
===============================

.. http:put:: /api/(version)/assets/user
.. http:post:: /api/(version)/assets/user

   Doing a put or a post to this endpoint will import the assets in the json file provided. The file has to follow the rotki expected format and will be verified.

   .. note::
      If doing a POST the `action` field is not required.

   .. note::
      This endpoint can be called asynchronously.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/user HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"action": "upload", "file": "/tmp/assets.zip"}


   :resjsonarr string action: Action performed on the endpoint
   :resjsonarr string file: The path to the file to upload for PUT. The file itself for POST.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Assets correctly imported
   :statuscode 401: No user is logged in.
   :statuscode 409: Imported file is for an older version of the schema or file can't be loaded or format is not valid.
   :statuscode 500: Internal rotki error
   :statuscode 507: Filesystem error, probably related to size.


Handling snapshot manipulation
================================

.. http:get:: /api/(version)/snapshots/(timestamp)

   Doing a GET on this endpoint without any action query parameter will return the database snapshot for the specified timestamp in JSON.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/snapshots/149095883 HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "balances_snapshot": [
                    {
                        "timestamp": 149095883,
                        "category": "asset",
                        "asset_identifier": "AVAX",
                        "amount": "1000.00",
                        "usd_value": "12929.00"
                    }
                ],
              "location_data_snapshot": [
                    {
                        "timestamp": 149095883,
                        "location": "external",
                        "usd_value": "12929.00"
                    },
                    {
                        "timestamp": 149095883,
                        "location": "total",
                        "usd_value": "12929.00"
                    }
              ]
          },
          "message": ""
      }

   :resjson object result: A dictionary representing the snapshot at the specified timestamp.
   :statuscode 200: Snapshot was retrieved successfully.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: No snapshot data found for the given timestamp.
   :statuscode 500: Internal rotki error.


.. http:get:: /api/(version)/snapshots/(timestamp)

   Doing a GET on this endpoint with action ``'export'`` will export the database snapshot for the specified timestamp to CSV files and save them in the given directory.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/snapshots/149095883?action=export&path=/home/user/documents HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

   :reqquery str path: An existing absolute directory without ``..`` components for the exported CSV files.
   :reqquery str action: The action to be performed by the endpoint. Can be one of ``'export'``, ``'download'``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure of the query.
   :statuscode 200: Files were exported successfully.
   :statuscode 400: Provided query parameter(s) is in some way malformed or given path is not a directory.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: No snapshot data found for the given timestamp. No permissions to write in the given directory. Check error message.
   :statuscode 500: Internal rotki error.


.. http:get:: /api/(version)/snapshots/(timestamp)

   Doing a GET on this endpoint with action ``'download'`` will download database snapshot for the specified timestamp as a zip file.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/snapshots/149095883?action=download HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

   :reqquery str action: The action to be performed by the endpoint. Can be one of ``'export'``, ``'download'``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/zip


   :statuscode 200: Snapshot was downloaded successfully.
   :statuscode 400: Provided query parameter(s) is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: No snapshot data found for the given timestamp. No permissions to write in the given directory. Check error message.
   :statuscode 500: Internal rotki error.


.. http:delete:: /api/(version)/snapshots

   Doing a DELETE on this endpoint will delete the snapshot for the specified timestamp.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/snapshots HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"timestamp": 149095883}

   :reqjson int timestamp: The epoch timestamp representing the time of the snapshot to be deleted.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/zip


   :statuscode 200: Snapshot was deleted successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: No snapshot found for the specified timestamp.Check error message.
   :statuscode 500: Internal rotki error.


.. http:patch:: /api/(version)/snapshots/(timestamp)

   Doing a PATCH on this endpoint will replace the snapshot at the specified timestamp with the provided payload.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/snapshots/149095883 HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

        {
            "balances_snapshot": [
                {
                    "timestamp": 149095883,
                    "category": "asset",
                    "asset_identifier": "AVAX",
                    "amount": "1000.00",
                    "usd_value": "12929.00"
                }
            ],
            "location_data_snapshot": [
                {
                    "timestamp": 149095883,
                    "location": "external",
                    "usd_value": "12929.00"
                },
                {
                    "timestamp": 149095883,
                    "location": "total",
                    "usd_value": "12929.00"
                }
            ]
        }

   :reqjson list balances_snapshot: The list of objects representing the balances of an account to be updated. All fields are required i.e ``"timestamp"``, ``"category"``, ``"asset_identifier"``, ``"amount"``, ``"usd_value"``.
   :reqjson list location_data_snapshot: The list of objects representing the location data to be updated. All fields are required i.e ``"timestamp"``, ``"location"``, ``"usd_value"``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/zip


   :statuscode 200: Snapshot was updated successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: JSON has different timestamps. Snapshot contains an unknown asset. JSON has invalid headers. Check error message.
   :statuscode 500: Internal rotki error.


.. http:put:: /api/(version)/snapshots
.. http:post:: /api/(version)/snapshots

   Doing either a PUT or a POST on this import endpoint will import database snapshot from the specified paths in the request body.
   PUT expect paths to the files to be imported. POST expects the files to be uploaded as multipart/form-data.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/snapshots HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "balances_snapshot_file": "/path/to/balances_snapshot_import.csv",
          "location_data_snapshot_file": "/path/to/location_data_snapshot.csv"
      }

   :reqjson str balances_snapshot_file: The path to a `balances_snapshot_import.csv` file that was previously exported.
   :reqjson str location_data_snapshot_file: The path to a `location_data_snapshot.csv` file that was previously exported.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/zip


   :statuscode 200: Snapshot was imported successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: CSV file has different timestamps. Snapshot contains an unknown asset. Csv file has invalid headers. Check error message.
   :statuscode 500: Internal rotki error.


Get ENS names
=============================================

.. http:post:: /api/(version)/names/ens/reverse

   Doing a POST on the ENS reverse endpoint will return the ENS names for
   the given ethereum addresses from cache if found and from blockchain otherwise.
   If ignore_cache is true, then the entire cache will be recreated

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/names/ens/reverse HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "ethereum_addresses": ["0x1", "0x2"]
      }

   .. http:example:: curl wget httpie python-requests

          POST /api/1/names/ens/reverse HTTP/1.1
          Host: localhost:5042
          Content-Type: application/json;charset=UTF-8

          {
              "ethereum_addresses": ["0x1", "0x2"],
              "ignore_cache": true
          }

   :reqjson list ethereum_addresses: A list of ethereum addresses to get names for.
   :reqjson bool ignore_cache: If true, the entire cache will be updated.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "0x1": "name1",
              "0x2": "name2"
          },
          "message": ""
      }

   :resjson object result: A dictionary of ethereum address to ENS name.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Names were returned successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Failed to query names or addresses have incorrect format.
   :statuscode 500: Internal rotki error.


Get address from ENS name
=============================================

.. http:post:: /api/(version)/names/ens/resolve

   Doing a POST on the ENS resolution endpoint will return the address for the given ENS name
   if it exists. And null if it does not.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

          POST /api/1/names/ens/resolve HTTP/1.1
          Host: localhost:5042
          Content-Type: application/json;charset=UTF-8

          {
              "name": "lefteris.eth",
              "ignore_cache": true
          }

   :reqjson str name: The name to resolve to an address
   :reqjson bool[optional] ignore_cache: If true, then cache checking will be skipped. Off by default.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12",
          "message": ""
      }

   :resjson str result: An evm address if resolution succeeds or null if not.
   :resjson str message: Error message if any errors occurred.
   :statuscode 200: Name was resolved successfully
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: Name not found.
   :statuscode 409: Failed to resolve name or addresses have incorrect format.
   :statuscode 500: Internal rotki error.


Get mappings from addressbook
==============================

.. http:post:: /api/(version)/names/addressbook/(book_type)

    Doing a POST on the addressbook endpoint with either /global or /private postfix with a list of addresses will return found address mappings with the specified filter arguments. If no filter argument is specified, all known mappings are returned.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        POST /api/1/names/addressbook/global HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "offset": 0,
          "limit": 1,
          "blockchain": "eth",
          "name_substring": "neighbour",
          "addresses": [
            {"address": "0x9531c059098e3d194ff87febb587ab07b30b1306", "blockchain": "eth"},
            {"address": "bc1qamhqfr5z2ypehv0sqq784hzgd6ws2rjf6v46w8", "blockchain": "btc"},
            {"address": "0x8A4973ABBCEd48596D6D79ac6B53Ceda65e342CD"}
           ]
        }

    :reqjson int[optional] limit: This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
    :reqjson int[optional] offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
    :reqjson list[string] order_by_attributes: This is the list of attributes of the addressbook entries by which to order the results.
    :reqjson list[bool] ascending: Should the order be ascending? This is the default. If set to false, it will be on descending order.
    :reqjson str[optional] name_substring: The substring to use as filter for the name to be found in the addressbook.
    :reqjson str[optional] blockchain: The blockchain in which to use the provided name.
    :reqjson bool[optional] strict_blockchain: Defaults to true. When true, the provided ``blockchain`` must match exactly. When false, include all blockchains where the address format is valid for the same chain family (e.g., any EVM-based chain when ``blockchain`` is an EVM chain).
    :reqjson object[optional] addresses: List of addresses that the backend should find names for.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": {
              "entries": [
                { "address": "bc1qamhqfr5z2ypehv0sqq784hzgd6ws2rjf6v46w8", "name": "mtgox", "blockchain": "btc" },
                { "address": "0x9531c059098e3d194ff87febb587ab07b30b1306", "name": "My dear friend Tom", "blockchain": "eth" },
                { "address": "0x8A4973ABBCEd48596D6D79ac6B53Ceda65e342CD", "name": "Neighbour Frank", "blockchain": "eth" }
               ],
              "entries_found": 1,
              "entries_total": 3
            },
            "message": ""
        }

    :resjson object entries: An array of address objects. Each entry is composed of the address under the ``"address"`` key and other metadata like ``"name"`` and ``"blockchain"`` for each address.
    :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
    :resjson int entries_total: The number of total entries ignoring all filters.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were returned successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 401: No user is currently logged in.
    :statuscode 409: Addresses have incorrect format.
    :statuscode 500: Internal rotki error.


Insert mappings into addressbook
================================

.. http:put:: /api/(version)/names/addressbook/(book_type)

    Doing a PUT on the addressbook endpoint with either /global or /private postfix with a list of entries, each entry containing address and a name will add these entries to the addressbook.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        PUT /api/1/names/addressbook/private HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            {"address": "0x9531c059098e3d194ff87febb587ab07b30b1306", "blockchain": "eth", "name": "Dude ABC"},
            {"address": "0x8A4973ABBCEd48596D6D79ac6B53Ceda65e342CD", "name": "Dude XYZ"}
          ]
        }

    :reqjson object entries: A list of entries to be added to the addressbook

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in the case that entries were added successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Entries were added successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 401: No user is currently logged in.
    :statuscode 409: Some of the provided entries' addresses have incorrect format.
    :statuscode 500: Internal rotki error.


Update mappings in the addressbook
==================================

.. http:patch:: /api/(version)/names/addressbook/(book_type)

    Doing a PATCH on the addressbook endpoint with either /global or /private postfix with a list of entries, each entry containing address and a name will update these entries' names in the addressbook, or add them if they do not already exist. Setting a blank name will delete the entry.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        PATCH /api/1/names/addressbook/private HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "entries": [
            {"address": "0x9531c059098e3d194ff87febb587ab07b30b1306", "name": "Dude ABC"},
            {"address": "13EcxFSXEFmJfxGXSQYLfgEXXGZBSF1P753MyHauw5NV4tAV", "name": "Polkacomma"},
            {"address": "0x8A4973ABBCEd48596D6D79ac6B53Ceda65e342CD", "name": "Dude XYZ"}
          ]
        }

    :reqjson object entries: A list of entries to be updated in the addressbook.
    :reqjson str address: The address that will be tracked in the addressbook.
    :reqjson str[optional] blockchain: The blockchain in which to use the provided name.
    :reqjson str name: Name to be used.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in case if entries were updated successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Entries were updated successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 401: No user is currently logged in.
    :statuscode 409: Some of the provided entries don't exist in the addressbook or addresses have incorrect format.
    :statuscode 500: Internal rotki error.


Delete mappings in the addressbook
==================================

.. http:delete:: /api/(version)/names/addressbook/(book_type)

    Doing a DELETE on the addressbook endpoint with either /global or /private postfix with a list of addresses will delete mappings in the addressbook of the specified addresses

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        DELETE /api/1/names/addressbook/global HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "addresses": [
            {"address": "0x9531c059098e3d194ff87febb587ab07b30b1306", "blockchain": "eth"},
            {"address": "0x8A4973ABBCEd48596D6D79ac6B53Ceda65e342CD"}
          ]
        }

    :reqjson object entries: A list of addresses to be deleted from the addressbook
    :reqjson str address: The address that will be deleted in the addressbook.
    :reqjson str[optional] blockchain: The blockchain for which to delete the name mapping. If is not provided the names for all the chains will be deleted.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true,
            "message": ""
        }

    :resjson bool result: A boolean which is true in case if entries were deleted successfully.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Entries were deleted successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 409: No user is currently logged in.
    :statuscode 409: Some of the provided entries don't exist in the addressbook or addresses have incorrect format.
    :statuscode 500: Internal rotki error.


Search for all known names of an address
========================================

.. http:post:: /api/(version)/names

    Doing a POST on all names endpoint with a list of addresses will search for names of these addresses in all places and return a name for each address if found. Only one name is returned. The priority of the returned names adheres to the following order: private addressbook > blockchain account labels > global addressbook > ethereum tokens > hardcoded mappings > ENS names.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

        POST /api/1/names HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "addresses": [
            {"address": "0x9531c059098e3d194ff87febb587ab07b30b1306", "blockchain": "eth"},
            {"address": "0x8A4973ABBCEd48596D6D79ac6B53Ceda65e342CD"}
          ]
        }

    :reqjson object addresses: List of addresses that the backend should find names for
    :reqjson str address: The address that will be queried in the addressbook.
    :reqjson str[optional] blockchain: The chain for which to find names. If is not provided the names are searched for all chains.

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": {
                "0x9531c059098e3d194ff87febb587ab07b30b1306": "My blockchain account 1",
                "0x8A4973ABBCEd48596D6D79ac6B53Ceda65e342CD": "Neighbour Frank"
            },
            "message": ""
        }

    :resjson object result: A dictionary of mappings. Address -> name.
    :resjson str message: Error message if any errors occurred.
    :statuscode 200: Mappings were returned successfully.
    :statuscode 400: Provided JSON is in some way malformed.
    :statuscode 401: No user is currently logged in.
    :statuscode 409: Addresses have incorrect format.
    :statuscode 500: Internal rotki error.


Handling user notes
================================

.. http:post:: /api/(version)/notes

   Doing a POST on this endpoint will return all the user notes present in the database.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/notes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 12345677, "to_timestamp": 12345679, "title_substring": "#"}

   :reqjson str[optional] location: A string filtering the note location. Possible values are hardcoded here: https://github.com/rotki/rotki/blob/develop/frontend/app/src/types/notes.ts
   :reqjson int limit: This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson list[string] order_by_attributes: This is the list of attributes of the note by which to order the results. By default we sort using ``last_update_timestamp``.
   :reqjson list[bool] ascending: Should the order be ascending? This is the default. If set to false, it will be on descending order.
   :reqjson int from_timestamp: The timestamp after which to return transactions. If not given zero is considered as the start.
   :reqjson int to_timestamp: The timestamp until which to return transactions. If not given all transactions from ``from_timestamp`` until now are returned.
   :reqjson string title_substring: The substring to use as filter for the title of the notes.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
                "entries": [{
                        "identifier": 1,
                        "title": "#1",
                        "content": "Hello, World!",
                        "location": "manual balances",
                        "last_update_timestamp": 12345678,
                        "is_pinned": true
                    },
                    {
                        "identifier": 2,
                        "title": "#2",
                        "content": "Hi",
                        "location": "manual balances",
                        "last_update_timestamp": 12345699,
                        "is_pinned": false
                }],
                "entries_found": 2,
                "entries_total": 2,
                "entries_limit": -1
            },
          "message": ""
      }

   :resjson object result: An array of objects representing user note entries.
   :resjson int identifier: The unique identifier of the user note.
   :resjson str title: The title of the note.
   :resjson str content: The content of the note.
   :resjson str location: The location inside the application the note was taken.
   :resjson int last_update_timestamp: The timestamp the note was last updated.
   :resjson bool is_pinned: Whether the note has been pinned by the user or not.
   :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
   :resjson int entries_limit: The limit of entries if free version. -1 for premium.
   :resjson int entries_total: The number of total entries ignoring all filters.

   :statuscode 200: User notes were retrieved successfully.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/notes

   Doing a DELETE on this endpoint will delete a user note for the specified identifier.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/notes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"identifier": 149095883}

   :reqjson int identifier: The identifier of the user note you're trying to delete.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": true, "message": ""}

   :statuscode 200: User note was deleted successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: No user note found. Check error message.
   :statuscode 500: Internal rotki error.


.. http:patch:: /api/(version)/notes

   Doing a PATCH on this endpoint will update the content of an already existing user note.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/notes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

        {
            "identifier": 2,
            "title": "#2",
            "content": "Go to bed",
            "location": "manual balances",
            "last_update_timestamp": 12345699,
            "is_pinned": false
        }

   :reqjson int identifier: The unique identifier of the user note.
   :reqjson str title: The title of the note.
   :reqjson str content: The content of the note.
   :reqjson str location: The location inside the application the note was taken.
   :reqjson int last_update_timestamp: The timestamp the note was last updated.
   :resjson bool is_pinned: Whether the note has been pinned by the user or not.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": true, "message": ""}

   :statuscode 200: User note was updated successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: User note does not exist.
   :statuscode 500: Internal rotki error.


.. http:put:: /api/(version)/notes

   Doing a PUT on this endpoint will add a new user note to the DB.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/notes HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
            "title": "#5",
            "content": "Go to bed now",
            "location": "history events"
      }

   :reqjson str title: The title of the note to be created.
   :reqjson str content: The content of the note to be created.
   :reqjson str location: The location inside the application the note was taken.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": 1, "message": ""}

   :resjson int result: The unique identifier of the note created.

   :statuscode 200: User note was added successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: User note with the given title already exists. User has reached the limit of available notes. Check error message.
   :statuscode 500: Internal rotki error.


Custom Assets
================

.. http:post:: /api/(version)/assets/custom

   Doing a POST on this endpoint will return all the custom assets present in the database using the filter parameters.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/assets/custom HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"name": "land", "custom_asset_type": "real estate"}

   :reqjson int[optional] limit: This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int[optional] offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson string[optional] name: The name of the custom asset to be used as a filter.
   :reqjson string[optional] identifier: The identifier of the custom asset to be used as a filter.
   :reqjson string[optional] custom_asset_type: The type of the custom asset to be used as a filter.
   :reqjson list[string][optional] order_by_attributes: This is the list of attributes of the custom asset by which to order the results. By default we sort using ``name``.
   :reqjson list[bool][optional] ascending: Should the order be ascending? This is the default. If set to false, it will be on descending order.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
                "entries": [{
                        "identifier": "00fe5f97-882b-42e5-b0e0-39ebd3a99156'",
                        "name": "House",
                        "notes": "Apartment purchase",
                        "custom_asset_type": "real estate"
                    },
                    {
                        "identifier": "333c248f-7c64-41f4-833b-2fad96c4ea6b",
                        "name": "Ferrari",
                        "notes": "Exotic car inheritance from lineage",
                        "custom_asset_types": "vehicles"
                }],
                "entries_found": 2,
                "entries_total": 2
            },
          "message": ""
      }

   :resjson object result: An array of objects representing custom assets entries.
   :resjson str identifier: The unique identifier of the custom asset.
   :resjson str name: The name of the custom asset.
   :resjson str notes: The notes used as a description of the custom asset. This field can be null.
   :resjson str custom_asset_type: The type/category of the custom asset.
   :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
   :resjson int entries_total: The number of total entries ignoring all filters.

   :statuscode 200: Custom assets were retrieved successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/assets/custom

   Doing a DELETE on this endpoint will delete a custom asset for the specified identifier.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/assets/custom HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"identifier": "aca42c5d-36f1-4a8b-af28-5aeb322748b5"}

   :reqjson str identifier: The identifier of the custom asset you're trying to delete.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": true, "message": ""}

   :statuscode 200: Custom asset was deleted successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: No custom asset found. Check error message.
   :statuscode 500: Internal rotki error.


.. http:patch:: /api/(version)/assets/custom

   Doing a PATCH on this endpoint will update the content of an already existing custom asset.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PATCH /api/1/assets/custom HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

        {
            "identifier": "de0b49aa-65e1-4b4e-94b5-d1cd3e4baee1",
            "name": "Hotel",
            "notes": "Hotel from ma",
            "custom_asset_type": "real estate"
        }

   :reqjson str identifier: The unique identifier of the custom asset to update.
   :reqjson str name: The name of the custom asset.
   :reqjson str custom_asset_type: The type/category of the custom asset.
   :reqjson str[optional] notes: The notes that serve as a description of the custom asset. This is optional.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": true, "message": ""}

   :statuscode 200: Custom asset was updated successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Custom asset name and type is already being used. Custom asset does not exist.  Check error message.
   :statuscode 500: Internal rotki error.


.. http:put:: /api/(version)/assets/custom

   Doing a PUT on this endpoint will add a new custom asset to the DB.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/assets/custom HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
            "name": "Yacht",
            "custom_asset_type": "flex"
      }

   :reqjson str name: The name of the custom asset to be created.
   :reqjson str custom_asset_type: The type/category of the custom asset.
   :reqjson str[optional] notes: The notes of the custom asset to be created. This is optional.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": "c0c991f0-6511-4b0d-83fc-40fde8495874", "message": ""}

   :resjson str result: The unique identifier of the custom asset created.

   :statuscode 200: Custom asset was created successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Custom asset with the given name and type already exists. Check error message.
   :statuscode 500: Internal rotki error.


.. http:get:: /api/(version)/assets/custom/types

   Doing a GET on this endpoint will return all the custom asset types in the DB sorted in ascending order.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/assets/custom/types HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": ["medals", "real estate", "stocks"], "message": ""}

   :resjson list[str] result: The list of custom asset types in the DB.

   :statuscode 200: Custom asset types retrieved successfully.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Other error. Check error message.
   :statuscode 500: Internal rotki error.


Events Details
================

.. http:get:: /api/(version)/history/events/details

   Doing a GET on this endpoint will return the details of a history event.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/events/details HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"identifier": 137}

   :reqjson int identifier: The identifier of the event to be queried.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "sub_swaps": [
                  {"from_amount": "100.0", "to_amount": "0.084", "from_asset": "eip155:1/erc20:0x6B3595068778DD592e39A122f4f5a5cF09C90fE2", "to_asset": "ETH"},
                  {"from_amount": "0.084", "to_amount": "98.2", "from_asset": "ETH", "to_asset": "eip155:1/erc20:0xdAC17F958D2ee523a2206206994597C13D831ec7"}
              ]
          },
          "message": ""
      }

   :resjson object result: A dictionary with the details. It may contain one of the following amount of details.
   :resjson list sub_swaps: A list with the details of each sub-swap. Each entry contains the following keys: from_amount, to_amount, from_asset, to_asset.
   :resjson dict liquity_staking: Information about assets that were staked in liquity in this event.

   :statuscode 200: The details were returned successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 404: There is no event with the provided identifier or the event has no details to be returned.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Event Group Position
=======================

.. http:post:: /api/(version)/history/events/position

   Doing a POST on this endpoint will return the 0-based position of a history event group in the filtered and sorted list of groups. This is useful for navigating to a specific event in paginated views.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/position HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"group_identifier": "10x1234567890abcdef"}

   :reqjson string group_identifier: The group identifier of the event group to find the position of.
   :reqjson object otherargs: Optional. The filters of the list, documented `here <filter-request-args-label_>`_.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"position": 42},
          "message": ""
      }

   :resjson int position: The 0-based position of the group in the filtered and sorted list of groups, or -1 if the group is not found.

   :statuscode 200: The position was returned successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Realized PnL of history events
================================

.. http:post:: /api/(version)/history/events/pnl

   Doing a POST on this endpoint will return the realized PnL of the history events that match the given filter, optionally broken down by a grouping. The amounts are read from the cost basis that is materialized on the history events and are not computed by the query, so they are in the profit currency and cost basis method that the materialization ran with. Both spends (disposals and expenses) and taxable acquisitions (such as airdrops or staking rewards whose accounting rule is taxable) contribute to the totals.

   .. note::
      This endpoint is only available when the experimental accounting update is enabled.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/pnl HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1672531200, "to_timestamp": 1704067199, "group_by": "asset"}

   The request takes the same filters as the history events endpoint, documented `here <filter-request-args-label_>`_, other than the ordering and pagination ones. All filters apply to the history event that realized the PnL. The events of the swaps, transfers and basis transfers that realized nothing, as well as unpriced spends and taxable acquisitions whose realized PnL is unknown, still count in ``basis_removed`` and ``num_events`` while adding nothing to ``realized_pnl``. Unpriced taxable events (spends and taxable acquisitions) are counted in ``num_unpriced_events`` so callers can tell that the realized PnL total is incomplete.

   :reqjson string[optional] group_by: What to break the result down by. One of ``"asset"``, ``"location"``, ``"location_label"``, ``"protocol"``, which are parts of the bucket the event occurred in, or ``"day"``, ``"week"``, ``"month"``, ``"year"``, which are the period of the event in UTC using ISO 8601 weeks (``YYYY-Www``). If missing the breakdown has a single entry.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "total_realized_pnl": "1520.5",
              "total_taxfree_pnl": "0",
              "num_unpriced_events": 0,
              "num_unruled_events": 0,
              "breakdown": [
                  {"group_key": "BTC", "realized_pnl": "1020.5", "taxfree_pnl": "0", "basis_removed": "30000", "num_events": 2, "num_unpriced_events": 0},
                  {"group_key": "ETH", "realized_pnl": "500", "taxfree_pnl": "0", "basis_removed": "1000", "num_events": 1, "num_unpriced_events": 0}
              ],
              "stale": false,
              "method": "fifo",
              "report_readiness": {
                  "ready": true,
                  "stale": false,
                  "open_issues_count": 0,
                  "open_issues_by_kind": {},
                  "num_unpriced_events": 0,
                  "num_unruled_events": 0,
                  "evaluated_through_ts": 1704067199000
              }
          },
          "message": ""
      }

   :resjson string total_realized_pnl: The sum of the taxable realized PnL of all matching priced events.
   :resjson string total_taxfree_pnl: The sum of the tax-free realized PnL of all matching priced events (e.g. gains on lots held past ``taxfree_after_period``).
   :resjson int num_unpriced_events: The number of matching taxable events (spends and taxable acquisitions) whose realized PnL is unknown because no historical price was available.
   :resjson int num_unruled_events: The number of distinct matching lot-affecting events that have no accounting rule, excluding internal transfers, asset movements, ETH2 staking events, and swap or basis-transfer companion legs whose group already has a treatment rule.
   :resjson list breakdown: One entry per group, ordered by ``group_key``. Empty if no event matches. ``group_key`` is the value of the grouping, e.g. the asset identifier or ``"2023-05"`` for a month, and is null when no grouping was requested or when the bucket has no value for it, e.g. no protocol. ``realized_pnl`` is the taxable PnL, ``taxfree_pnl`` the tax-free PnL, ``basis_removed`` the cost basis of what was spent, ``num_events`` the number of events in the group, and ``num_unpriced_events`` how many of those had no price for their realized PnL.
   :resjson bool stale: True if the cost basis has not been processed yet or is waiting to be processed again, in which case the amounts may be incomplete.
   :resjson string method: The cost basis method of the amounts.
   :resjson dict report_readiness: Readiness summary for generating a PnL report over the requested filter. ``ready`` is ``true`` when ``stale`` is ``false`` and ``open_issues_count`` is ``0``. ``stale`` mirrors the top-level ``stale`` flag. ``open_issues_count`` is the total count of non-terminal (``open``, ``auto_remediating``, ``unresolved``) data issues within the evaluated scope (``ts_start <= evaluated_through_ts`` when ``to_timestamp`` is set, ignoring ``from_timestamp``, and scoped by any ``asset``, ``location`` / ``location_scope`` / ``excluded_locations``, and ``location_labels`` filters on the request), and ``open_issues_by_kind`` maps each issue kind with a non-zero count to its count. ``num_unpriced_events`` and ``num_unruled_events`` mirror the top-level counts. ``evaluated_through_ts`` is the upper timestamp bound of the request in milliseconds, or ``null`` when unbounded.

   :statuscode 200: The realized PnL was returned successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The accounting update is not enabled.
   :statuscode 500: Internal rotki error.


PnL report summary of history events
======================================

.. http:post:: /api/(version)/history/events/pnl/summary

   Doing a POST on this endpoint will return everything the PnL report page shows for the history events that match the given filter: the totals, their breakdown by category, asset, location and month, the settings and accounting rules that were applied, and whether the data behind them is complete. As with the realized PnL endpoint, the amounts are read from the materialized cost basis and are in the profit currency.

   .. note::
      This endpoint is only available when the experimental accounting update is enabled.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/pnl/summary HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1672531200, "to_timestamp": 1704067199}

   The request takes the same filters as the history events endpoint, documented `here <filter-request-args-label_>`_, other than the ordering and pagination ones. The second given in ``to_timestamp`` is included in full.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "profit_currency": "USD",
              "method": "fifo",
              "totals": {
                  "taxable_pnl": "400",
                  "taxfree_pnl": "0",
                  "total_pnl": "400",
                  "proceeds": "900",
                  "basis_removed": "500",
                  "disposals_taxable_pnl": "400",
                  "income_taxable_pnl": "0",
                  "fees_taxable_pnl": "0",
                  "num_events": 1,
                  "num_unpriced_events": 0,
                  "lots_consumed_count": 1,
                  "taxfree_lots_count": 0
              },
              "insights": {
                  "top_gainer": {"asset": "ETH", "total_pnl": "400"},
                  "largest_loss": null,
                  "net_fee_pnl": "0"
              },
              "breakdowns": {
                  "by_category": [
                      {"key": "disposal", "realized_pnl": "400", "taxfree_pnl": "0", "total_pnl": "400", "proceeds": "900", "basis_removed": "500", "num_events": 1, "num_unpriced_events": 0}
                  ],
                  "by_asset": [
                      {"key": "ETH", "realized_pnl": "400", "taxfree_pnl": "0", "total_pnl": "400", "proceeds": "900", "basis_removed": "500", "num_events": 1, "num_unpriced_events": 0}
                  ],
                  "by_account": [
                      {"key": "[\"ethereum\",null]", "location": "ethereum", "location_label": null, "assets": [{"asset": "ETH", "event_asset": "ETH", "event_location_label": null, "amount_disposed": "0.5", "basis_removed": "500", "proceeds": "900", "total_pnl": "400", "unpriced": false}], "realized_pnl": "400", "taxfree_pnl": "0", "total_pnl": "400", "proceeds": "900", "basis_removed": "500", "num_events": 1, "num_unpriced_events": 0}
                  ],
                  "by_location": [
                      {"key": "ethereum", "realized_pnl": "400", "taxfree_pnl": "0", "total_pnl": "400", "proceeds": "900", "basis_removed": "500", "num_events": 1, "num_unpriced_events": 0}
                  ],
                  "by_month": [
                      {"key": "2023-05", "realized_pnl": "400", "taxfree_pnl": "0", "total_pnl": "400", "proceeds": "900", "basis_removed": "500", "num_events": 1, "num_unpriced_events": 0}
                  ]
              },
              "settings": {
                  "include_gas_costs": true,
                  "include_crypto2crypto": true,
                  "include_fees_in_cost_basis": true,
                  "eth_staking_taxable_after_withdrawal_enabled": true,
                  "cost_basis_method": "fifo",
                  "wallet_based_cost_tracking": false,
                  "taxfree_after_period": 31536000,
                  "main_currency": "USD",
                  "treat_eth2_as_eth": true,
                  "negative_balance_dust_threshold": "0.000000000000000001"
              },
              "applied_rules": [{
                  "identifier": 5,
                  "scope": "default",
                  "event_type": "spend",
                  "event_subtype": "none",
                  "counterparty": null,
                  "event_ids": null,
                  "taxable": true,
                  "count_cost_basis_pnl": true,
                  "count_entire_amount_spend": false,
                  "accounting_treatment": null,
                  "matched_events": 1,
                  "pnl_impact": "400"
              }],
              "rules_attribution_complete": true,
              "unruled_events_count": 0,
              "unruled_event_groups": [],
              "health": {
                  "stale": false,
                  "unprocessed_from_ts": null,
                  "open_data_issues": {"total": 0, "by_kind": {}}
              },
              "export_counts": {
                  "pnl_events": 1,
                  "lot_disposals": 1,
                  "summary": 6,
                  "rules_and_settings": 21,
                  "acquisitions_and_transfers": 0
              }
          },
          "message": ""
      }

   :resjson string profit_currency: The identifier of the asset that the amounts are in.
   :resjson string method: The cost basis method that is currently set.
   :resjson object totals: The totals of all matching events. ``taxable_pnl`` is the sum of ``disposals_taxable_pnl``, ``income_taxable_pnl`` (which includes staking rewards) and ``fees_taxable_pnl``. ``num_unpriced_events`` counts the events whose PnL is unknown because they have no price. ``lots_consumed_count`` is how many lots the disposals consumed and ``taxfree_lots_count`` how many of those were held for longer than the tax free period.
   :resjson object insights: ``top_gainer`` and ``largest_loss`` are the assets with the highest profit and the biggest loss, or null if no asset made a profit or a loss. ``net_fee_pnl`` is the total PnL of the fee category.
   :resjson object breakdowns: The totals split ``by_category``, ``by_asset``, ``by_location``, ``by_account`` and ``by_month``. ``key`` is one of ``"disposal"``, ``"staking_reward"``, ``"income"`` and ``"fee"``, an asset identifier, a location, or a UTC month such as ``"2023-05"``. ``realized_pnl`` is the taxable PnL. Assets and locations are ordered by the size of their total PnL, whether profit or loss, and months by date.

      The ``by_account`` section in both the response and summary CSV groups realized events by location and account. Its key is the JSON pair ``[location, location_label]``. Each account in the response includes ``assets`` ordered by descending cost basis. Each asset has an identifier, the quantity disposed of in asset units (excluding income and expense-only entries), proceeds, cost basis removed and total PnL in the report currency. The ``unpriced`` flag marks incomplete pricing. Use ``event_asset`` and ``event_location_label`` to filter history events. They contain the original values shared by the contributing events or null if no single value applies. The account is where the event occurred, including when a global lot originated elsewhere.
   :resjson object settings: The current value of each setting that the cost basis depends on. ``taxfree_after_period`` is in seconds, or null if disabled.
   :resjson list applied_rules: The accounting rules that the matching events resolved to, those with the most events first. ``scope`` is ``"default"``, ``"protocol"`` for a rule of a specific counterparty, or ``"event_override"`` for a rule set on specific events, in which case ``event_ids`` lists those that matched. ``matched_events`` is how many events the rule applied to and ``pnl_impact`` their total PnL.
   :resjson bool rules_attribution_complete: False if part of the requested period is waiting to be processed, in which case ``applied_rules``, ``unruled_event_groups`` and ``unruled_events_count`` only cover the events before it.
   :resjson int unruled_events_count: The number of matching events that affect lots and have no accounting rule.
   :resjson list unruled_event_groups: Up to 100 largest ``(event_type, event_subtype, counterparty)`` groups behind ``unruled_events_count``, largest first. Each group has ``event_type``, ``event_subtype``, nullable ``counterparty``, exact ``count``, ``default_rule_count`` (the total for the type and subtype across all unmatched counterparties before truncation), and up to 20 newest ``events`` with ``event_identifier``, ``timestamp`` in milliseconds, ``location``, original ``asset``, and ``amount`` as a decimal string. These events affect lots without realizing PnL. A rule for a type and subtype without a counterparty also applies to other counterparties without more specific rules, including events outside the report.
   :resjson object health: ``stale`` is true if any of the cost basis is waiting to be processed, even if that is outside the requested period. ``unprocessed_from_ts`` is the timestamp in milliseconds from which it has to be processed, or null if it is up to date. ``open_data_issues`` counts the open data issues that affect the report, in total and by kind.
   :resjson object export_counts: The number of rows, without the header, that each file of the export endpoint would have for the same filter.

   :statuscode 200: The summary was returned successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The accounting update is not enabled.
   :statuscode 500: Internal rotki error.


Export the PnL report of history events
=========================================

.. http:post:: /api/(version)/history/events/pnl/export

   Doing a POST on this endpoint will export the PnL report of the history events that match the given filter as CSV files. Without a ``directory_path`` the response is the file to download: the CSV itself if a single file is requested, otherwise a ZIP archive named ``rotki_pnl_<period>_<currency>_<method>.zip``. With a ``directory_path`` the CSV files are written to a new directory inside it with the same name, and a number is appended to the name if it is already taken.

   .. note::
      This endpoint is only available when the experimental accounting update is enabled.

   .. note::
      The export is refused while any of the cost basis is waiting to be processed, even if that is outside the requested period.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/pnl/export HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1672531200, "to_timestamp": 1704067199, "files": ["pnl_events", "summary"], "directory_path": "/home/user/reports"}

   The request takes the same filters as the history events endpoint, documented `here <filter-request-args-label_>`_, other than the ordering and pagination ones. The second given in ``to_timestamp`` is included in full.

   :reqjson list[string][optional] files: The files to export, at least one. If missing all of them are exported. The possible values are:

      - ``"pnl_events"``: One row per taxable event with its proceeds, cost basis and PnL.
      - ``"lot_disposals"``: One row per lot that a disposal consumed, linking it to its acquisition.
      - ``"summary"``: The totals and breakdowns of the summary endpoint.
      - ``"rules_and_settings"``: The period, settings (including ``wallet_based_cost_tracking``), data health and accounting rules behind the report.
      - ``"acquisitions_and_transfers"``: One row per acquisition, transfer or other event that is not taxable.

   :reqjson string[optional] directory_path: An existing directory to write the files to. If missing the response is the file to download.

   The CSV files for PnL events and lot disposals include a ``basis_status`` column. A numeric
   gain can depend on an acquisition whose price is still missing, even before the selected period.
   This includes missing prices for a swap or a fee included in the acquisition cost. If the fee
   is expensed separately, its missing price does not mark the acquired asset's cost as provisional.
   An empty cell means no such dependency was identified. Check ``tax_status`` and the report's
   data issues separately for unpriced disposals and missing acquisitions.

   - ``provisional`` identifies a disposal or lot using an acquisition with an open missing-price
     issue. The event row includes ``unpriced_basis_amount`` in disposed units and the original
     acquisition IDs in ``unpriced_basis_event_ids``, separated by commas. Lot rows show the units
     and source in ``amount_disposed`` and ``acquired_event_id``.
   - ``provisional_shared`` means an unpriced reward shares an ID with uncovered principal.
     The event lists the source IDs and leaves the affected quantity empty.
   - ``provisional_pool`` means a missing price contributed to the average cost of the pool.
     Both attribution columns are empty because the average applies across the pool.

   The flags leave the calculated amounts unchanged. Correct the missing price and recalculate
   cost basis before exporting again.

   **Example Response**:

   The response when a ``directory_path`` is given.

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "files": [
                  "/home/user/reports/rotki_pnl_2023_usd_fifo/pnl_events.csv",
                  "/home/user/reports/rotki_pnl_2023_usd_fifo/summary.csv"
              ]
          },
          "message": ""
      }

   :resjson list[string] files: The paths of the files that were written.

   :statuscode 200: The report was exported successfully.
   :statuscode 400: Provided JSON is in some way malformed. The directory does not exist. The CSV delimiter in the settings is not valid.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The accounting update is not enabled.
   :statuscode 409: The cost basis is waiting to be processed. The files could not be written.
   :statuscode 500: Internal rotki error.


Annual close revisions
======================

Annual close is part of history-based accounting and is off by default for each
profile. To opt in, send ``{"settings":{"annual_close_enabled":true}}`` to
``PUT /api/1/settings``. Read the preference from ``GET /api/1/settings`` or the
``settings`` object returned at login. Setting it to false hides all drafts and
approvals until the profile opts in again. Toggling it leaves daily PnL and
cached accounting results unchanged.

All annual close endpoints require authentication, ``ROTKI_ACCOUNTING_UPDATE=True``
on the server and ``annual_close_enabled=true`` for the logged-in profile, in
that order. If either switch is off, authenticated requests return HTTP 404
with ``Annual close is disabled`` before JSON decoding or schema validation.
Calculations and approvals check the setting again inside the write transaction.
Disabling the setting before the operation acquires the writer prevents the
save, even if the profile opts in again before the operation resumes. Disabling
also revokes unread task results. After opting in again, use
``GET /api/1/annual-close`` to retrieve revisions that were already saved.

Each calculation saves a new revision in the encrypted user database. Its inputs,
prices, journal and results stay fixed when history, mappings or prices change.
All timestamps are Unix seconds in UTC. Quantities and monetary values are decimal
strings. Monetary values are in EUR unless an invoice specifies another currency.
Annual close responses use ``Cache-Control: no-store``, including routing and
validation errors. The API redacts request and response data in debug logs
and SQL bindings in trace logs during validation and calculation, including
asynchronous tasks.

.. http:get:: /api/(version)/annual-close

   Without an identifier, returns a list of summaries, newest revision first.
   For example, ``GET /api/1/annual-close?identifier=12`` returns the full detail
   of revision 12.

   :query int identifier: Optional positive revision ID.

   Each summary has integer ``identifier``, ``year``, ``created_at`` and ``issue_count``,
   an integer or null ``parent_id``, boolean ``approved``, string ``policy`` and
   decimal string ``total_pnl``. The issue count includes non-blocking issues.

   Detail adds ``inputs`` (the submitted PUT fields except ``async_query``) and
   ``report``. The report includes a ``history_digest`` string for checking changes
   before approval, plus ``event_pnl``, ``loss``, ``reversal`` and
   ``total_pnl`` (event PnL minus loss plus reversal), along with these lists.

   * ``opening_costs`` gives ``asset``, ``amount``, ``avg_cost``, ``original_avg_cost`` and
     boolean ``depreciated`` for the opening inventory. An approved prior close and its
     exported CSVs both retain zero-quantity rows for fully disposed pools in this
     schedule under their original pool identifiers. These rows create no opening
     positions or journal entries and require no price unless there is new activity.
   * ``pools`` gives ``asset``, ``amount``, ``cost``, ``avg_cost``, ``original_avg_cost``,
     boolean ``depreciated``, nullable ``price``, ``price_source``, ``loss``, ``reversal``,
     ``carry`` and ``outstanding``. The latter is the amount eligible for future recovery.
     ``can_price`` identifies editable closing quotes. An unreconciled annual reset also
     includes ``weighted_carry`` and ``recovery_issue``.
   * ``effective_mappings`` gives the non-identity asset-to-pool mappings, including
     those inferred from opening positions. Linked years inherit these mappings.
   * ``positions`` gives ``location``, ``address``, ``protocol``, ``asset``, ``pool`` and ``amount``.
     A tracked lending position can also include ``receipt_asset`` and ``receipt_amount``.
   * ``journal`` gives a string ``ref``, integer ``timestamp``, ``location``, ``address``,
     ``asset``, ``amount``, nullable ``price``, ``category``, ``notes``, ``pnl``, ``basis``
     and ``proceeds`` for each entry. ``balance`` and ``cost`` are running totals for the pool.
     ``source_ids`` lists the native history identifiers represented by the entry.
     ``original_category`` and ``original_treatment`` describe the event before review.
     ``pair`` links trade legs. For a cross-pool trade, the outgoing leg records the
     basis, proceeds and realized PnL. The incoming leg adds the acquired inventory.
     ``source`` and ``destination`` identify the custody accounts. ``matched_ref``, ``wrapped_asset``
     and ``wrapped_amount`` retain evidence for related events and principal movements.
     ``mapped_receipt`` is true for a principal movement whose receipt token already
     measures the underlying units. These tokens have no separate share balance.
     For ``receipt_units`` entries, ``asset`` remains the original receipt token and
     ``source`` or ``destination`` retains the raw account. These entries also give
     ``receipt_protocol`` (string), ``receipt_underlying`` (asset identifier) and
     ``receipt_delta`` (signed decimal string, positive for credits and negative for debits).
     Once the principal and all its units have been fully released, a later deposit
     establishes a new receipt position. The previous token cannot claim that principal.
     Use the returned references as opaque strings. Respect ``can_override`` and ``can_price``.
     To revise a decision or price supplied by CSV, edit the original CSV in the next request.
   * ``issues`` gives ``ref``, ``message`` and boolean ``blocking``. Unclassified
     movements with a known price also give ``value_eur``, largest first.
   * ``comparison``, if requested, gives the baseline ``revision_id``, nullable
     ``first_change`` journal reference, PnL deltas, counts ``changed_pools``,
     ``changed_positions`` and ``changed_categories``, a ``changes`` list for pools
     and categories and a ``positions`` list with before and after balances.
     Changed pool quotes include ``before_price``, ``after_price``,
     ``before_price_source`` and ``after_price_source``, even with zero PnL delta.
     Transit positions include ``before_arrival_timestamp`` and
     ``after_arrival_timestamp`` where known (Unix seconds as decimal strings).
     Optional ``first_evidence_change`` identifies the first shared journal reference
     whose notes, reason or price source changed, even when amounts stayed the same.
     If invoice settlements changed, ``settlements`` lists each affected ``ref``
     with ``before_`` and ``after_`` values for each side that exists, including
     ``invoice``, ``booked_eur``, ``settlement_eur`` and ``difference``.
     The first journal difference can be null when only the closing valuation changes.
   * ``opening_changes`` appears only for an adjusted parent opening. It gives the
     parent's ``revision_id``, integer counts ``changed_pools`` and ``changed_positions``,
     and ``carry``, the total change in EUR carrying value. Each entry in ``changes``
     has ``kind`` set to ``asset``, an asset ``name``, a ``change`` of ``added``,
     ``removed`` or ``updated``, and signed decimal strings ``amount``, ``carry``
     and ``outstanding``. All deltas are the replacement opening minus the approved
     closing values, calculated before the year's movements. A custody change can
     update a pool even when its total quantity and value stay the same.
     The ``positions`` list uses the same format as ``comparison.positions``.
     Each entry identifies ``pool``, ``location``, ``address``, ``protocol`` and ``asset``.
     The ``before_`` and ``after_`` fields give ``amount``, ``receipt_asset`` and
     ``receipt_amount`` for each side that exists.
   * ``missing_prices`` gives ``asset`` and integer ``timestamp`` for required EUR quotes
     that were unavailable.
   * ``categories`` gives ``category`` and ``pnl``.
   * ``settlements`` gives the submitted invoice fields, plus ``settlement_eur``
     and ``difference`` from the booked amount. Both are null without a price.

   :statuscode 200: The summaries or selected detail.
   :statuscode 400: Invalid identifier.
   :statuscode 401: No user is logged in.
   :statuscode 404: Annual close disabled on the server or for this profile, or revision missing.
   :statuscode 409: The stored revision is incomplete or inconsistent.

.. http:post:: /api/(version)/annual-close/preview

   Preview one source for the selected year before calculating a draft. This
   synchronous JSON request reads local data and returns a ``result`` and
   ``message``. It creates no task, revision or history entries. The CSV text is
   discarded after preview. Show the proposed records for review, let the user
   remove unwanted entries and require explicit confirmation before including
   the remaining records in ``PUT /api/1/annual-close``.

   :reqjson int year: From 1970 through 2099 inclusive.
   :reqjson list[optional] principal_protocols: Unique, nonblank protocol identifiers. Use the same selection for preview and calculation.
   :reqjson string[optional] payments_csv: Payment CSV text. Supply exactly one of ``payments_csv`` and ``kusama_files``.
   :reqjson string[optional] payment_column: Payment column header, default ``External ID``. Requires ``payments_csv``. The selected header must occur exactly once after trimming surrounding whitespace. Matching is case-sensitive. Unselected headers may repeat.
   :reqjson list[optional] kusama_files: One or more objects with ``kind`` (``relay``, ``asset_hub``, ``extrinsics`` or ``transfers``) and ``csv`` text.
   :reqjson string[optional] kusama_address: Kusama SS58 address or 32-byte hexadecimal account ID. Requires ``kusama_files``. Selects one account and filters staking rewards. For extrinsics or transfers, supply it unless exactly one account can be inferred from the included rewards.

   **Payments**

   The selected column accepts a supported transaction explorer URL or an explicit
   ``location:transaction`` identifier, with semicolons between multiple IDs in a
   cell. Put links with a query or fragment last or on a separate row. Everything
   after the first ``?`` or ``#`` in an item is private metadata through the end
   of that cell, including any semicolons. EVM hashes start with ``0x``, Bitcoin and Bitcoin Cash IDs use bare hex,
   and Solana signatures are case-sensitive. The lookup uses local history.

   The configured backend receives the entire request, even for a preview.
   The rotki app extracts recognized network and transaction IDs locally and
   sends them under a fixed ``External ID`` header. It counts skipped and invalid
   entries locally. Other clients should also remove unrelated fields, original
   column names and URL parameters before sending payment data.
   Preserve the ``source_digest`` on a selected candidate. Changes to
   the source evidence require a new preview and confirmation.

   .. http:example:: curl wget httpie python-requests

      POST /api/1/annual-close/preview HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
          "year": 2024,
          "payments_csv": "External ID\nethereum:0xabababababababababababababababababababababababababababababababab\n"
      }

   ``result.payments`` groups matching IDs by ``location`` and ``tx_hash``.
   Each group includes integer ``occurrences`` and a ``candidates`` list. Each
   candidate gives the receipt's ``ref``, ``asset``, decimal string ``amount``,
   ``address``, ``source_digest`` and integer ``timestamp``. Preserve the exact ``ref`` and ``address``
   strings, including whitespace in group identifiers and account labels.
   An empty list means no eligible receipt matched. Choose one receipt when
   multiple candidates match. Even a single candidate requires confirmation.
   ``skipped`` counts unrelated IDs and ``invalid`` counts
   malformed transaction-like IDs. Their original text is omitted.

   **Kusama**

   Supply Subscan CSV text with UTC dates in ``YYYY-MM-DD HH:MM:SS`` format.
   Each file kind uses the following columns.

   * ``relay`` and ``asset_hub`` use ``Event Index,Era,Date,Block,Extrinsic Index,Value,Action,Stash``.
   * ``extrinsics`` uses ``Extrinsic ID,Date,Block,Extrinsic Hash,Result,Action,Fee,Earned``.
   * ``transfers`` uses ``Extrinsic ID,Extrinsic Hash,Date,From,To,Amount,Fee``.

   An optional ``From`` or ``Signer`` on an extrinsic must agree with the transfer
   sender. Standalone extrinsics signed by another account are skipped.
   Without signer or transfer evidence, verify the account before confirming.

   ``result.kusama`` contains records with ``network`` (``relay`` or ``asset_hub``),
   ``kind`` (``reward``, ``fee``, ``grant``, ``receipt`` or ``send``), SS58 ``address``,
   ``reference``, integer ``timestamp`` and a positive decimal string ``amount`` in KSM.
   Every index uses two integers separated by a single hyphen. Use ASCII digits
   without leading zeros. The record kind determines where to find the indexes.

   * A reward encodes the extrinsic and event indexes in ``reference``, for example
     ``1234-1?event=1234-2``. Both indexes refer to the same block. Omit
     ``extrinsic_index`` entirely on reward records. Null and empty values are invalid.
   * A fee, grant, receipt or send uses the relay chain transaction hash as
     ``reference`` and requires a separate string ``extrinsic_index`` such as
     ``"120-3"`` for extrinsic 3 in block 120.

   Preview and calculation order same-second activity within a network by numeric
   block and extrinsic position. Rewards use the event position to break ties.
   A fee follows the other legs of its extrinsic. Keep these fields unchanged
   when confirming records, even if the review list is reordered.

   For incoming transfers to the selected account, the optional ``result.senders``
   list gives the transaction hash in ``reference`` and the sender's SS58 ``address``.
   Match it to a ``receipt`` by ``reference``. The receipt's own ``address`` remains the
   receiving account. Sender details are for preview only. Omit them from PUT
   requests. They are excluded from saved revisions and ZIP downloads. Use the
   full journal reference ``kusama:<network>:<kind>:<reference>`` for overrides
   or corrections.

   Preview and calculation both require one timestamp per block and
   nondecreasing timestamps in block order within each network. Records from
   the relay chain and Asset Hub have independent block numbers.

   ``skipped`` counts out-of-year or irrelevant entries, ``unclaimed`` counts
   unclaimed rewards and ``duplicates`` counts repeated identical source entries.
   A sender fee present in both activity files is counted once. The transaction hash
   and extrinsic index must identify the same transaction across files. The API rejects
   conflicting block numbers, unsupported tokens and incompatible activity for one
   extrinsic, such as a receipt with a sender fee.

   :statuscode 200: Proposed records and counts for the selected source.
   :statuscode 400: Invalid source selection, CSV, required column or account information.
   :statuscode 401: No user is logged in.
   :statuscode 404: Annual close disabled on the server or for this profile.

.. http:put:: /api/(version)/annual-close

   Calculate a draft for one UTC calendar year. Only ``year`` is required.
   Remove unrelated columns from CSV schedules before saving. Unknown headers
   are rejected because the revision retains the complete submitted CSV.
   For a swap between different crypto pools, the disposal price is the received
   consideration per outgoing unit. The observed quote stays in ``price_source``.
   Existing principal in a non-unit vault requires opening receipt quantities
   before a deposit or redemption. Do not book generated yield again manually.
   Omitting both the parent and opening CSVs starts with zero inventory, even
   if the previous year has an approved revision. Supply ``parent_id`` to roll
   forward the approved closing balances, or both opening CSVs to start an
   independent opening.

   Within one year, distinct records sharing a native transaction and sequence
   number on the same chain block approval unless the duplicate is excluded.
   Derived fees and rewards may share the same source record.
   Linked closes check both database IDs and transaction or group references with
   their sequence numbers. Kusama rewards are identified by network and event
   index. All imported entries for a block on one network must fall in the
   same year, even when one import uses an extrinsic hash and another an event
   index. Reimporting a posting from a linked year can therefore block approval.
   Restore ignored opening or closing assets, their mapped pools and outstanding
   receipt tokens before approval. A bank position uses a stable ``bank-`` account
   fingerprint in the address column. Copy this value into any opening or correction
   for that account. It is derived from the connection and account identifiers.
   Separate accounts at the same bank retain independent custody balances.

   Openings and adjustments normalize EVM wallet addresses to checksum form.
   Exchange labels remain case-sensitive. A mapping assigns a cost pool but
   preserves the original identifier in both opening CSV formats. Resolve
   ambiguous imported symbols to native identifiers before a chain split.

   Chain splits create a neutral acquisition at the parent's moving average
   immediately before events at the split time. The historical balance fork
   rules determine the destination, including existing pre-split BCH history.
   Mirrored pre-split Bitcoin payments count once. Unpaired Bitcoin Cash
   history before the split uses Bitcoin prices. Reconcile ambiguous transfers
   between wallets before approval. Even with pooled custody, only native
   parent units generate a split. If prior pooling obscures the native holdings,
   supply a reconciled opening with native positions. Exclude an identical
   credit at the split time or confirm a separate credit with a reasoned
   override for native history or ``additional=true`` for a manual entry.

   A verified transfer spanning the year boundary
   carries the departing units in transit until the matching arrival. A linked
   position retains the verified ``arrival_timestamp`` through intervening
   years. Opening CSVs alone cannot establish a future arrival. Validator
   consolidations transfer the booked principal to the destination validator.
   An excluded consolidation needs a reason and transfers no principal.
   Generated profit adjustments require an explicit decision for each entry.
   Check these against opening principal before recognizing income. Review
   refunds explicitly, including whether they reverse a booked expense.

   A draft checks copied decisions against the latest approved close of the same
   year and any additional revision selected with ``compare_to``. A changed source
   can set ``stale_decision`` and block approval. Remove the decision or review the
   entry and provide a new reason. For imported payments, preview and confirm
   the corrected receipt again. Preserve whitespace in ``ref`` and ``after_ref``.

   Linked revisions verify history back to the last independent opening.
   Earlier approvals remain readable. For a changed year or a close made under
   older accounting rules, recalculate and roll it forward again, or document
   a reconciled replacement opening. An adjustment freezes the current digests of earlier
   linked years in ``reconciled_history``, oldest first. Approval and subsequent
   rollovers check this baseline for later edits. Duplicate posting checks
   still cover all linked years after an adjustment.

   To correct an approved rollover, supply ``parent_id``, nonempty ``positions_csv``
   and ``costs_csv``, and ``opening_change_reason`` together. The CSVs replace the
   entire opening for this revision. Include every position and any lending
   receipt evidence to retain. Omitted entries do not carry over. The correction
   leaves the parent unchanged and creates no PnL. The parent link remains
   subject to the usual approval and freshness checks. CSV rounding is available
   in this mode. A separate ``compare_to`` can compare the resulting close with
   another revision of the same year. Both ordinary and adjusted openings inherit
   the prior close's asset mappings. Changes to these mappings appear in
   ``opening_changes.mappings`` or ``comparison.mappings`` as applicable. Pool
   comparisons include the signed change in ``event_pnl``, even after full disposal.

   Optional lists and notes default to empty. A successful task cancellation
   rolls back the draft. Once the commit starts, cancellation returns HTTP 409
   and the result remains available through the task endpoint.

   Moving average cost is pooled across custody accounts. The default ``cost``
   policy leaves inventory at cost. Both lower-of-cost policies write down the
   entire decline when it reaches the selected fraction of book value. They
   require a closing quote for each positive pool. EUR cash stays at face value.
   Known identifiers in asset mappings are normalized before assigning their
   pools. A legacy symbol may be mapped when it has no native identifier.

   * ``lower_of_cost`` retains unreversed write-downs attributable to units still
     held. Gains reverse at most that balance and the increase over book value.
   * ``annual_reset`` carries only this year's write-down into the next opening.
     When the price exceeds both the current and prior adjusted average, this
     policy uses the prior quantity and the price recovery capped at the prior
     original average. Approval is blocked if the weighted carrying value does
     not reconcile with the gain or the gain exceeds the remaining write-down.

   Local historical prices may be at most 12 hours from the requested time.
   When a EUR quote uses a cached USD price and a USD-to-EUR exchange rate,
   each observation must independently fall within that window. The exchange
   rate must also be from the requested UTC day. The journal and pool
   ``price_source`` fields record both sources, timestamps and component prices.
   An explicit zero price with a reason is valid. Missing required prices block
   approval. Correct malformed or non-finite cached prices, or provide a manual
   quote for the affected asset and time, before calculating. Each draft freezes
   its quotes. Recalculating can pick up newer local data. Basis-only expenses,
   transfers, excluded entries, receipt-unit adjustments and outgoing swap legs
   skip separate market lookups unless needed for an invoice. Explicit prices
   and observations needed by another posting at the same time remain available.

   For unit-equivalent lending receipts, only the opening and earlier effective
   pairs in the same wallet establish the protocol for interest or payments.
   Small rebasing differences use the underlying units with a warning. A difference
   must be at most 0.0001 units and one part per million of the movement, with a
   known price and cumulative rounding below half a cent per custody position.
   Other differences require reconciliation.

   Use ``receipt_units`` in ``overrides`` or ``overrides_csv`` for a one-sided native
   movement of a receipt token whose units differ from those of the underlying asset.
   The token must match exactly one established receipt balance in the same wallet
   and location. The signed token quantity changes that balance without affecting
   principal or PnL. Record any underlying correction separately. Paired principal
   deposits and redemptions already track their own shares and cannot use this
   treatment. A ``receipt_units`` event cannot have an invoice settlement.

   Multiple receipt tokens for the same protocol, account and underlying asset
   can coexist during the year only with ``pool_custody`` enabled. Each receipt
   token keeps its own principal and unit balance. A partial redemption releases
   principal in proportion to the units surrendered for that token. When several
   receipt tokens are open, link a manual principal correction to the corresponding
   ``receipt_units`` entry using ``after_ref``. A custody position
   can carry only one receipt token into the next opening. More than one outstanding
   non-unit-equivalent receipt type on that position blocks approval.

   For a manual trade use a common ``pair`` value on an outgoing ``swap_out`` and
   an incoming ``swap_in`` in that order at the same second. For a transfer set
   both direction and treatment to ``transfer``, supply ``to_location``, optionally
   ``to_address``, ``to_protocol`` and ``to_asset``, and leave price blank. The two
   assets must share a pool. Use ``after_ref`` to insert a correction after a
   native or imported journal entry in the same second. Other corrections follow
   that second's events. Imports never book a duplicate movement. If a correction
   matches an imported Kusama movement in account, timestamp, amount and direction,
   it is rejected unless ``after_ref`` names that exact imported entry's ``ref``.
   Exclude the original before booking a replacement. For a genuinely separate
   posting with the same details, explicitly set the optional CSV field
   ``additional`` to ``true``. The same overlap check applies to native history
   with the same timestamp, custody bucket, amount and direction. This check
   uses the mapped bucket when custody is pooled. An additional posting matching
   native or imported history must name the matching ``after_ref``. A single
   excluded native match can be replaced without an anchor. Changing the reason
   does not distinguish two manual postings with the same effect. For a separate
   second posting, set ``additional=true`` on that row.

   Both reviewed lists can be included in one calculation. They apply only to
   this year. A subsequent year's opening carries forward the resulting balances
   without replaying the payments or Kusama entries. Send only confirmed records
   from the preview. The raw preview files and source options are not PUT fields.

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/annual-close HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json

      {
          "year": 2024,
          "parent_id": 12,
          "policy": "lower_of_cost",
          "threshold": "0.05",
          "prices": [
              {"asset": "ETH", "timestamp": 1735689600, "price": "2500.00", "reason": "Closing quote"}
          ],
          "async_query": true
      }

   :reqjson int year: From 1970 through 2099 inclusive.
   :reqjson int[optional] compare_to: Revision ID for the same year. Compare results with this frozen baseline independently of the opening. The optional comparison is saved with the new draft.
   :reqjson int[optional] parent_id: The highest approved revision ID for the immediately preceding year. Its frozen report supplies the opening unless a replacement is explicitly justified. A newer draft does not supersede an approval.
   :reqjson string[optional] opening_change_reason: Nonblank reason of at most 2,000 characters, saved with the inputs. Required only when combining ``parent_id`` with both nonempty opening CSVs and invalid in any other mode.
   :reqjson string[optional] positions_csv: CSV text with columns ``location,address,asset,amount,eur cost basis``. The cost basis is per unit. May include ``protocol``, ``pool``, ``pooled``, ``receipt_asset`` and ``receipt_amount``. A named receipt with a blank quantity denotes a mapped unit-equivalent token. Otherwise provide a positive share count.
   :reqjson string[optional] costs_csv: CSV text with columns ``asset,avg cost,original avg cost,amount,depreciated``. Use ``true`` or ``false`` for depreciation. Native exports include the exact totals ``carry`` and ``outstanding``. Preserve both for a lossless opening.
   :reqjson bool[optional] allow_opening_rounding: Only for CSV openings. Defaults to false. For non-EUR pools, permit rounding differences strictly below EUR 0.005, with a quantity difference of at most 0.0001 units and at most one part per million of the scheduled quantity. Accepted differences produce a warning and use the position quantities and values.
   :reqjson bool[optional] pool_custody: Group mapped identifiers by pool within a location, account and protocol. Defaults to false. Original identifiers stay on journal legs. Only group equivalent units. To leave this mode after approval, supply opening files with native quantities.
   :reqjson string[optional] adjustments_csv: Manual movements for this revision only. Columns are ``timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason``. Use a positive amount and an in-year timestamp. For ``in`` movements choose ``income`` or ``neutral``. For ``out`` movements choose ``expense``, ``payment`` or ``neutral``. An optional EUR unit price applies to that row. A reason is required.
   :reqjson string[optional] policy: ``cost`` (default), ``lower_of_cost`` or ``annual_reset``.
   :reqjson string[optional] same_pool_swap: Swaps within one pool realize zero PnL. The default ``carry`` transfers the outgoing cost basis to the incoming units. With ``market``, the receipt price sets their cost basis.
   :reqjson string[optional] threshold: Fraction from ``"0"`` to ``"1"`` for the write-down threshold. Defaults to ``"0.05"`` (5 percent).
   :reqjson list[optional] mappings: Each record maps a native identifier or imported symbol in ``asset`` to a canonical rotki identifier in ``pool``. Each source can appear once.
   :reqjson list[optional] principal_protocols: Unique, nonblank counterparty identifiers. Book supported paired and direct protocol deposits and redemptions as principal. For a known single share balance, a partial redemption releases principal in proportion to shares returned. A shortfall requires reconciliation. Proceeds above the released principal create a separate yield entry. Outstanding shares without principal or exhausted shares with principal require reconciliation. Defaults to an empty list.
   :reqjson list[optional] prices: Each record has ``asset``, integer ``timestamp``, non-negative decimal string ``price`` and ``reason``. Supply one EUR price per asset and timestamp within the year. For the closing quote use exactly midnight on January 1 of the following year.
   :reqjson string[optional] prices_csv: Bulk EUR quotes as CSV text with columns ``asset,timestamp,price,reason``. May accompany ``prices``. Asset and timestamp pairs must be unique across both sources.
   :reqjson list[optional] rules: Each record has non-empty, trimmed strings ``category``, ``contains``, ``treatment`` and ``reason``. Category and the substring in the event notes match case-insensitively. Choose ``income``, ``expense``, ``payment``, ``neutral``, ``exclude``, ``grant``, ``donation`` or ``invoiced``. Resolve overlapping matches with an explicit override.
   :reqjson list[optional] overrides: Each record has a distinct string ``ref``, a ``treatment`` and a non-empty ``reason``. Overrides take precedence over rules and accept all rule treatments plus ``receipt_units``.
   :reqjson string[optional] overrides_csv: Bulk decisions with columns ``ref,treatment,reason`` and the same treatments as ``overrides``. References must be unique across both sources and must exist in the replay.
   :reqjson list[optional] settlements: Each record has a distinct string ``ref``, invoice identifier ``invoice``, ``date`` in ``YYYY-MM-DD`` format, ``currency``, non-negative decimal strings ``amount`` and ``booked_eur``, and boolean ``fee_booked``. Set the flag for an outgoing fee already included in the invoice. If the underlying event changes, remove the invoice or verify the new link and include a new nonblank string ``review_reason``. The ZIP retains the reason in the settlement schedules.
   :reqjson list[optional] payments: For each confirmed receipt, combine ``location`` and ``tx_hash`` with the selected candidate's exact ``ref``, ``asset``, ``amount``, ``address``, ``source_digest`` and ``timestamp``. Use each reference and each location-hash pair at most once. The receipt is rechecked against history and marked ``invoiced``. The same reference cannot have an override (including CSV) or a settlement.
   :reqjson list[optional] kusama: Confirmed preview records with ``network``, ``kind``, ``address``, ``reference``, ``timestamp`` and ``amount``. Include ``extrinsic_index`` on every non-reward record and omit it on rewards. The API rechecks each staking event's uniqueness within its network and the correspondence between transaction hashes and indexes. Activity for the same extrinsic must agree on account and timestamp. Rewards are income and fees are expenses. Classify other movements before approval.
   :reqjson string[optional] notes: Reconciliation memo.
   :reqjson bool[optional] async_query: Defaults to false. If true, poll the returned task ID for the calculation outcome.

   :statuscode 200: Saved draft detail or a task ID for an asynchronous calculation.
   :statuscode 400: Invalid inputs, opening or parent. No revision is saved.
   :statuscode 401: No user is logged in.
   :statuscode 404: Annual close disabled on the server or for this profile.
   :statuscode 409: The parent is stale or a report is incomplete or inconsistent.

.. http:post:: /api/(version)/annual-close

   Approve exactly one saved draft by sending ``{"identifier": 12}``. Approval
   is permanent. To correct a close, calculate a new revision and approve it
   separately. Older drafts cannot supersede a newer approval. Approval reconciles
   the journal, custody balances and cost schedules, and checks that history matches the saved
   digest using the same ``principal_protocols`` selection. This includes transaction
   references and counterparty evidence for native onchain events. The journal
   stores available address and counterparty pairs in ``source_details``.
   Bank rows include a fingerprint of the bank transaction metadata in that
   evidence. A changed payer requires a new invoice review. Approval also checks
   the linked history again.
   Recalculate drafts that predate ``history_version`` 7 or whose same-year
   approval has changed. Each linked opening must
   still reference the highest approved ID for its year. If a prior year changes,
   recalculate the affected years in order, starting with the first one that used
   the replaced opening. An independent opening starts a new chain. Existing
   revisions keep their selected parent and remain available for download.
   Concurrent writes trigger another verification outside the database writer.
   If three attempts fail to obtain a stable snapshot, retry approval. Changes
   to unrelated settings do not invalidate the draft.

   :reqjson int identifier: The revision to approve. No edits are accepted.
   :statuscode 200: The same detail with ``approved`` set to true.
   :statuscode 400: Invalid request.
   :statuscode 401: No user is logged in.
   :statuscode 404: Annual close disabled on the server or for this profile, or revision missing.
   :statuscode 409: Already approved, invalid report, blocking issues, changed history or stale parent.

.. http:get:: /api/(version)/annual-close/(identifier)/export

   Download the saved draft or approved revision as an ``application/zip`` attachment.
   The ZIP contains ``main.csv``, ``pnl_sums.csv``, ``amount_sums.csv``, ``location_sums.csv``,
   ``cost_data.csv``, ``issues.csv``, ``settlements.csv`` and ``manifest.json``. An opening
   schedule adds ``starting_costs.csv``. A draft with missing quotes also includes
   ``missing_prices.csv``. Fill its price and reason columns for import as ``prices_csv``.
   By default, ``main.csv`` gives the running ``balance`` and ``cost`` of the affected
   pool on each row. Request ``?wide=true`` to append running columns for every pool.
   The manifest's ``mappings`` includes mappings inferred from opening positions.
   When mappings exist, ``cost_data.csv`` includes a ``mapped to`` column. Keep
   the mapping rows when importing the file. Only ``asset`` and ``mapped to``
   are populated on these rows. They preserve native asset identities even when
   all custody quantities have been pooled.
   The ``pooled`` column in ``location_sums.csv`` identifies pooled custody.
   Rows with ``pooled=true`` require pooled custody on import. For an ambiguous
   fork, supply verified native quantities with ``pooled=false``. Older mapped
   exports without a custody flag can also require this verification.
   ``main.csv`` adds the columns ``receipt_protocol``, ``receipt_underlying`` and
   ``receipt_delta`` only when the journal contains a ``receipt_units`` row.
   Confirmed payments add ``payments.csv`` with ``location,tx_hash,ref,asset,amount,address,timestamp``.
   Confirmed Kusama entries add ``kusama.csv`` with
   ``network,kind,address,reference,timestamp,amount,extrinsic_index``.
   The last column is blank on reward rows.
   The manifest records SHA-256 digests of CSV text submitted for calculation.
   Raw preview uploads are excluded from the revision and the ZIP. The download uses
   the saved data without recalculation. In ``pnl_sums.csv``, ``kind=category``
   identifies event categories and ``kind=total`` identifies the four totals.
   The pool roll-forward in ``amount_sums.csv`` separates opening quantities
   and costs, priced additions and removals, event PnL and closing adjustments.
   A comparison includes ``changes.csv`` with signed differences, and
   ``position_changes.csv`` when balances or lending receipts differ.
   Changed invoice settlements add ``settlement_changes.csv``.
   An adjusted parent opening adds ``opening_changes.csv`` and
   ``opening_position_changes.csv``. The manifest sets ``opening`` to
   ``adjusted_parent`` and records ``opening_change_reason`` and the
   ``opening_changes`` summary with ``revision_id``, ``changed_pools``,
   ``changed_positions`` and signed ``carry``. The raw opening CSVs are excluded.
   Use ``location_sums.csv`` with ``cost_data.csv`` to open a subsequent year,
   or select the latest approved prior-year revision directly.

   :param int identifier: The revision to export.
   :query bool wide: Optional. Limited to 4,096 pools and 1,000,000 journal row and pool combinations.
   :statuscode 200: ZIP bytes without a JSON wrapper.
   :statuscode 400: Invalid parameters or wide journal size limit exceeded.
   :statuscode 401: No user is logged in.
   :statuscode 404: Annual close disabled on the server or for this profile, or revision missing.
   :statuscode 409: The stored revision is incomplete or inconsistent.


Cost basis of history events
==============================

.. http:post:: /api/(version)/history/events/cost_basis

   Doing a POST on this endpoint will return the cost basis that is materialized for each of the given history events: the lots that an acquisition created and where their basis comes from, and the lots that a disposal consumed along with what it realized. Nothing is computed by the query.

   .. note::
      This endpoint is only available when the experimental accounting update is enabled.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/history/events/cost_basis HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"event_identifiers": [12, 57]}

   :reqjson list[int] event_identifiers: The identifiers of the history events to return the cost basis of. Between 1 and 500.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "entries": {
                  "12": [{
                      "direction": "receive",
                      "location": "ethereum",
                      "location_label": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
                      "protocol": null,
                      "asset": "ETH",
                      "method": "fifo",
                      "lot_ids": ["12"],
                      "basis_per_unit": "1000",
                      "basis_source": "price_oracle"
                  }],
                  "57": [{
                      "direction": "spend",
                      "location": "ethereum",
                      "location_label": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
                      "protocol": null,
                      "asset": "ETH",
                      "method": "fifo",
                      "lots": [{
                          "lot_id": "12",
                          "acquired_at": 1675209600,
                          "amount": "0.5",
                          "basis_per_unit": "1000",
                          "taxable": true,
                          "acquisition": {
                              "identifier": 12,
                              "group_identifier": "10x8d822b87407698dd869e830699782291155d0276c5a7e5179cb173608554e41f",
                              "location": "ethereum",
                              "location_label": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
                              "timestamp": 1675209600000
                          }
                      }],
                      "proceeds": "900",
                      "realized_pnl": "400",
                      "taxfree_pnl": "0",
                      "basis_removed": "500",
                      "basis_remaining": "500"
                  }]
              },
              "stale": [],
              "method": "fifo"
          },
          "message": ""
      }

   :resjson object entries: A mapping of event identifier to its entries, one per bucket and direction that the event affected. An event that moves an asset between two accounts of the user has a ``"spend"`` and a ``"receive"`` entry. Events that affect no lots or are in ``stale`` are missing from the mapping.
   :resjson string direction: ``"receive"`` or ``"spend"``.
   :resjson string location: The location of the bucket. ``location_label``, ``protocol`` and ``asset`` are the rest of it. ``location_label`` and ``protocol`` can be null.
   :resjson string method: The cost basis method the entry was computed with.
   :resjson list[string] lot_ids: Receive only. The lots that the event added to the bucket. A lot is named after the identifier of the history event that acquired it and keeps that name when it moves to another bucket, so for a transfer these are the lots carried over.
   :resjson string basis_per_unit: Receive only. The basis of each unit received, in the profit currency.
   :resjson string basis_source: Receive only. Where the basis comes from: ``"event_amount"`` for what was paid according to the events themselves, ``"price_oracle"`` for the market price, ``"transfer_in"`` for lots carried over from another bucket, ``"zero_cost"`` if acquired at no cost or no price was found, and ``"free_acquisition"``.
   :resjson list lots: Spend only. The lots consumed, in the order of the cost basis method. ``amount`` is what was taken from the lot, ``basis_per_unit`` its basis, which for the average cost basis method is the average of the bucket, and ``taxable`` is false if the lot was held for longer than the tax free period. ``acquired_at`` is when the lot was acquired in seconds, and ``acquisition`` the history event that acquired it, or null if that event does not exist anymore.
   :resjson string proceeds: Spend only. What the amount spent was worth, in the profit currency. Null if it is not known, as for a move between two buckets of the user or an unpriced spend.
   :resjson string realized_pnl: Spend only. The taxable profit or loss realized. Null if the spend could not be priced.
   :resjson string taxfree_pnl: Spend only. The profit or loss on the lots held for longer than the tax free period. Null for a move between two buckets of the user or an unpriced spend.
   :resjson string basis_removed: Spend only. The total basis of the lots consumed.
   :resjson string basis_remaining: Spend only. The total basis of what the bucket holds after the event.
   :resjson list[int] stale: The requested event identifiers whose cost basis has not been processed yet or is waiting to be processed again.
   :resjson string method: The cost basis method that is currently set.

   :statuscode 200: The cost basis was returned successfully.
   :statuscode 400: Provided JSON is in some way malformed.
   :statuscode 401: No user is currently logged in.
   :statuscode 404: The accounting update is not enabled.
   :statuscode 500: Internal rotki error.


Get Binance Savings Interests History
=======================================

.. http:post:: /api/(version)/exchanges/(location)/savings

   Doing a POST on this endpoint will return all history events relating to interest payments for the specified location.
   .. note::

      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/exchanges/binance/savings HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"from_timestamp": 1451606400, "to_timestamp": 1571663098, "only_cache": false}

   :reqjson bool async_query: Boolean denoting whether this is an asynchronous query or not.
   :reqjson int limit: Optional. This signifies the limit of records to return as per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson int offset: This signifies the offset from which to start the return of records per the `sql spec <https://www.sqlite.org/lang_select.html#limitoffset>`__.
   :reqjson list[string] order_by_attributes: Optional. This is the list of attributes of the history by which to order the results. If none is given 'timestamp' is assumed. Valid values are: ['timestamp', 'location', 'amount'].
   :reqjson list[bool] ascending: Optional. False by default. Defines the order by which results are returned depending on the chosen order by attribute.
   :reqjson int from_timestamp: The timestamp from which to query. Can be missing in which case we query from 0.
   :reqjson int to_timestamp: The timestamp until which to query. Can be missing in which case we query until now.
   :reqjson bool only_cache: Optional.If this is true then the equivalent exchange/location is not queried, but only what is already in the DB is returned.
   :reqjson string location: This represents the exchange's name. Can only be one of `"binance"` or `"binanceus"`.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "entries": [
            {
              "timestamp": 1587233562,
              "location": "binance",
              "asset": "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F",
              "amount": "0.00987654",
              "event_type": "interest"
            },
            {
              "timestamp": 1577233578,
              "location": "binance",
              "asset": "eip155:1/erc20:0x4Fabb145d64652a948d72533023f6E7A623C7C53",
              "amount": "0.00006408",
              "event_type": "interest"
            }
          ],
          "entries_found": 2,
          "entries_limit": 100,
          "entries_total": 2,
          "total_value": "0.05502585",
          "assets": [
            "eip155:1/erc20:0x4Fabb145d64652a948d72533023f6E7A623C7C53",
            "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"
          ],
          "received": [
            {
              "asset": "eip155:1/erc20:0x4Fabb145d64652a948d72533023f6E7A623C7C53",
              "amount": "0.00006408",
              "value": "0.00070488"
            },
            {
              "asset": "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F",
              "amount": "0.00987654",
              "value": "0.05432097"
            }
          ]
        },
        "message": ""
      }

   :resjsonarr int timestamp: The timestamp at which the event occurred.
   :resjsonarr string location: A valid location at which the event happened.
   :resjsonarr string amount: The amount related to the event.
   :resjsonarr string asset: Asset involved in the event.
   :resjsonarr string message: It won't be empty if the query to external services fails for some reason.
   :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
   :resjson int entries_limit: The limit of entries if free version. -1 for premium.
   :resjson int entries_total: The number of total entries ignoring all filters.
   :resjson string total_value: Sum of the value for the assets received computed at the time of acquisition of each event in the user's main currency.
   :resjson list[string] assets: Assets involved in events ignoring all filters.
   :resjson list[object] received: Assets received with the total amount received for each asset and the aggregated value at time of acquisition in the user's main currency.

   :statuscode 200: The balances were returned successfully.
   :statuscode 400: Invalid location provided.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.
   :statuscode 502: An external service used in the query such as binance could not be reached or returned unexpected response.

Get all EVM Chains
===================

.. http:get:: /api/(version)/blockchains/evm/all

    Doing a GET request on this endpoint will return a list of all EVM chain IDs and their names and labels.

    **Example Request**

    .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/evm/all HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {}

    **Example Response**

    .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": [
                {"id": 1, "name": "ethereum", "label": "Ethereum"},
                {"id": 10, "name": "optimism", "label": "Optimism"},
                {"id": 56, "name": "binance", "label": "BNB Smart Chain"},
                {"id": 100, "name": "gnosis", "label": "Gnosis"},
                {"id": 137, "name": "polygon_pos", "label": "Polygon POS"},
                {"id": 250, "name": "fantom", "label": "Fantom"},
                {"id": 42161, "name": "arbitrum_one", "label": "Arbitrum One"},
                {"id": 8453, "name": "base", "label": "Base"},
                {"id": 43114, "name": "avalanche", "label": "Avalanche"},
                {"id": 42220, "name": "celo", "label": "Celo"}
            ],
            "message": ""
        }

    :resjsonarr result: Returns a list of all EVM chains IDs, their names and labels. ``name`` is what is used to describe the chain when dealing from/to the API. ``label`` is the label to use in the frontend to display the chain.
    :statuscode 200: Success
    :statuscode 500: Internal rotki error

Get avatar for an ens name
============================

.. http:get:: /api/(version)/avatars/ens/<ens_name>

   Doing a GET on this endpoint will return the avatar that is currently set for the provided ens name. If successful, responses include an `ETag` header for caching.

   **Example Request**

    .. http:example:: curl wget httpie python-requests

      GET /api/1/avatars/ens/rotki.eth HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {}

   :reqjson string ens_name: The ens name to check avatar for. It should have `.eth` postfix.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: image/png

   :statuscode 200: The avatar was successfully found and returned.
   :statuscode 304: Avatar image has not changed. Should be cached on the client. This is returned if the given `If-Match` or `If-None-Match` header match the `ETag` of the previous response.
   :statuscode 400: Invalid ens name provided (it doesn't end with `.eth`).
   :statuscode 404: There is no avatar set for the given ens name.
   :statuscode 409: Avatar was requested for an ens name that is not currently in the database or we couldn't query the blockchain.


Clear Icons/Avatars Cache
=================================

.. http:post:: /api/(version)/cache/<cache_type>/clear

   Doing a POST on this endpoint will clear the cache of avatars/icons depending on the ``cache_type``. Valid options of ``cache_type`` are ``icons`` & ``avatars``.

   **Example Request**

    .. http:example:: curl wget httpie python-requests

      POST /api/1/cache/icons/clear HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
         "entries": ["ETH", "BTC"]
      }

    .. http:example:: curl wget httpie python-requests

      POST /api/1/cache/avatars/clear HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
         "entries": ["rotki.eth", "nebolax.eth"]
      }

   :reqjsonarr optional[string] entries: An array of the icons/avatars to be cleared from the cache. All icons/avatars are deleted in the cache if ``null``.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

   :statuscode 200: The cache items were cleared successfully.
   :statuscode 400: Entries provided do not match the ``cache_type`` specified. Invalid ``cache_type`` provided.
   :statuscode 500: Internal rotki error


Event Mappings
================

.. http:get:: /api/(version)/history/events/type_mappings

  Doing a GET on this endpoint will return a mapping of history events types and subtypes to a mapping of ``EventCategory`` representations. We also return properties such ``icon``, ``label`` and ``color`` for event types.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

    GET /api/1/history/events/type_mappings HTTP/1.1
    Host: localhost:5042


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result":{
          "global_mappings":{
            "spend":{
              "fee": {"default": "gas"},
              "return wrapped": {"default": "send"},
              "donate": {"default": "donate"},
              "none": {"default": "send"}
            },
            "deposit":{
              "deposit asset": {
                  "default": "deposit",
                  "exchange": "exchange deposit"
              },
              "bridge": {"default": "bridge deposit"}
            }
          },
          "entry_type_mappings":{
            "eth withdrawal event":{
              "staking":{
                "remove asset":{
                    "is_exit":"stake exit",
                    "not_exit":"withdraw"
                }
              }
            }
          },
          "event_category_details":{
            "send":{
              "direction": "out",
              "group": "transfer",
              "counterparty_mappings": {
                "default": {
                  "label":"send",
                  "icon":"lu-arrow-up",
                  "color":"error"
            }}},
            "receive":{
              "direction": "in",
              "group": "transfer",
              "counterparty_mappings": {
                "default": {
                  "label":"receive",
                  "icon":"lu-arrow-down",
                  "color":"success"
            }}},
            "fee":{
              "direction": "out",
              "group": "expense",
              "counterparty_mappings": {
                "default": {
                  "label":"fee",
                  "icon":"lu-banknote",
                  "color":"error"
            }, "gas": {
                  "label":"gas fee",
                  "icon":"lu-flame",
                  "color":"error"
            }}}
          },
          "accounting_events_icons": {
            "trade": "lu-send-to-back",
            "fee": "lu-banknote"
          },
          "event_category_groups": {
            "trade": {"icon": "lu-arrow-left-right", "order": 10},
            "transfer": {"icon": "lu-arrow-right", "order": 20}
          }
        },
        "message": ""
      }

  :resjson object global_mappings: keys of this object are the history event types names and values are mappings of subtypes' names to the ``EventCategory`` mapping. Each mapping is either a simple {"default": "send"}, or a different one depending on specific string values. Such as "exchange". At the moment the only such possible values are "default" and "exchange".
  :resjson object entry_type_mappings: the keys of this mapping are entry types and it contains the combinations of event type and subtype that would overwrite the information in ``global_mappings`` only for that entry type.
  :resjson object event_category_details: This is a mapping of ``EventCategory`` to its direction and mapping of counterparty to details. For all the ``EventCategoryDetails`` mapping there is a ``"default"`` key mapping to the default details. For some exceptions there is also other keys which are counterparties. Such as for spend/fee and counterparty gas.
  :resjson object accounting_events_icons: Mapping of accounting event type to its corresponding icon name.
  :resjson object event_category_groups: Mapping of the groups of event categories to their icon and the order in which to show them.
  :resjson string group: The group to which the event category belongs.
  :resjson string label: Label to show in the frontend for the event type.
  :resjson string icon: Icon to be used by the frontend for this event type.
  :resjson string color[optional]: Optional color to apply to the icon

  :statuscode 200: Information was correctly generated
  :statuscode 500: Internal rotki error

Getting all available counterparties
=====================================

.. http:get:: /api/(version)/history/events/counterparties

   Doing a GET on this endpoint will return information for all the counterparties used for decoding events in the backend.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

    GET /api/1/history/events/counterparties HTTP/1.1
    Host: localhost:5042


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result":[
            {
              "identifier":"1inch-v1",
              "label":"1inch",
              "image":"1inch.svg"
            },
            {
              "identifier":"1inch-v2",
              "label":"1inch",
              "image":"1inch.svg"
            },
            {
              "identifier":"gas",
              "label":"gas",
              "icon":"lu-flame"
            },
            {
              "identifier":"hedgey",
              "label":"Hedgey",
              "image":"hedgey_dark.svg",
              "darkmode_image":"hedgey_light.svg"
            }
        ],
        "message": ""
      }

  :resjson string identifier: value used by the backend to represent the counterparty.
  :resjson string label: Name displayed in the frontend.
  :resjson string image: Optional. Relative path to the counterparty image. To be used mainly in light mode
  :resjson string darkmode_image: Optional. Relative path to the counterparty image to be used for dark mode.
  :resjson string icon: Optional. If given then this means the counterparty has no image but uses an icon from the icon set.

  :statuscode 200: Information was correctly generated
  :statuscode 500: Internal rotki error


Get all valid locations
========================

.. http:get:: /api/(version)/locations/all

   Doing a GET on this endpoint will return all the possible location values.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

    GET /api/1/locations/all HTTP/1.1
    Host: localhost:5042


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result":{
          "locations": {
            "ethereum": {"label": "Ethereum Mainnet", "image": "ethereum.svg"},
            "optimism": {"label": "Optimism", "image": "optimism.svg"},
            "ftx": {"label": "FTX", "image": "ftx.svg", "is_exchange": true},
            "kraken": {"label": "Kraken", "image": "kraken.svg", "is_exchange": true},
            "kucoin": {"label": "Kucoin", "image": "kucoin.svg", "is_exchange": true},
            "cryptocom": {"label": "Crypto.com", "image": "crypto_com.svg", "is_exchange": true},
            "external": {"label": "External", "icon": "lu-book-text"}
          }
        },
        "message": ""
      }

  :resjson list[string] locations: A mapping of locations to their details. Can contain `image` or `icon` depending on whether a known image should be used or an icon from the icon set. Additionally, it can contain a `display_name` if a special name needs to be used. An exchange location has `is_exchange` set to true. What setting up a connection needs is served by the connector endpoints: `/exchanges/supported` for exchanges and `/banks/supported` for banks.

  :statuscode 200: Information was correctly returned
  :statuscode 500: Internal rotki error

Refresh protocol data
========================

.. http:get:: /api/(version)/protocols/data/refresh

   Doing a GET on this endpoint will return the list of protocols that have caches and can be used by this endpoint.


  **Example Request**

  .. http:example:: curl wget httpie python-requests

    GET /api/1/protocols/data/refresh HTTP/1.1
    Host: localhost:5042


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": ["curve", "velodrome", "aerodrome", "yearn", "maker", "aave", "convex", "gearbox", "spark", "balancer_v1", "balancer_v2", "balancer_v3", "eth_withdrawals", "eth_blocks", "eth_validators_data", "merkl", "beefy_finance", "customized_events"],
        "message": ""
      }

  :resjson list[string] result: Values that can be used in this endpoint.

  :statuscode 200: List queried correctly.
  :statuscode 500: Internal rotki error


.. http:post:: /api/(version)/protocols/data/refresh

   Doing a POST on this endpoint will refresh the data for the selected protocol.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

    POST /api/1/protocols/data/refresh HTTP/1.1
    Host: localhost:5042

    Content-Type: application/json;charset=UTF-8

    {
        "cache_protocol": "curve"
    }


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Is true if the cache was refreshed successfully.

  :statuscode 200: Protocol data was correctly refreshed
  :statuscode 409: An issue during refreshing protocol data occurred
  :statuscode 500: Internal rotki error

Getting Metadata For Airdrops
===================================

.. http:get:: /api/(version)/airdrops/metadata

   Doing a GET on this endpoint will return metadata for all the airdrops that are supported by rotki.

   **Example Request**

   .. http:example:: curl wget httpie python-requests

    GET /api/1/airdrops/metadata HTTP/1.1
    Host: localhost:5042

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result":[
            {
               "identifier": "uniswap",
               "name": "Uniswap",
               "icon": "uniswap.svg",
               "icon_url": "https://raw.githubusercontent.com/rotki/data/main/airdrops/icons/uniswap.svg"
            },
            {
               "identifier": "1inch",
               "name": "1inch",
               "icon": "1inch.svg"
            }
         ],
         "message": ""
      }

   :resjson string identifier: The identifier of the airdrop.
   :resjson string name: The name of the airdrop.
   :resjson string icon: The icon of the airdrop.

   :statuscode 200: Information was correctly returned
   :statuscode 500: Internal rotki error
   :statuscode 502: Failed to fetch airdrop metadata from rotki's data repository.

Getting Metadata For Defi Protocols
==========================================

.. http:get:: /api/(version)/defi/metadata

   Doing a GET on this endpoint will return metadata for all the defi protocols that are supported by rotki.

   **Example Request**

   .. http:example:: curl wget httpie python-requests

    GET /api/1/defi/metadata HTTP/1.1
    Host: localhost:5042

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result":[
            {
               "identifier": "uniswapv1",
               "name": "Uniswap V1",
               "icon": "uniswap.svg"
            },
            {
               "identifier": "oneinch_liquidity",
               "name": "1inch Liquidity Protocol",
               "icon": "1inch.svg"
            }
         ],
         "message": ""
      }

   :resjson string identifier: The identifier of the defi protocol.
   :resjson string name: The name of the defi protocol.
   :resjson string icon: The icon of the defi protocol.

   :statuscode 200: Information was correctly returned
   :statuscode 500: Internal rotki error

Dealing with skipped external events
========================================

.. http:get:: /api/(version)/history/skipped_external_events

   Doing a GET on this endpoint will return a summary of skipped external events in the DB.


  **Example Request**

  .. http:example:: curl wget httpie python-requests

    GET /api/1/history/skipped_external_events HTTP/1.1
    Host: localhost:5042


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
            "locations": {
                "kraken": 5,
                "binance": 3
            },
            "total": 8
        },
        "message": ""
      }

  :resjson bool result: The mapping of skipped event locations to the number of skipped events per location.

  :statuscode 200: All okay
  :statuscode 500: Internal rotki error


.. http:put:: /api/(version)/history/skipped_external_events
.. http:patch:: /api/(version)/history/skipped_external_events

   PUT writes ``skipped_external_events.csv`` to the specified directory. PATCH downloads the CSV.
   When there are no skipped events, the CSV is empty and PUT replaces any previous export.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/history/skipped_external_events HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"directory_path": "/home/username/path/to/csvdir"}


   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure.
   :statuscode 200: File were exported successfully
   :statuscode 400: Provided JSON is in some way malformed or given string is not a directory.
   :statuscode 404: No file was found when trying to export the events in CSV.
   :statuscode 409: The CSV could not be written or replaced in the given directory.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: No permissions to write in the given directory. Check error message.
   :statuscode 500: Internal rotki error.


.. http:post:: /api/(version)/history/skipped_external_events

   Doing a POST on this endpoint will try to reprocess all skipped external events saved in the DB.


  **Example Request**

  .. http:example:: curl wget httpie python-requests

    POST /api/1/history/skipped_external_events HTTP/1.1
    Host: localhost:5042


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {"total": 10, "successful": 5},
        "message": ""
      }

  :resjson int total: The total number of skipped events that we tried to reprocess
  :resjson int successful: The number of skipped events that we reprocessed successfully and were thus deleted from the skipped events table.

  :statuscode 200: Reprocessing went fine.
  :statuscode 409: An issue occurred during reprocessing
  :statuscode 500: Internal rotki error


Liquidity pools
===============

With the accounting update enabled, mark contracts that represent liquidity pools on a
specific chain. The processor reads the full deposit history, including previous years.
Partial exits consume a proportional share of the remaining entry value and token quantities.

Hybrid mode compares quantities when the entry and exit contain the same nonempty set of
non-rebasing assets. For multiple assets, divide each withdrawn quantity by its attributable
deposit. The smallest ratio must be at least 95% of the largest. Otherwise hybrid uses value,
including for single-sided exits from multi-asset deposits. Missing prices prevent a value
calculation. Shares without a known deposit contribute no profit or loss.

Generated rewards and losses carry ``extra_data.lp_profit`` with the selected method,
resolved mode, pool, operation and exit event ID. In token mode, ``unmatched_assets`` records
signed amounts outside the comparison (positive for withdrawals and negative for deposits).
These events measure performance and have no wallet balance effect. Reruns preserve customized
events. Virtual Curve gauge deposits and withdrawals remain separate.

Uniswap V2 groups each pair separately and requires both underlying assets. Uniswap V3
and V4 positions use the position NFT. Increases add to the existing position. Partial
withdrawals use the liquidity removed as a fraction of the position before withdrawal.
A fee-only collection leaves principal intact. For V3 a decrease can precede collection
in a separate transaction. The processor uses stored receipts to link those events.
With no receipts, a same-pair addition can be attributed to a unique open position
for a subsequent full exit. An unresolved position or withdrawal fraction produces
a gap and prevents profit calculation for the affected exit.

Cost basis processing rechecks existing generated adjustments when their source history
or prices change, even if automatic profit creation is off. This refresh preserves
customized adjustments and does not create adjustments for unrelated exits.

.. http:get:: /api/(version)/accounting/liquidity_pools

   List user-marked pools.

   :query int chain_id: Optional numeric EVM chain ID.
   :resjson array result: Pools with ``chain_id``, checksummed ``address``, nullable checksummed ``lp_token_address`` (when separate from ``address``), nullable ``label`` and ``created_at`` in Unix seconds.

.. http:put:: /api/(version)/accounting/liquidity_pools

   Mark a pool and return the created record.

   :reqjson int chain_id: Numeric EVM chain ID.
   :reqjson string address: Pool contract address.
   :reqjson optional[string] lp_token_address: Share token contract address when different from ``address``.
   :reqjson optional[string] label: Display name.
   :statuscode 409: The pool is already marked on this chain.

.. http:delete:: /api/(version)/accounting/liquidity_pools

   Remove a pool from the user's list.

   :reqjson int chain_id: Numeric EVM chain ID.
   :reqjson string address: Pool contract address.
   :resjson bool result: True on success.
   :statuscode 404: The pool was not found on this chain.


Managing custom accounting rules
========================================

.. http:post:: /api/(version)/accounting/rules

   Doing a POST on this endpoint will allow querying the accounting rules by a list of possible values. This endpoint allows pagination.


  **Example Request**

  .. http:example:: curl wget httpie python-requests

      POST /api/1/accounting/rules HTTP/1.1
      Host: localhost:5042

      {
         "event_types":["deposit", "withdrawal"],
         "counterparties":["uniswap", "compound"]
      }

  :reqjsonarr optional[array[string]] event_types: List of possible event types to use while filtering.
  :reqjsonarr optional[array[string]] event_subtypes: List of possible event subtypes to use while filtering.
  :reqjsonarr optional[array[string]] counterparties: List of possible counterparties to use while filtering. Instead of a string a null value can also be given to mean counterparty being None.
  :reqjsonarr optional[array[int]] identifiers: List of rule identifiers to filter by. Only rules with these identifiers will be returned.
  :reqjsonarr optional[string] custom_rule_handling: Controls filtering of rules by event ID association. Possible values: 'all' (default - no filtering), 'only' (only rules with event IDs), 'exclude' (only rules without event IDs). Cannot be used together with event_ids when set to 'only' or 'exclude'.
  :reqjsonarr optional[array[int]] event_ids: List of specific group identifiers to filter accounting rules by. Only rules that apply to these specific events will be returned. Cannot be used together with custom_rule_handling when it's set to 'only' or 'exclude'.


  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
      "result":{
         "entries":[{
            "taxable":{"value": false},
            "count_cost_basis_pnl": {"value": true},
            "count_entire_amount_spend":{"value": false},
            "accounting_treatment":null,
            "identifier":2,
            "event_ids": [3234554],
            "event_type":"staking",
            "event_subtype":"spend",
            "counterparty":"compound"
         }],
         "entries_found":1,
         "entries_total":1,
         "entries_limit":-1
      },
      "message":""
      }

  :resjson array entries: List of all the rules with their identifier. For the meaning of each field refer to :ref:`accounting_rules_fields`
  :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
  :resjson int entries_limit: The limit of entries if free version. Always -1 for this endpoint.
  :resjson int entries_total: The number of total entries ignoring all filters.

  :statuscode 200: All okay
  :statuscode 409: Bad set of filters provided
  :statuscode 500: Internal rotki error


.. http:put:: /api/(version)/accounting/rules

  Doing a PUT request on this endpoint will allow to create a new accounting rule.

  .. note::
     When you provide ``event_ids``, rotki first removes those events from any existing rules. It reuses an event-specific rule only if the type, subtype, counterparty, rule properties and linked settings match. Otherwise, it creates a new rule.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      PUT /api/1/accounting/rules HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
         "taxable": {"value": true},
         "count_entire_amount_spend":{"value": false, "linked_setting": "include_crypto2crypto"},
         "count_cost_basis_pnl":{"value": true},
         "event_type":"staking",
         "event_subtype":"spend",
         "event_ids": [12345],
         "counterparty": "compound",
         "accounting_treatment":"swap"
      }

  .. _accounting_rules_fields:

  :reqjsonarr object taxable: If ``value`` is set to ``true`` if the event should be considered as taxable. Allows to link the property to an accounting setting.
  :reqjsonarr object count_entire_amount_spend: If ``value`` is set to ``true`` then the entire amount is counted as a spend. Which means an expense (negative pnl). Allows to link the property to an accounting setting.
  :reqjsonarr object count_cost_basis_pnl: If ``value`` is set to ``true`` then we also count any profit/loss the asset may have had compared to when it was acquired. Allows to link the property to an accounting setting.
  :reqjsonarr string linked_setting: If it takes any value this property will take the value of the provided setting. Can be either `include_gas_costs` or `include_crypto2crypto`.
  :reqjsonarr string event_type: The event type that the rule targets.
  :reqjsonarr string event_subtype: The event subtype that the rule targets.
  :reqjsonarr optional[string] counterparty: The counterparty that the rule targets.
  :reqjsonarr accounting_treatment: Special handling for related events. Use ``liquidity_pool`` for a pool join or exit, ``swap`` for a swap or ``basis_transfer`` for a basis transfer. Responses serialize ``liquidity_pool`` as ``liquidity pool``.
  :reqjsonarr optional[list[int]] event_ids: The identifiers (integer IDs) for a specified group of events. Only required when the rule should apply to certain events.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": true,
         "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Entry correctly stored.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data. Combination of type, subtype and counterparty already exists.
  :statuscode 500: Internal rotki error.


.. http:patch:: /api/(version)/accounting/rules

  Doing a PATCH on this endpoint allows to edit an accounting rule. Takes the same parameters as the PUT verb plus the identifier of the entry being updated.

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    PATCH /api/1/accounting/rules HTTP/1.1
    Host: localhost:5042
    Content-Type: application/json;charset=UTF-8

      {
         "identifier": 1,
         "taxable": {"value": true},
         "count_entire_amount_spend": {"value": false},
         "count_cost_basis_pnl":{"value": true},
         "event_type": "staking",
         "event_subtype": "spend",
         "counterparty": "uniswap",
         "accounting_treatment": "swap"
      }

  :ref:`accounting_rules_fields`

  :reqjsonarr integer identifier: The id of the rule being updated.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Entry correctly updated.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data. Entry doesn't exist. Combination of type, subtype and counterparty already exists.
  :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/accounting/rules

  Doing a DELETE on this endpoint allows deleting a rule by their identifier.

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    DELETE /api/1/accounting/rules HTTP/1.1
    Host: localhost:5042
    Content-Type: application/json;charset=UTF-8

    {
      "identifier": 2
    }

  :reqjsonarr integer identifier: The identifier of the rule that will be deleted

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Entry correctly deleted.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data. Or entry doesn't exist.
  :statuscode 500: Internal rotki error.


Accounting rules linkable properties
========================================
.. http:get:: /api/(version)/accounting/rules/info

   Doing a GET on this endpoint will return a mapping of the properties that can be linked for accounting rules.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      GET /api/1/accounting/rules/info HTTP/1.1
      Host: localhost:5042

  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
            "count_entire_amount_spend":["include_gas_costs", "include_crypto2crypto"],
            "count_cost_basis_pnl":["include_gas_costs", "include_crypto2crypto"],
            "taxable":["include_gas_costs", "include_crypto2crypto"]
         },
        "message": ""
      }


  :resjson object result: A mapping of the properties that can be linked to the list of settings configurations that can be used for that field.

  :statuscode 200: All okay
  :statuscode 500: Internal rotki error


Reset the accounting rules
==========================

.. http:put:: /api/(version)/accounting/rules/reset

   Doing a PUT on this endpoint replaces all accounting rules with the current defaults of rotki. It removes every customized rule, every rule for specific events and all unresolved conflicts. If the defaults can not be downloaded the existing rules are kept.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/accounting/rules/reset HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false}

   :reqjson bool async_query: Optional. Whether this is an asynchronous query. Defaults to false.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure.

   :statuscode 200: The rules were reset.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.
   :statuscode 502: The default rules could not be downloaded.


Solving conflicts in accounting rules
========================================
.. http:post:: /api/(version)/accounting/rules/conflicts

   Doing a POST on this endpoint will return the list of conflicts for accounting rules providing the local version and remote version to compare them. It allows pagination by ``limit`` and ``offset``.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      POST /api/1/accounting/rules/conflicts HTTP/1.1
      Host: localhost:5042

  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
      "result":{
         "entries":[
            {
               "local_id": 1,
               "local_data":{
                  "taxable":{
                     "value":true,
                     "linked_setting":"include_crypto2crypto"
                  },
                  "count_cost_basis_pnl":{
                     "value":true
                  },
                  "count_entire_amount_spend":{
                     "value":false,
                     "linked_setting":"include_crypto2crypto"
                  },
                  "accounting_treatment":"None",
                  "event_type":"spend",
                  "event_subtype":"return wrapped",
                  "counterparty":"compound"
               },
               "remote_data":{
                  "taxable":{
                     "value":false
                  },
                  "count_cost_basis_pnl":{
                     "value":false
                  },
                  "count_entire_amount_spend":{
                     "value":false
                  },
                  "accounting_treatment":"swap",
                  "event_type":"spend",
                  "event_subtype":"return wrapped",
                  "counterparty":"compound"
               }
            }
         ],
         "entries_found":1,
         "entries_total":1,
         "entries_limit":-1
      },
      "message":""
      }


  :resjson object result: An object, mapping identifiers to the local and remote version of the conflict.

  :statuscode 200: All okay
  :statuscode 401: No user is currently logged in
  :statuscode 500: Internal rotki error


.. http:patch:: /api/(version)/accounting/rules/conflicts

   Doing a PATCH on this endpoint will apply a conflict resolution method for the selected accounting rules.

  **Example Request**

  .. note::
     Either ``conflicts`` or ``solve_all_using`` need to be provided but not both together.

  .. http:example:: curl wget httpie python-requests

      PATCH /api/1/accounting/rules/conflicts HTTP/1.1
      Host: localhost:5042

      {"conflicts": [{"local_id": "1", "solve_using": "remote"}]}


  :reqjsonarr string local_id: The identifier of the rule that will be updated.
  :reqjsonarr string solve_using: Either ``remote`` or ``local``.
  :reqjsonarr string solve_all_using: Either ``remote`` or ``local``. If this is given it should be the only key in the request.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Conflicts resolved successfully.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Couldn't find the rule locally.
  :statuscode 500: Internal rotki error.


Managing calendar entries
==========================

.. http:post:: /api/(version)/calendar

   Doing a POST on this endpoint will allow querying the calendar entries by some of their attributes.


  **Example Request**

  .. http:example:: curl wget httpie python-requests

      POST /api/1/calendar HTTP/1.1
      Host: localhost:5042

      {
         "from_timestamp": 1977652400,
         "to_timestamp": 1977652511,
         "accounts": [{"address": "0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12"}, {"address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65", "blockchain": "gnosis"}],
         "counterparty": "ens"
      }

  :reqjsonarr optional[list[object]] accounts: List of addresses + their chain linked to the calendar events. The blockchain part can be omitted and it will return information for the address in all the chains.
  :reqjsonarr optional[integer] identifiers: List of identifiers linked to the calendar events.
  :reqjson optional[string] counterparty: Counterparty used to filter the events.
  :reqjson optional[string] name: Substring used to filter for in the ``name`` attribute when querying calendar events.
  :reqjson optional[string] description: Substring used to filter for in the ``description`` attribute when querying calendar events.
  :resjson int from_timestamp: The earliest timestamp of the events queried.
  :resjson int to_timestamp: The latest timestamp of the events queried.

  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result":{
          "entries":[
            {
              "identifier":1,
              "name":"ENS renewal",
              "description":"Renew yabir.eth extended",
              "counterparty":"ens",
              "timestamp":1977652411,
              "auto_delete":false,
              "address":"0xc37b40ABdB939635068d3c5f13E7faF686F03B65"
            },
            {
              "identifier":2,
              "name":"CRV unlock",
              "description":"Unlock date for CRV",
              "counterparty":"curve",
              "timestamp":1851422011,
              "auto_delete":false,
              "address":"0x2B888954421b424C5D3D9Ce9bB67c9bD47537d12"
            }
          ],
          "entries_found":2,
          "entries_total":2,
          "entries_limit":-1
        },
        "message": ""
      }

  :resjson array entries: List of all the calendar events with their identifier.
  :resjson int entries_found: The number of entries found for the current filter. Ignores pagination.
  :resjson int entries_limit: The limit of entries if free version. Always -1 for this endpoint.
  :resjson int entries_total: The number of total entries ignoring all filters.

  :statuscode 200: All okay
  :statuscode 401: No user is currently logged in.
  :statuscode 500: Internal rotki error


.. http:put:: /api/(version)/calendar

  Doing a PUT request on this endpoint will allow to create a new calendar entry.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      PUT /api/1/calendar HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "timestamp":1869737344,
        "name":"ENS renewal",
        "description":"Renew yabir.eth",
        "counterparty":"ens",
        "address":"0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
        "blockchain":"eth",
        "color": "ffffff",
        "auto_delete": true
      }

  .. _calendar_fields:

  :resjson integer timestamp: Timestamp of the event in the calendar.
  :resjson string name: Name of the event.
  :resjson optional[string] description: Longer description given to the event.
  :resjson string counterparty: A protocol counterparty given to the calendar event. Missing if it doesn't have a value.
  :resjson string address: Address linked to the calendar event. Missing if it doesn't have a value.
  :resjson bool auto_delete: Whether the entry is deleted automatically once it is over.
  :resjson string color: The color to render the event in the frontend with. Missing if it doesn't have a value.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": {"entry_id": 1},
         "message": ""
      }

  :resjson object result: object with the identifier of the calendar entry created.
  :statuscode 200: Entry correctly stored.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data.
  :statuscode 500: Internal rotki error.


.. http:patch:: /api/(version)/calendar

  Doing a PATCH on this endpoint allows to edit a calendar entry. Takes the same parameters as the PUT verb plus the identifier of the entry being updated.

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    PATCH /api/1/calendar HTTP/1.1
    Host: localhost:5042
    Content-Type: application/json;charset=UTF-8

      {
        "identifier": 1,
        "timestamp":1869737344,
        "name":"ENS renewal",
        "description":"Renew yabir.eth",
        "counterparty":"ens",
        "address":"0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
        "blockchain":"eth",
        "auto_delete": true
      }

  :ref:`calendar_fields`

  :reqjsonarr integer identifier: The id of the event being updated.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": {"entry_id": 1},
         "message": ""
      }

  :resjson object result: object with the identifier of the calendar entry updated.
  :statuscode 200: Entry correctly updated.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data. Event not found.
  :statuscode 500: Internal rotki error.


.. http:delete:: /api/(version)/calendar

  Doing a DELETE on this endpoint allows deleting a calendar event by their identifier.

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    DELETE /api/1/calendar HTTP/1.1
    Host: localhost:5042
    Content-Type: application/json;charset=UTF-8

    {
      "identifier": 2
    }

  :reqjsonarr integer identifier: The identifier of the event that will be deleted

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Entry correctly deleted.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data. Entry doesn't exist.
  :statuscode 500: Internal rotki error.


Managing calendar reminders
============================

.. http:post:: /api/(version)/calendar/reminders

   Doing a POST on this endpoint will allow querying the calendar reminders using the identifier of the associated calendar entry.


  **Example Request**

  .. http:example:: curl wget httpie python-requests

      POST /api/1/calendar/reminders HTTP/1.1
      Host: localhost:5042

      {"identifier": 1}

  :resjson int identifier: Identifier of the calendar entry linked to the reminder.

  **Example Response**

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result":{
          "entries":[
            {
              "identifier":1,
              "event_id": 1,
              "secs_before": 213234124,
              "acknowledged": true
            }, {
              "identifier":2,
              "event_id": 1,
              "secs_before": 2132341253,
              "acknowledged": false
            }
          ]
        },
        "message": ""
      }

  :resjson array entries: List of all the calendar reminders linked to the provided calendar event.

  :statuscode 200: All okay
  :statuscode 401: No user is currently logged in.
  :statuscode 500: Internal rotki error


.. http:put:: /api/(version)/calendar/reminders

  Doing a PUT request on this endpoint will allow to create new calendar reminder entries. If any of the entries fails to get added the key ``failed`` will be populated in the response.

  **Example Request**

  .. http:example:: curl wget httpie python-requests

      PUT /api/1/calendar/reminders HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
        "reminders": [
         {"secs_before": 1869737344, "event_id": 1},
         {"secs_before": 1869737344, "event_id": 100}
        ]
      }

  .. _calendar_reminder_fields:

  :resjson integer secs_before: Seconds before the event timestamp to trigger a notification.
  :resjson integer event_id: Identifier of a valid calendar entry.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": {"success": [1], "failed": [100]},
         "message": ""
      }

  :resjson object result: object with the ids of the events for which the reminders were created successfully and for which it failed. If none failed the failed key is not returned.
  :statuscode 200: Entry correctly stored.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data.
  :statuscode 500: Internal rotki error.


.. http:patch:: /api/(version)/calendar/reminders

  Doing a PATCH on this endpoint allows to edit a calendar reminder. Takes the same parameters as the PUT verb plus the identifier of the entry being updated.

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    PATCH /api/1/calendar/reminders HTTP/1.1
    Host: localhost:5042
    Content-Type: application/json;charset=UTF-8

      {
        "identifier": 1,
        "secs_before": 1869737344,
        "event_id": 1,
        "acknowledged": true
      }

  :ref:`calendar_reminder_fields`

  :reqjsonarr integer identifier: The id of the event being updated.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
         "result": {"entry_id": 1},
         "message": ""
      }

  :resjson object result: object with the identifier of the calendar reminder updated.
  :statuscode 200: Entry correctly updated.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data. Event not found.
  :statuscode 500: Internal rotki error.


.. http:delete:: /api/(version)/calendar/reminders

  Doing a DELETE on this endpoint allows deleting a calendar reminder by their identifier.

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    DELETE /api/1/calendar/reminders HTTP/1.1
    Host: localhost:5042
    Content-Type: application/json;charset=UTF-8

    {
      "identifier": 2
    }

  :reqjsonarr integer identifier: The identifier of the reminder that will be deleted

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": true,
        "message": ""
      }

  :resjson bool result: Boolean denoting success or failure.
  :statuscode 200: Entry correctly deleted.
  :statuscode 401: No user is currently logged in.
  :statuscode 409: Failed to validate the data. Entry doesn't exist.
  :statuscode 500: Internal rotki error.


Google Calendar
================

.. http:get:: /api/(version)/calendar/google

   Doing a GET on this endpoint returns whether a Google account is connected.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/calendar/google HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"authenticated": true, "user_email": "user@example.com"},
          "message": ""
      }

   :resjson bool authenticated: Whether a Google account is connected.
   :resjson string user_email: The email of the connected account, or null if there is none.

   :statuscode 200: Status successfully queried.
   :statuscode 400: The status could not be read.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:put:: /api/(version)/calendar/google

   Doing a PUT on this endpoint connects a Google account with the tokens of a finished OAuth flow. A failure to validate the tokens is reported with ``success`` set to false.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/calendar/google HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"access_token": "ACCESS_TOKEN", "refresh_token": "REFRESH_TOKEN"}

   :reqjson string access_token: The access token of the OAuth flow.
   :reqjson string refresh_token: The refresh token of the OAuth flow.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"success": true, "message": "Successfully authenticated with Google Calendar", "user_email": "user@example.com"},
          "message": ""
      }

   :resjson bool success: Whether the account was connected.
   :resjson string message: Describes the outcome.
   :resjson string user_email: The email of the connected account. Only present on success.

   :statuscode 200: The request was processed. Check ``success`` for the outcome.
   :statuscode 400: Provided JSON is in some way malformed, or the account could not be connected.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:post:: /api/(version)/calendar/google

   Doing a POST on this endpoint copies the calendar entries of rotki to the connected Google Calendar.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/calendar/google HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "success": true,
              "calendar_id": "",
              "events_processed": 0,
              "events_created": 0,
              "events_updated": 0,
              "message": "No calendar events found to sync"
          },
          "message": ""
      }

   :resjson string calendar_id: The identifier of the Google calendar. Empty if there was nothing to sync.
   :resjson int events_processed: The number of calendar entries that were processed.
   :resjson int events_created: The number of events created in Google Calendar.
   :resjson int events_updated: The number of events updated in Google Calendar. Unchanged events are skipped.
   :resjson array errors: Optional messages for individual events that could not be synced.

   :statuscode 200: The entries were synced.
   :statuscode 400: No account is connected or the sync failed.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: A Google Calendar sync is already running.
   :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/calendar/google

   Doing a DELETE on this endpoint disconnects the Google account.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      DELETE /api/1/calendar/google HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"success": true},
          "message": ""
      }

   :resjson bool success: True if the account was disconnected.

   :statuscode 200: The account was disconnected.
   :statuscode 400: The account could not be disconnected.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Statistics of history events
============================

.. http:post:: /api/(version)/statistics/events

  Doing a POST on this endpoint will query basic events statistics from the user DB.

  **Example Request**:

  .. http:example:: curl wget httpie python-requests

    POST /api/1/statistics/events HTTP/1.1
    Host: localhost:5042
    Content-Type: application/json;charset=UTF-8

    {
        "from_timestamp": 1704067200,
        "to_timestamp": 1735689599
    }

  :reqjsonarr integer from_timestamp: Start of the range used to query statistics. Defaults to 0.
  :reqjsonarr integer to_timestamp: End of the range used to query statistics. Defaults to now.

  **Example Response**:

  .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "message": "",
        "result": {
          "eth_on_gas": "0.21760082633497774",
          "eth_on_gas_per_address": {
            "0x01471dB828Cfb96Dcf215c57a7a6493702031EC1": "0.21760082633497774"
          },
          "gnosis_max_payments_by_currency": {
              "AED": "36.0",
              "EUR": "120.17",
              "THB": "13615.25",
              "USD": "85.0"
          },
          "top_days_by_number_of_transactions": [
              {
                "amount": 5,
                "timestamp": 1716715671
              }
          ],
          "trades_by_exchange": {
              "bybit": 4,
              "coinbase": 21,
              "kraken": 35
          },
          "transactions_per_protocol": [
            {
              "protocol": "ens",
              "transactions": 1
            }
          ],
          "transactions_per_chain": {
              "ARBITRUM_ONE": 1284,
              "BASE": 463,
              "ETHEREUM": 144,
              "GNOSIS": 1067,
              "OPTIMISM": 283,
              "POLYGON_POS": 186,
              "SCROLL": 17
          },
          "score": 1631
        },
        "status_code": 200
      }

  :resjson string eth_on_gas: Amount of ETH spent on gas.
  :resjson object eth_on_gas_per_address: Amount of ETH spent on gas per address.
  :resjson object gnosis_max_payments_by_currency: Object that maps currency symbol to the max amount paid in a single payments using that currency.
  :resjson list top_days_by_number_of_transactions: list with the top 10 days with more EVM transactions. Sorted in descending order.
  :resjson list transactions_per_protocol: Sorted list of per protocol interactions by number of transactions.
  :resjson object trades_by_exchange: number of trades executed on every tracked exchange.
  :resjson object transactions_per_chain: number of transactions that rotki tracks by chain for the user.
  :resjson int score: Score assigned to the stats.
  :statuscode 200: Data queried correctly.
  :statuscode 401: No user is currently logged in.
  :statuscode 500: Internal rotki error.

Data Issues
==============================

  All data issues endpoints require the experimental accounting update and return ``404`` when it
  is disabled.

  Data issue response objects include ``event_identifier`` and ``group_identifier`` for navigating
  to the history event and event group associated with the issue. Both are ``null`` for
  ``current_balance_mismatch`` issues, which are bucket-scoped and do not reference a history event.
  They also include ``suggested_actions``, a dynamically computed ordered list of machine-readable
  remediation hints (empty for terminal ``resolved`` or ``dismissed`` issues); each entry contains
  ``action``, ``params``, ``endpoint``, and ``requires_input``.

  Supported issue ``kind`` values are:

  * ``current_balance_mismatch``: Derived bucket balance differs from the observed current balance.
  * ``incomplete_swap``: Swap group missing a valid counterpart leg or containing an excluded leg.
    Payload includes ``group_identifier``, ``event_identifiers``, ``present_legs``,
    ``missing_or_excluded_reason`` (``ignored_asset``, ``ignored_action``, or
    ``missing_counterpart_leg``), and ``excluded_assets``.
  * ``invalid_event_amount``: History event has an invalid or negative amount.
  * ``missing_cost_basis``: Spend or transfer whose quantity exceeded available lots. Payload
    includes ``group_identifier``, ``requested_amount``, ``covered_amount``, ``uncovered_amount``,
    and ``fallback_basis`` (``"0"``).
  * ``missing_price``: Priced cost-basis event whose asset lacked a historical price. Payload
    includes ``group_identifier``, ``to_asset``, ``amount``, and ``direction`` (``receive``,
    ``spend``, ``fee``, or ``swap``).
  * ``negative_balance``: Derived bucket balance went negative at a history event.
  * ``rebasing_token``: Rebasing token bucket requiring historical balance reprocessing.
  * ``unmatched_bridge``: Bridge transaction leg with no matched counterpart.
  * ``unmatched_exchange_transfer``: Exchange transfer movement with no matched counterpart link.
    Payload includes ``group_identifier``, ``subtype`` (``spend`` or ``receive``), ``amount``, and
    optional ``tx_ref`` and ``address``.

  .. http:get:: /api/(version)/data_issues

    Lists issues from the data issues inbox. By default only non-terminal states are returned
    (``open``, ``auto_remediating`` and ``unresolved``).

    With ``pnl_report_scope=true`` and ``kind=missing_price``, the issues linked to the most
    PnL events come first, before pagination. Ties and all other queries use the latest
    ``ts_start`` first, then descending issue ID. The links describe the current calculation.
    Correcting a price can change which lots a disposal uses. An unknown impact can still
    be material.

    **Example Request**:

    .. sourcecode:: http

      GET /api/1/data_issues?state=open,unresolved&kind=negative_balance&location=ethereum&asset=ETH&limit=10&offset=0 HTTP/1.1
      Host: localhost:5042
      Accept: application/json

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "entries": [{
            "id": 1,
            "kind": "negative_balance",
            "location": "ethereum",
            "location_label": "0x0000000000000000000000000000000000000001",
            "protocol": null,
            "asset": "ETH",
            "event_identifier": 42,
            "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
            "ts_start": 1710000000000,
            "ts_end": 1710000000000,
            "severity": "warning",
            "state": "open",
            "auto_remediation_attempts": [],
            "payload": {
              "event_identifier": 42,
              "in_memory_negative_amount": "-1",
              "derived_balance_before_event": "0"
            },
            "suggested_actions": [],
            "created_at": 1710000100,
            "resolved_at": null
          }],
          "entries_found": 1,
          "entries_limit": -1
        },
        "message": ""
      }

    :query state: Optional comma separated or repeated list of states (``open``, ``auto_remediating``, ``unresolved``, ``resolved``, ``dismissed``). Ignored when ``manual_only`` is ``true``.
    :query kind: Optional comma separated or repeated list of issue kinds (``current_balance_mismatch``, ``incomplete_swap``, ``invalid_event_amount``, ``missing_cost_basis``, ``missing_price``, ``negative_balance``, ``rebasing_token``, ``unmatched_bridge``, ``unmatched_exchange_transfer``).
    :query location: Optional location filter.
    :query location_scope: Optional. How ``location`` matches. ``exact`` (default) matches only the given location. ``subtree`` also matches every location below it in the location tree, so ``{"location": "banks", "location_scope": "subtree"}`` matches every bank. The subtree of ``total`` is every location.
    :query location_label: Optional account/location label filter.
    :query asset: Optional asset identifier filter.
    :query event_identifiers: Optional comma-separated query parameter (e.g. ``event_identifiers=1,2,3``) or JSON list of positive integer history event identifiers (1 to 500 entries) to restrict results to issues tied to those events. Bucket-scoped issues (``event_identifier`` is ``null``) are excluded when this filter is set.
    :query manual_only: Optional boolean (default ``false``). When ``true``, returns only ``resolved`` issues that were manually resolved (``payload.resolution.manual`` is ``true``), overriding any ``state`` filter.
    :query from_timestamp: Optional lower bound as a Unix timestamp in seconds for issue time range overlap (compared against ``ts_end``, which is stored and returned in milliseconds).
    :query to_timestamp: Optional upper bound as a Unix timestamp in seconds for issue time range overlap (compared against ``ts_start``, which is stored and returned in milliseconds).
    :query pnl_report_scope: Optional boolean (default ``false``). When ``true``, returns only the open issues that affect the PnL report of the period given by ``pnl_from_timestamp`` and ``pnl_to_timestamp``. Combined with the other filters.
    :query pnl_from_timestamp: Optional start of the PnL report period as a Unix timestamp in seconds. Requires ``pnl_report_scope``.
    :query pnl_to_timestamp: Optional end of the PnL report period as a Unix timestamp in seconds, included in full. Requires ``pnl_report_scope``.
    :query limit: Optional pagination limit.
    :query offset: Optional pagination offset.
    :resjson list entries: Matching data issues, with parsed ``payload``, expanded ``auto_remediation_attempts``, and computed ``suggested_actions``.
    :resjson list entries.auto_remediation_attempts: Automatic checks and fixes in chronological order. With the accounting update enabled, premium users get historical balance checks for up to ten eligible wallet issues across chains with available archive nodes. Checks leave issue state and history events unchanged.
    :resjson object entries.auto_remediation_attempts.divergence: The latest ``balance_divergence`` attempt can include the on-chain divergence response. Its ``outcome`` is the search status. When evidence becomes stale, the API omits ``divergence`` and returns ``outcome`` set to ``stale``. Failed checks have ``success`` set to false.
    :resjson int entries.event_identifier: Identifier of the history event referenced by the issue, or ``null`` for bucket-scoped issues such as ``current_balance_mismatch``.
    :resjson string entries.group_identifier: Group identifier of the history event referenced by the issue. ``null`` for ``current_balance_mismatch`` issues.
    :resjson int entries.ts_start: Start of the issue time range as a Unix timestamp in milliseconds.
    :resjson int entries.ts_end: End of the issue time range as a Unix timestamp in milliseconds.
    :resjson list entries.suggested_actions: Ordered list of machine-readable remediation hints (``action``, ``params``, ``endpoint``, ``requires_input``). Empty for ``resolved`` and ``dismissed`` issues.
    :resjson object entries.missing_cost_basis_context: Present only on active ``missing_cost_basis`` issues. Covers the full history of the same account, protocol and asset at this location, even when the query restricts the report period or events.
    :resjson int entries.missing_cost_basis_context.open_issues_count: Number of active shortfalls in the bucket across all history.
    :resjson object entries.missing_cost_basis_context.first_shortfall: Earliest active shortfall, with integer ``issue_id``, nullable integer ``event_identifier``, Unix ``timestamp`` in milliseconds and nullable decimal string ``uncovered_amount``.
    :resjson object entries.missing_cost_basis_context.balance_stop: The bucket's negative-balance processing stop, or ``null``. Contains integer ``event_identifier``, Unix ``timestamp`` in milliseconds, decimal string ``negative_amount``, nullable integer ``issue_id`` (no active issue), nullable string ``group_identifier`` (event deleted) and boolean ``applies_to_first_shortfall``. The flag is true when the stop occurred at or before the first shortfall in historical balance order (timestamp, sequence index, event identifier). A deleted event at the same timestamp cannot establish that order.
    :resjson object entries.missing_cost_basis_context.balance_mismatch: The active current balance mismatch, or ``null``. Contains integer ``issue_id`` and ``observed_at`` (Unix milliseconds).
    :resjson object entries.missing_cost_basis_context.rebase_reconciliation: Optional comparison with a verified post-block balance for this wallet, asset and timestamp. The same measurement can appear on multiple issues. Count it once per wallet, asset and reconciliation event. Stale or incomplete measurements are omitted.
    :resjson int entries.missing_cost_basis_context.rebase_reconciliation.event_identifier: Event at which the balance was queried. The comparison is omitted if any active shortfall at that timestamp follows this event in balance replay order.
    :resjson int entries.missing_cost_basis_context.rebase_reconciliation.timestamp: Shared timestamp in milliseconds. One timestamp can span several blocks.
    :resjson int entries.missing_cost_basis_context.rebase_reconciliation.shortfalls_count: Active shortfalls at this timestamp across all pages.
    :resjson string entries.missing_cost_basis_context.rebase_reconciliation.uncovered_amount: Total units without basis for those shortfalls.
    :resjson string entries.missing_cost_basis_context.rebase_reconciliation.adjustment: Signed difference between the observed and derived balances.
    :resjson string entries.missing_cost_basis_context.rebase_reconciliation.unexplained_amount: Lower bound on units that the positive adjustment cannot explain, floored at zero. A zero value still leaves the acquisition time and cost unknown. This comparison creates no lots or income.
    :resjson object missing_cost_basis_summary: Present only when the kind filter selects just ``missing_cost_basis`` and all requested states are active.
    :resjson int missing_cost_basis_summary.groups_count: Number of distinct matching buckets before pagination and the group limit.
    :resjson list missing_cost_basis_summary.groups: Up to 100 buckets ordered by descending ``matching_issues_count``, then earliest ``first_shortfall.timestamp``, then bucket key. Each group has string fields ``location`` and ``asset``, nullable strings ``location_label`` and ``protocol``, and an integer ``matching_issues_count`` counting issues that pass the filters before pagination. It also has the same full-history ``first_shortfall``, ``balance_stop`` and ``balance_mismatch`` fields as the issue context.
    :resjson string entries.price_asset: Only for missing prices where the requested price belongs to a different asset from the balance bucket. Use this identifier for manual prices when present. A migrated token can still need its original price, ETH2 uses the ETH price, and Bitcoin Cash wallets use BTC prices for transactions before the chain split.
    :resjson int num_unpriced_events: Only for PnL report scope. Number of distinct events excluded from that period's realized PnL because their value is unknown. Inbox filters and pagination do not change this count.
    :resjson object entries.missing_price_impact: Only for scoped missing prices with a known link to a PnL event. ``direct`` is true if the issue's own event was excluded. ``affected_events_count`` counts distinct events in the period, including that direct event and any dependent events linked through lot basis or pricing inputs. ``affected_event_ids`` contains up to 100 of their history event IDs, direct event first. One issue can affect several events and an event can depend on multiple prices. A missing field means no exact link is known.
    :resjson int entries_found: Total matching entries before pagination.
    :resjson int entries_limit: The number of entries the user is allowed to query. Always ``-1`` because this endpoint is unlimited.
    :statuscode 200: Query was successful.
    :statuscode 400: Validation error.
    :statuscode 401: No user is currently logged in.

    For an active shortfall, ``suggested_actions`` starts with at most one related issue
    to review, in this priority order. Each uses ``params.issue_id``, an empty
    ``requires_input`` list and the endpoint ``GET /api/1/data_issues/{issue_id}``.

    * ``review_negative_balance`` when the stop applies and has an active issue.
    * ``review_first_shortfall`` when an earlier shortfall exists.
    * ``review_balance_mismatch`` when viewing the first shortfall with an active mismatch.

    **Example cost-basis response** for
    ``GET /api/1/data_issues?kind=missing_cost_basis&asset=ETH&limit=1&offset=0``
    (only the first action and relevant entry fields are shown). The stop event was deleted,
    so issue 2 points to the first shortfall on another page.

    .. sourcecode:: json

      {
        "result": {
          "entries": [{
            "id": 2,
            "kind": "missing_cost_basis",
            "missing_cost_basis_context": {
              "open_issues_count": 2,
              "first_shortfall": {
                "issue_id": 1, "event_identifier": 1, "timestamp": 1700000000000, "uncovered_amount": "1"
              },
              "balance_stop": {
                "issue_id": null, "event_identifier": 99, "group_identifier": null,
                "timestamp": 1690000000000, "negative_amount": "-1", "applies_to_first_shortfall": true
              },
              "balance_mismatch": null
            },
            "suggested_actions": [{
              "action": "review_first_shortfall", "params": {"issue_id": 1},
              "endpoint": "GET /api/1/data_issues/1", "requires_input": []
            }]
          }],
          "entries_found": 2,
          "entries_limit": -1,
          "missing_cost_basis_summary": {
            "groups_count": 1,
            "groups": [{
              "location": "ethereum", "location_label": "0x0000000000000000000000000000000000000001",
              "protocol": null, "asset": "ETH", "matching_issues_count": 2,
              "first_shortfall": {
                "issue_id": 1, "event_identifier": 1, "timestamp": 1700000000000, "uncovered_amount": "1"
              },
              "balance_stop": {
                "issue_id": null, "event_identifier": 99, "group_identifier": null,
                "timestamp": 1690000000000, "negative_amount": "-1", "applies_to_first_shortfall": true
              },
              "balance_mismatch": null
            }]
          }
        },
        "message": ""
      }

  .. http:get:: /api/(version)/data_issues/(issue_id)

    Returns a single data issue with parsed ``payload``, expanded ``auto_remediation_attempts``,
    and computed ``suggested_actions``. Active ``missing_cost_basis`` issues also include ``missing_cost_basis_context``.
    For missing prices, ``price_asset`` identifies the asset to price when it differs from ``asset``.

    Deleting a history event or replacing it during transaction redecoding removes all issues
    whose ``event_identifier`` points to that event, including dismissed and resolved issues.
    Requests for those issue IDs then return ``404``. Bucket-scoped issues are kept.

    **Example Request**:

    .. sourcecode:: http

      GET /api/1/data_issues/1 HTTP/1.1
      Host: localhost:5042
      Accept: application/json

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "id": 1,
          "kind": "negative_balance",
          "location": "ethereum",
          "location_label": "0x0000000000000000000000000000000000000001",
          "protocol": null,
          "asset": "ETH",
          "event_identifier": 42,
          "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
          "ts_start": 1710000000000,
          "ts_end": 1710000000000,
          "severity": "warning",
          "state": "auto_remediating",
          "auto_remediation_attempts": [{"strategy": "reprocess_event", "success": false}],
          "payload": {
            "event_identifier": 42,
            "in_memory_negative_amount": "-1",
            "derived_balance_before_event": "0"
          },
          "suggested_actions": [],
          "created_at": 1710000100,
          "resolved_at": null
        },
        "message": ""
      }

    :statuscode 200: Query was successful.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The issue id does not exist.

  .. http:patch:: /api/(version)/data_issues/(issue_id)/dismiss

    Dismisses a data issue.

    **Example Request**:

    .. sourcecode:: http

      PATCH /api/1/data_issues/1/dismiss HTTP/1.1
      Host: localhost:5042
      Accept: application/json

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "id": 1,
          "state": "dismissed",
          "kind": "negative_balance",
          "location": "ethereum",
          "location_label": "0x0000000000000000000000000000000000000001",
          "protocol": null,
          "asset": "ETH",
          "event_identifier": 42,
          "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
          "ts_start": 1710000000000,
          "ts_end": 1710000000000,
          "severity": "warning",
          "auto_remediation_attempts": [],
          "payload": {
            "event_identifier": 42,
            "in_memory_negative_amount": "-1",
            "derived_balance_before_event": "0"
          },
          "suggested_actions": [],
          "created_at": 1710000100,
          "resolved_at": null
        },
        "message": ""
      }

    :statuscode 200: Issue was dismissed.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The issue id does not exist.

  .. http:patch:: /api/(version)/data_issues/(issue_id)/resolve_manually

    Marks a data issue as manually resolved, optionally recording a resolution ``note`` and a
    structured ``disposition``.

    **Example Request**:

    .. sourcecode:: http

      PATCH /api/1/data_issues/1/resolve_manually HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"disposition": "confirm_zero_basis", "note": "Confirmed zero acquisition cost"}

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "id": 1,
          "state": "resolved",
          "kind": "missing_cost_basis",
          "location": "ethereum",
          "location_label": "0x0000000000000000000000000000000000000001",
          "protocol": null,
          "asset": "ETH",
          "event_identifier": 42,
          "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
          "ts_start": 1710000000000,
          "ts_end": 1710000000000,
          "severity": "warning",
          "auto_remediation_attempts": [],
          "payload": {
            "event_identifier": 42,
            "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
            "requested_amount": "1",
            "covered_amount": "0",
            "uncovered_amount": "1",
            "fallback_basis": "0",
            "resolution": {
              "manual": true,
              "disposition": "confirm_zero_basis",
              "note": "Confirmed zero acquisition cost"
            }
          },
          "suggested_actions": [],
          "created_at": 1710000100,
          "resolved_at": 1710000200
        },
        "message": ""
      }

    :reqjson string note: Optional resolution note.
    :reqjson string disposition: Optional structured resolution disposition. Supported values are ``"confirm_zero_basis"`` (valid only for ``missing_cost_basis`` issues) and ``"dismiss_as_standalone"`` (valid only for ``incomplete_swap`` issues, marking cost basis stale from ``ts_start`` so the leg is reprocessed as standalone). Recorded under ``payload.resolution.disposition``.
    :statuscode 200: Issue was manually resolved.
    :statuscode 400: Validation error (including an unknown ``disposition``).
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The issue id does not exist.
    :statuscode 409: The issue cannot be resolved from its current state (for example ``dismissed``) or ``disposition`` is not valid for the issue kind.

  .. http:patch:: /api/(version)/data_issues/(issue_id)/reopen

    Reopens a previously ``resolved`` or ``dismissed`` data issue, transitioning it back to
    ``open``, clearing ``payload.resolution``, and resetting ``resolved_at`` to ``null``. Marks
    cost basis stale from ``ts_start`` when reopening an auto-resolved or dismissed cost-basis
    issue or an ``incomplete_swap`` issue resolved with ``dismiss_as_standalone``.
    A reopened ``missing_cost_basis`` issue includes the same ``missing_cost_basis_context``
    and suggested review action, when applicable, as the single-issue GET response.

    **Example Request**:

    .. sourcecode:: http

      PATCH /api/1/data_issues/1/reopen HTTP/1.1
      Host: localhost:5042
      Accept: application/json

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "id": 1,
          "state": "open",
          "kind": "missing_cost_basis",
          "location": "ethereum",
          "location_label": "0x0000000000000000000000000000000000000001",
          "protocol": null,
          "asset": "ETH",
          "event_identifier": 42,
          "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
          "ts_start": 1710000000000,
          "ts_end": 1710000000000,
          "severity": "warning",
          "auto_remediation_attempts": [],
          "payload": {
            "event_identifier": 42,
            "group_identifier": "10x64f1982504ab714037467fdd45d3ecf5a6356361403fc97dd325101d8c038c4e",
            "requested_amount": "1",
            "covered_amount": "0",
            "uncovered_amount": "1",
            "fallback_basis": "0"
          },
          "suggested_actions": [
            {
              "action": "add_acquisition",
              "params": {
                "asset": "ETH",
                "amount": "1",
                "timestamp": 1710000000000,
                "location": "ethereum",
                "location_label": "0x0000000000000000000000000000000000000001"
              },
              "endpoint": "PUT /api/1/history/events",
              "requires_input": ["entry_type", "sequence_index", "timestamp", "event_type", "event_subtype", "amount"]
            },
            {
              "action": "match_transfer",
              "params": {"external": false},
              "endpoint": "PUT /api/1/history/events/match/asset_movements",
              "requires_input": ["asset_movement", "matched_events"]
            },
            {
              "action": "confirm_zero_basis",
              "params": {"disposition": "confirm_zero_basis"},
              "endpoint": "PATCH /api/1/data_issues/1/resolve_manually",
              "requires_input": []
            }
          ],
          "created_at": 1710000100,
          "resolved_at": null
        },
        "message": ""
      }

    :statuscode 200: Issue was reopened.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The issue id does not exist.
    :statuscode 409: The issue cannot be reopened from its current state (only ``resolved`` or ``dismissed`` issues can be reopened).

  .. http:post:: /api/(version)/data_issues/(issue_id)/retry_auto_remediation

    Transitions an ``open`` or ``unresolved`` data issue to ``auto_remediating`` and schedules its
    background remediation task. Supported for ``rebasing_token`` (reprocesses historical balances
    from ``ts_start``) and ``unmatched_exchange_transfer`` (runs CEX transfer matching and
    verification for the issue). Idempotent for issues that are already ``auto_remediating``.

    **Example Request**:

    .. sourcecode:: http

      POST /api/1/data_issues/1/retry_auto_remediation HTTP/1.1
      Host: localhost:5042
      Accept: application/json

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "id": 1,
          "state": "auto_remediating",
          "kind": "unmatched_exchange_transfer",
          "location": "kraken",
          "location_label": "main",
          "protocol": null,
          "asset": "ETH",
          "event_identifier": 42,
          "group_identifier": "kraken-withdrawal-1",
          "ts_start": 1710000000000,
          "ts_end": 1710000000000,
          "severity": "warning",
          "auto_remediation_attempts": [],
          "payload": {
            "event_identifier": 42,
            "group_identifier": "kraken-withdrawal-1",
            "subtype": "spend",
            "amount": "1.5"
          },
          "suggested_actions": [
            {
              "action": "auto_match_exchange_transfer",
              "params": {},
              "endpoint": "POST /api/1/data_issues/1/retry_auto_remediation",
              "requires_input": []
            },
            {
              "action": "manual_match_event",
              "params": {"asset_movement": 42, "external": false},
              "endpoint": "PUT /api/1/history/events/match/asset_movements",
              "requires_input": ["matched_events"]
            },
            {
              "action": "resolve_as_external",
              "params": {"asset_movement": 42, "matched_events": [], "external": true},
              "endpoint": "PUT /api/1/history/events/match/asset_movements",
              "requires_input": []
            }
          ],
          "created_at": 1710000100,
          "resolved_at": null
        },
        "message": ""
      }

    :statuscode 200: Retry was queued or was already pending.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The issue id does not exist.
    :statuscode 409: Auto-remediation is not supported for the issue kind, the issue is in a terminal state, logout is in progress, or balance/remediation processing is already running.

Accounting Diagnosis
====================

These endpoints explain the state of the historical balance engine: why a balance bucket
stopped, what each event did to it and what the data issues rest on. They are read-only,
never query a remote, and compute every amount with decimal arithmetic, returned as a decimal
string. Timestamps carry their unit in the key name (``_ms`` for milliseconds, ``_s`` for
seconds). Every diagnosis includes a ``processing`` object with ``last_processing_ts_s``,
``stale_from_ts_ms`` (the earliest event whose derived balances are out of date, ``null`` if
none), ``revision`` (changes whenever events change) and ``observed_at_ts_s``.

A bucket is one ``(location, location_label, protocol, asset)`` balance. Each balance effect
reports the ``rule`` that produced it. Rules include ``wallet``, ``owned_address_transfer``,
``protocol_deposit_withdrawal``, ``protocol_liquidation``, ``delegation_migration`` and
``eigenpod_queue``. Rules that produce no effect include ``no_balance_direction``,
``ignored_cowswap_escrow``, ``ignored_exchange_transfer`` and ``ignored_exchange_internal_staking``.

For a verified EigenPod, ``eigenpod_queue`` moves ETH from the pod to a pending balance
with the pod address as ``location_label`` and ``eigenlayer`` as ``protocol``. An exact claim
releases the completed requests to the owner's Ethereum wallet. The request indices
must be consecutive from zero and the recipient must be the owner. A claim can cover
several requests and does not create another reward. The pod remains separate from
the set of tracked wallets unless the user explicitly tracks it.

For The Graph, ``delegation_migration`` moves delegated GRT from Ethereum to the Arbitrum
delegator. Withdrawals and migrations debit only the known principal and count any excess
as a reward. When there is no recorded Ethereum delegation, a migration credits the full
amount on Arbitrum without an Ethereum debit or inferred reward.

The issue explanation, bucket trace, transaction and bridge match diagnoses include
``asset_signals``: for each involved asset whose metadata looks deceptive, a list of flags out
of ``spam_flagged``, ``mixed_scripts`` (letters of several scripts, as in lookalike tokens),
``invisible_characters``, ``link_in_metadata`` and ``unknown_asset``. Asset names and symbols
themselves are not returned. A flag is evidence, not a verdict, and an asset without flags is not
vouched for.

All of them require the accounting update feature and return 404 when it is disabled.

  .. http:get:: /api/(version)/data_issues/diagnostics/health

    Whether the derived balances can be trusted. ``status`` is the first that applies of
    ``unprocessed``, ``processing_pending``, ``blocked`` (a bucket stopped), ``mismatch`` (a
    bucket with history disagrees with the chain), ``observed_only_mismatch`` (the only
    disagreements are holdings the account has no history of at all), ``unverified`` (buckets
    not compared or transactions pending decoding) and ``healthy``.

    **Example Request**:

    .. sourcecode:: http

      GET /api/1/data_issues/diagnostics/health HTTP/1.1
      Host: localhost:5042

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "status": "blocked",
          "feature_enabled": true,
          "settings": {"treat_eth2_as_eth": false, "auto_create_profit_events": true, "bridge_match_time_range_s": 14400, "bridge_match_amount_tolerance": "0.01", "reconciliation_tolerance": "0.000001"},
          "processing": {"last_processing_ts_s": 1710000100, "stale_from_ts_ms": null, "revision": "1710000100:0", "observed_at_ts_s": 1710000200, "has_unprocessed_events": false, "cost_basis_pending": true, "last_remediation_ts_s": null, "last_current_balance_detection_ts_s": null},
          "comparison_coverage": {"buckets_total": 3, "counts": {"blocked": 1, "not_compared": 0, "pending": 2, "reconciled": 0, "mismatch": 0}, "mismatch_breakdown": {"with_history": 0, "observed_only": 0, "observed_only_with_asset_signals": 0}, "reason_counts": {"pending": {"never_compared": 2}}},
          "stops": {"count": 1, "truncated": false, "entries": [{
            "bucket": {"location": "ethereum", "location_label": "0x443E1f9b1c866E54e914822B7d3d7165EdB6e9Ea", "protocol": null, "asset": "ETH"},
            "event_identifier": 3, "group_identifier": "10x64f1...", "event_timestamp_ms": 3000,
            "derived_balance_before_event": "0.6", "negative_amount": "-0.000000000000000001", "event_deleted": false
          }]},
          "pending_decoding": {"transactions_by_chain_id": {}, "total": 0},
          "issues": {"counts": [{"kind": "negative_balance", "state": "open", "count": 1}], "open_total": 1},
          "capabilities": {
            "diagnosis_uses_network": false,
            "archive_nodes_by_chain": {"ETH": {"archive": 1, "not_archive": 2, "unknown": 0}},
            "archive_queries_possible_for": ["ETH"]
          }
        },
        "message": ""
      }

    ``processing.cost_basis_pending`` indicates whether cost basis still needs processing.
    It remains visible when balances are current but the overall status reports a blocked
    or mismatched balance.

    ``capabilities.archive_nodes_by_chain`` counts the active RPC nodes of each chain by their
    saved archive probe (``unknown`` when not probed yet). Rebasing token reconciliation and the
    balance divergence search need an archive node; ``archive_queries_possible_for`` lists the
    chains that have one.

    ``comparison_coverage.mismatch_breakdown`` splits the ``mismatch`` buckets into those with
    history and those observed only, which are usually unsolicited airdrops.
    ``observed_only_with_asset_signals`` counts the observed-only ones whose asset metadata looks
    deceptive. Observed-only holdings are not assumed to be spam: one received in a transaction
    rotki missed looks the same.

    :statuscode 200: Health returned.
    :statuscode 401: No user is currently logged in.

  .. http:get:: /api/(version)/data_issues/diagnostics/issues

    Lists data issues like ``GET /data_issues``, accepting the same filters, in a compact form
    (including ``event_identifier`` and ``suggested_actions`` on each entry). ``groups`` gathers
    issues raised on the same transaction; that they share a cause is a hypothesis
    (``"shared_cause": "hypothesis"``). A ``current_balance_mismatch`` entry says whether it is
    ``observed_only``, a holding the account has no history of at all, and ``asset_signals`` flags
    the listed assets whose metadata looks deceptive.

    :statuscode 200: Issues returned, as ``{"entries": [...], "entries_found": 2, "asset_signals": {}, "groups": [{"group_identifier": "...", "issue_ids": [1, 2], "shared_cause": "hypothesis"}]}``.
    :statuscode 401: No user is currently logged in.

  .. http:get:: /api/(version)/data_issues/(issue_id)/explanation

    Explains one issue. ``facts`` holds what the evidence establishes (for example, for a negative
    balance ``derived_balance_before_event``, ``balance_after_event``, ``shortfall`` and
    ``bucket_stopped_at_this_event``, and for cost-basis issues their respective payload fields:
    ``to_asset``, ``amount`` and ``direction``; ``requested_amount``, ``covered_amount``,
    ``uncovered_amount`` and ``fallback_basis``; ``event_identifiers``, ``present_legs``,
    ``missing_or_excluded_reason`` and ``excluded_assets``; or ``subtype``, ``amount``,
    ``tx_ref`` and ``address``), ``hypotheses`` possible causes with their
    ``basis`` (``missing_inflow_history``, ``decimal_residue``, ``customized_transaction`` …),
    ``confirmed_conflicts`` contradictions between the issue and the bucket's real state (for
    example ``closed_issue_but_bucket_still_stopped``), plus ``trigger_event``,
    ``same_transaction_effects_on_bucket``, ``affected_later_history``,
    ``missing_prerequisites``, ``remediation_history``, ``suggested_actions`` and ``next_actions``.

    For active ``missing_cost_basis`` issues, ``facts.missing_cost_basis_context`` has the
    same fields as ``entries.missing_cost_basis_context`` in the list response.

    :statuscode 200: Explanation returned.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The issue id does not exist.

  .. http:post:: /api/(version)/data_issues/diagnostics/bucket_trace

    Replays the events of one bucket the way processing applies them, without writing.

    :reqjson string location: The bucket's location.
    :reqjson string location_label: The bucket's account. Optional.
    :reqjson string protocol: The bucket's protocol. Optional, omitted for a wallet bucket.
    :reqjson string asset: The bucket's asset identifier.
    :reqjson int from_timestamp: Only return rows from this timestamp in milliseconds on. Optional.
    :reqjson int limit: Rows per page, 1 to 1000. Defaults to 200.
    :reqjson int offset: Row offset. When omitted the page starts a few rows before the stop.

    **Example Request**:

    .. sourcecode:: http

      POST /api/1/data_issues/diagnostics/bucket_trace HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"location": "ethereum", "location_label": "0x443E1f9b1c866E54e914822B7d3d7165EdB6e9Ea", "asset": "ETH"}

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "bucket": {"location": "ethereum", "location_label": "0x443E1f9b1c866E54e914822B7d3d7165EdB6e9Ea", "protocol": null, "asset": "ETH"},
          "processing": {"last_processing_ts_s": 1710000100, "stale_from_ts_ms": null, "revision": "1710000100:0", "observed_at_ts_s": 1710000200},
          "summary": {"rebasing_asset": false, "awaiting_rebase_reconciliation": false, "final_balance": "-0.000000000000000001", "stored_balance_mismatches": 0, "effects_total": 2, "stop_row_index": 1, "skipped_after_stop": 0, "derived_balances_stale": false},
          "stop": {"event_identifier": 3, "event_timestamp_ms": 3000, "negative_amount": "-0.000000000000000001", "...": "..."},
          "rows": [{
            "event_identifier": 3, "group_identifier": "10x64f1...", "timestamp_ms": 3000, "sequence_index": 0,
            "event_type": "spend", "event_subtype": "none", "event_asset": "ETH", "counterparty": null,
            "rule": "wallet", "direction": "out", "signed_amount": "-0.600000000000000001",
            "balance_before": "0.6", "balance_after": "-0.000000000000000001", "rebase_yield": null,
            "stored_balance": null, "status": "stop", "customized": false
          }],
          "pagination": {"offset": 0, "limit": 200, "total": 2, "truncated": false},
          "asset_signals": {}
        },
        "message": ""
      }

    ``status`` is ``applied``, ``stop``, ``negative_awaiting_rebase_reconciliation`` or
    ``skipped_after_stop``. ``stored_balance`` is the balance the last processing pass stored
    for the event; one that differs from ``balance_after`` reveals out of date metrics.

    ``asset_signals`` maps the assets whose metadata looks suspicious to their warning signs:
    ``spam_flagged``, ``mixed_scripts``, ``invisible_characters``, ``link_in_metadata`` or
    ``unknown_asset``.

    :statuscode 200: Trace returned.
    :statuscode 400: Invalid arguments.
    :statuscode 401: No user is currently logged in.

  .. http:post:: /api/(version)/data_issues/diagnostics/transaction

    Returns every event of a transaction with its mapping states, balance effects and their rule,
    the net effect per bucket and, for EVM transactions, a ``receipt_comparison`` of the net
    movement per account and asset shown by the saved receipt (ERC20 transfer logs, native
    value and internal transactions) against the decoded events. Gas fees are left out of the
    comparison. Only saved data is used.

    When the EVM transaction is available, ``transaction_metadata`` includes its block number,
    sender, recipient, native value in wei, method selector, receipt status, transaction type,
    log emitters and first topics, recognized signatures and nonzero internal transfers.
    Missing receipts have null status and type. The source is ``local_unverified`` because
    indexer errors may affect both the receipt comparison and decoded events.

    :reqjson string group_identifier: The transaction's event group identifier.
    :statuscode 200: The transaction diagnosis.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: No events for the group identifier.

  .. http:post:: /api/(version)/data_issues/diagnostics/bridge_match

    Explains the matching of a bridge leg: every candidate counterpart in the searched range with
    its ``tier`` or its ``rejection`` (``already_linked_or_ignored``, ``same_location``,
    ``amount_mismatch``, ``bridge_data_conflict``, ``counterparty_mismatch``,
    ``not_a_counterpart_event``, ``zksync_exit_requires_bridge_leg`` or
    ``outside_time_window``), the ``link_state``, ``missing_metadata`` and a ``conclusion`` of
    ``already_linked``, ``ignored``, ``unique_eligible_candidate``, ``ambiguous`` or
    ``zero_eligible_candidates``. Candidates up to three match windows away are listed as
    outside the window.

    :reqjson int event_identifier: The bridge leg's event identifier.
    :statuscode 200: The bridge match explanation.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The event does not exist or is not a bridge leg.

  .. http:post:: /api/(version)/data_issues/diagnostics/exchange_transfer_match

    Explains the matching of an exchange deposit or withdrawal: every candidate counterpart in the
    searched range with its ``rejection`` (``auto_ignored_movement``,
    ``krak_transfer_location_mismatch``, ``same_location``, ``protocol_counterparty``,
    ``conflicting_exchange_event``, ``approval_event``, ``internal_transfer``,
    ``wrong_direction``, ``already_linked``, ``amount_mismatch`` or ``outside_time_window``, and
    ``null`` for an eligible one), the ``link_state`` and a ``conclusion`` of ``already_linked``,
    ``ignored``, ``auto_ignored``, ``unique_eligible_candidate``, ``ambiguous`` or
    ``zero_eligible_candidates``. Candidates up to three match windows away are listed as outside
    the window. Gas fees are only counted, under ``gas_fee`` in ``rejection_counts``. At most 50
    candidates are listed, and ``candidates_truncated`` says whether there were more.

    :reqjson int event_identifier: The identifier of the deposit or withdrawal event.
    :statuscode 200: The exchange transfer match explanation.
    :statuscode 400: Validation error.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The event does not exist or is not an exchange transfer, or the accounting update is disabled.

Remediation Plans
=================

A remediation plan is a previewed, bounded repair of the history. Creating it writes nothing
but the plan. Applying it is refused unless the plan is pending, unexpired (plans expire 30
minutes after creation) and its events unchanged since the preview, and only after an approval
whose method is recorded in the plan's audit trail. Two kinds exist: ``redecode`` (redecode
EVM transactions with the current decoders) and ``bridge_link`` (link a bridge leg with an
eligible counterpart).

  .. http:post:: /api/(version)/data_issues/remediation_plans

    Previews a repair and saves it as a pending plan.

    :reqjson string kind: ``redecode`` or ``bridge_link``.
    :reqjson list group_identifiers: For ``redecode``, the transactions to redecode, 1 to 20.
    :reqjson bool replace_customized: For ``redecode``, whether transactions with customized events are replaced. Otherwise they are previewed but marked ``blocked_by_customization``. Defaults to false.
    :reqjson int bridge_event_identifier: For ``bridge_link``, the bridge leg.
    :reqjson int matched_event_identifier: For ``bridge_link``, the counterpart. It must be a candidate ``bridge_match`` reports as eligible: one sharing the leg's exact transfer id, or one of the searched assets, inside the match window, that the matcher's classification accepts.
    :reqjson bool async_query: Whether to run the preview as an asynchronous task.

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "plan_id": "4f7a9d0c2b1e4c6a8d3f5e7b9a1c3d5e",
          "kind": "redecode",
          "state": "pending",
          "created_at_ts_s": 1710000000,
          "expires_at_ts_s": 1710001800,
          "evidence_revision": "9c1d...",
          "plan": {
            "items": [{
              "group_identifier": "10x64f1...", "status": "ready", "customized": false, "replace_customized": false,
              "event_diff": {"removed": [], "added": [], "changed": [{"sequence_index": 0, "changed_fields": ["event_type"], "current": {"event_type": "spend"}, "proposed": {"event_type": "receive"}}]},
              "bucket_effect_diff": [{"bucket": {"location": "ethereum", "location_label": "0x443E1f9b1c866E54e914822B7d3d7165EdB6e9Ea", "protocol": null, "asset": "ETH"}, "current_net": "-1", "proposed_net": "1", "difference": "2"}],
              "...": "..."
            }],
            "affected_buckets": [{"location": "ethereum", "location_label": "0x443E1f9b1c866E54e914822B7d3d7165EdB6e9Ea", "protocol": null, "asset": "ETH"}],
            "baseline": {"stops": [{"bucket": {"...": "..."}, "event_identifier": 1, "event_timestamp_ms": 1000}], "open_issue_ids": [1]},
            "expected_issue_impact": [{"issue_id": 1, "expectation": "may_change"}],
            "uncertainty": [{"code": "outcome_established_by_verification", "detail": "..."}],
            "applicable_items": 1
          },
          "result": null,
          "applied_at_ts_s": null,
          "audit": [{"timestamp_s": 1710000000, "action": "created", "details": {"kind": "redecode"}}]
        },
        "message": ""
      }

    :statuscode 200: The plan was created.
    :statuscode 400: Invalid arguments.
    :statuscode 401: No user is currently logged in.
    :statuscode 409: The plan cannot be created. ``result.code`` says why: ``invalid_scope``, ``unknown_group``, ``unknown_event``, ``not_a_bridge_leg``, ``already_linked`` or ``candidate_rejected``.

  .. http:get:: /api/(version)/data_issues/remediation_plans/(plan_id)

    Returns a plan in the same format, with its current ``state`` (``pending``, ``applying``,
    ``applied``, ``partially_applied``, ``failed``, ``rejected``, ``cancelled``, ``expired`` or
    ``stale``),
    its ``result`` once applied and its full ``audit`` trail.

    :statuscode 200: The plan.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: No such plan.

  .. http:post:: /api/(version)/data_issues/remediation_plans/(plan_id)/apply

    Applies a pending plan, reprocesses the affected range and verifies the outcome. The
    response is the plan with a ``verification`` object, as returned by the verification
    endpoint. Applying an applied plan is refused, so a repeated request applies nothing.

    An asynchronous apply can be cancelled with ``DELETE /tasks/(task_id)``. It stops between
    transactions: those already redecoded stay so, the plan becomes ``partially_applied`` (or
    ``cancelled`` if nothing was applied) and the affected range stays marked for reprocessing.

    :reqjson string approval_method: How the user approved the plan. Only ``mcp_elicitation`` is accepted.
    :reqjson int approved_at: When the user approved it, in seconds.
    :reqjson bool async_query: Whether to apply it as an asynchronous task.
    :statuscode 200: The plan was applied. Per item outcomes are in ``result.items``.
    :statuscode 400: Invalid arguments, including an unknown approval method.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: No such plan.
    :statuscode 409: The plan cannot be applied. ``result.code`` is ``approval_required``, ``plan_expired``, ``plan_not_pending``, ``plan_stale`` or ``nothing_to_apply``.

  .. http:patch:: /api/(version)/data_issues/remediation_plans/(plan_id)/reject

    Records that the user declined a pending plan, which can then never be applied.

    :reqjson string reason: Why it was declined. Defaults to ``declined``.
    :statuscode 200: The rejected plan.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: No such plan.
    :statuscode 409: The plan is not pending.

  .. http:get:: /api/(version)/data_issues/remediation_plans/(plan_id)/verification

    Reports whether an applied plan repaired what it targeted, read from the bucket processing
    stops rather than from issue states or job completion. ``verification.verdict`` is
    ``repaired``, ``partially_repaired``, ``not_repaired``, ``new_problems_revealed``,
    ``not_reevaluated`` (no processing pass has covered the change yet) or ``not_applied``.
    ``verification.buckets`` holds each affected bucket's outcome: ``stop_cleared``,
    ``stop_persisted``, ``stop_moved``, ``new_stop``, ``no_stop`` or ``not_reevaluated``.

    :statuscode 200: The plan with its verification.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: No such plan.

Historical Balance Queries
==============================

  .. http:post:: /api/(version)/balances/historical

    Gets historical balance data at a specific timestamp, calculated from processing of historical events.
    If asset is provided, returns balance for that specific asset. Otherwise returns balances for all assets.

    The response includes a ``processing_required`` flag that indicates whether historical events exist but haven't
    been processed yet. If ``processing_required`` is true, call ``POST /tasks/trigger`` to trigger
    processing, then retry this endpoint.

    Filtering by ``asset``, ``location``, ``location_label`` and ``protocol`` is applied before
    grouping. When ``group_by_account`` is true, the response returns separate records per matching
    ``location``, ``location_label``, ``protocol`` and ``asset`` bucket. The entries order is not
    guaranteed and clients should not rely on it.

    .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

    **Example Request (All Assets):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        { "timestamp": 1672531200 }

    **Example Request (Grouped by Account):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "timestamp": 1672531200,
          "group_by_account": true
        }

    **Example Request (Single Asset):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "timestamp": 1672531200,
          "asset": "BTC"
        }

    **Example Request (Filtered by Location):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "timestamp": 1672531200,
          "location": "ethereum"
        }

    **Example Request (Filtered by Location Label):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "timestamp": 1672531200,
          "location_label": "0x1234567890AbcdEF1234567890aBcdef12345678"
        }

    **Example Request (Filtered by Protocol):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "timestamp": 1672531200,
          "protocol": "aave"
        }

      :reqjsonarr integer timestamp: The timestamp to query the balance for
      :reqjsonarr string asset: (Optional) The asset identifier to query balance for. If not provided, returns balances for all assets.
      :reqjsonarr string location: (Optional) Filter balances by location (e.g., "ethereum", "kraken", "binance"). If not provided, returns balances across all locations.
      :reqjsonarr string location_scope: (Optional) How ``location`` matches. ``exact`` (default) matches only the given location. ``subtree`` also matches every location below it in the location tree, so ``{"location": "banks", "location_scope": "subtree"}`` matches every bank. The subtree of ``total`` is every location.
      :reqjsonarr string location_label: (Optional) Filter balances by location label (e.g., a specific wallet address). If not provided, returns balances across all location labels.
      :reqjsonarr string protocol: (Optional) Filter balances by protocol (e.g., "aave", "uniswap-v2"). If not provided, returns balances across all protocols.
      :reqjsonarr boolean group_by_account: (Optional, default false) If true, returns one record per location, location label, protocol and asset bucket instead of aggregating by asset.

    **Example Response (All Assets - data available):**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "processing_required": false,
            "entries": {
              "BTC": "2.0",
              "ETH": "10.0"
            }
          },
          "status_code": 200
        }

    **Example Response (Single Asset - data available):**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "processing_required": false,
            "entries": {
              "BTC": "2.0"
            }
          },
          "status_code": 200
        }

    **Example Response (Grouped by Account - data available):**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "processing_required": false,
            "entries": [
              {
                "location": "ethereum",
                "location_label": "0x52908400098527886E0F7030069857D2E4169EE7",
                "protocol": null,
                "asset": "ETH",
                "amount": "1.2",
                "is_liability": false
              },
              {
                "location": "ethereum",
                "location_label": "0x8617E340B3D01FA5F11F306F4090FD50E238070D",
                "protocol": null,
                "asset": "ETH",
                "amount": "0.8",
                "is_liability": false
              },
              {
                "location": "ethereum",
                "location_label": "0x52908400098527886E0F7030069857D2E4169EE7",
                "protocol": "aave_v3",
                "asset": "eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                "amount": "250.12",
                "is_liability": false
              }
            ]
          },
          "status_code": 200
        }

    **Example Response (processing required):**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "processing_required": true
          },
          "status_code": 200
        }

      :resjson bool processing_required: Whether historical events exist but need processing. If true, call the processing endpoint and retry.
      :resjson bool stale: Whether an edit at or before the requested timestamp may have invalidated the calculated balances. A stale result can omit entries until processing finishes.
      :resjson object entries: (Only present when data is available and ``group_by_account`` is false) A mapping of asset identifiers to their amount as string.
      :resjson list entries: (Only present when data is available and ``group_by_account`` is true) Records with ``location``, ``location_label``, ``protocol``, ``asset``, ``amount`` and ``is_liability`` (``true`` for liability tokens such as Aave v3/Spark debt tokens; ``false`` for other assets and for unknown asset identifiers).
      :statuscode 200: Historical balances returned
      :statuscode 400: Malformed query
      :statuscode 403: User does not have premium access
      :statuscode 404: No historical data found when ``group_by_account`` is true and neither processing nor recalculation is pending
      :statuscode 409: User is not logged in
      :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/balances/historical/current

    Gets current balances derived from processed historical events. This is equivalent to querying
    ``/balances/historical`` with the current timestamp and ``group_by_account`` set to true.
    Optional ``asset``, ``location``, ``location_label`` and ``protocol`` filters are applied before
    grouping, and omitted filters include all matching buckets. The entries order is not guaranteed
    and clients should not rely on it.

    .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/current HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "asset": "ETH",
          "location": "ethereum"
        }

      :reqjsonarr string asset: (Optional) The asset identifier to query balance for.
      :reqjsonarr string location: (Optional) Filter balances by location.
      :reqjsonarr string location_scope: (Optional) How ``location`` matches. ``exact`` (default) matches only the given location. ``subtree`` also matches every location below it in the location tree, so ``{"location": "banks", "location_scope": "subtree"}`` matches every bank. The subtree of ``total`` is every location.
      :reqjsonarr string location_label: (Optional) Filter balances by location label.
      :reqjsonarr string protocol: (Optional) Filter balances by protocol.

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "processing_required": false,
            "entries": [
              {
                "location": "ethereum",
                "location_label": "0x1234567890AbcdEF1234567890aBcdef12345678",
                "protocol": null,
                "asset": "ETH",
                "amount": "1.25",
                "is_liability": false
              }
            ]
          },
          "status_code": 200
        }

      :resjson bool processing_required: Whether historical events exist but need processing.
      :resjson list entries: (Only present when data is available) Records with ``location``, ``location_label``, ``protocol``, ``asset``, ``amount`` and ``is_liability`` (``true`` for liability tokens such as Aave v3/Spark debt tokens; ``false`` for other assets and for unknown asset identifiers).
      :resjson bool stale: Whether edits may have invalidated the current balances. A stale result can omit entries until processing finishes.
      :statuscode 200: Current derived historical balances returned
      :statuscode 400: Malformed query
      :statuscode 403: User does not have premium access
      :statuscode 404: No historical data found and neither processing nor recalculation is pending
      :statuscode 409: User is not logged in
      :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/balances/historical/assets

    Lists every asset an account had a positive balance in at any time, according to the processed
    historical events. Unlike ``/balances/historical/current``, assets whose latest balance is zero
    are included. Ignored assets are excluded unless ``include_ignored`` is true. This endpoint requires premium access and the
    accounting-update feature flag. It reads previously computed metrics; it does not run
    historical balance processing.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/assets HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "location_label": "0x1234567890AbcdEF1234567890aBcdef12345678",
          "location": "ethereum"
        }

      :reqjson string location_label: The account/address label to query.
      :reqjson string location: (Optional) Only list assets held in this location.
      :reqjson bool include_ignored: (Optional, default false) Also list ignored assets.

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "processing_required": false,
            "entries": ["ETH", "eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"]
          },
          "status_code": 200
        }

      :resjson bool processing_required: Whether there are events matching the filters that have not been processed yet.
      :resjson list entries: Asset identifiers sorted by identifier. Empty when the account has no processed balances.
      :statuscode 200: Assets returned
      :statuscode 400: Malformed query or unknown location label
      :statuscode 403: User does not have premium access
      :statuscode 404: Accounting-update feature flag disabled
      :statuscode 409: User is not logged in
      :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/balances/historical/events

    Gets bucket balances after each requested history event in a single batch. This
    endpoint requires premium access and the accounting-update feature flag.
    It reads previously computed metrics; it does not run historical balance processing.

    Each event selects its account (``location_label``) and asset, resolving replaced
    assets to their current identifier. Balances include all locations and protocols
    for that account and asset, not just the event's location. The cutoff follows
    historical processing order: timestamp in milliseconds, sequence index, then
    event identifier. Events sharing a timestamp can therefore have different balances.

    Zero balances are retained. Empty and null protocols represent the same wallet
    bucket and are returned as null. Events without an account, ignored assets, or
    scopes without computed metrics return an empty bucket list. Bucket order is not
    guaranteed. Duplicate event identifiers produce only one entry. An unknown event
    identifier rejects the entire request with HTTP 404.

    ``processing_required`` is evaluated separately at each event's cutoff. It can be
    true even when some bucket balances are available; those balances may be incomplete.
    No balance time series or fiat prices are included.

    ``stop`` is set for an event at or after the event that drove any bucket of its
    account and asset negative. Historical processing applies no further event to such
    a bucket, so the returned buckets hold the balance from before the stop and must
    not be shown as the balance after the event. It is the earliest such stop.

    .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/events HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "event_identifiers": [123, 124]
        }

      :reqjson list event_identifiers: Required list of 1 to 500 positive integer history event identifiers.
      :reqjson bool async_query: (Optional, default false) Run as an asynchronous task.

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "entries": {
              "123": {
                "processing_required": false,
                "buckets": [
                  {"location": "ethereum", "protocol": null, "balance": "5"}
                ],
                "stop": null
              },
              "124": {
                "processing_required": false,
                "buckets": [
                  {"location": "ethereum", "protocol": null, "balance": "5"}
                ],
                "stop": {"event_identifier": 124, "group_identifier": "10x4bc6...", "issue_id": 7}
              }
            }
          }
        }

      :resjson object entries: Results keyed by the string form of each requested event identifier. Each result contains ``processing_required``, ``buckets`` and nullable ``stop``. Each bucket contains ``location``, nullable ``protocol``, and an exact decimal ``balance`` string. A stop contains ``event_identifier``, ``group_identifier`` (null when the stopping event was deleted) and ``issue_id`` (the negative balance data issue of the stop, null when there is none).
      :statuscode 200: Bucket snapshots returned, including empty results
      :statuscode 400: Malformed query or event count outside 1 to 500
      :statuscode 403: User does not have premium access
      :statuscode 404: Unknown event identifier or accounting-update feature flag disabled
      :statuscode 409: User is not logged in
      :statuscode 500: Internal Rotki error

  .. http:get:: /api/(version)/balances/historical/reconciliation

    Reports which balances derived from history events agree with the balances rotki observed, and
    why the rest don't or were not compared. A bucket is one asset of an account, or of a protocol
    the account uses. Without a full account scope only the per-account counts are returned. Giving
    both ``location`` and ``location_label`` also returns the buckets of that account. This
    endpoint requires the accounting-update feature flag. It only reads saved data.
    ``check_blocker`` is null when ready, or ``busy``, ``stale``, ``never_processed`` or
    ``unprocessed``. ``pending_reasons`` lists distinct reasons across pending buckets.
    ``recovery`` lists the chains requiring decoding or a balance refresh, once per chain.
    Each entry contains the blockchain identifier ``chain``, booleans ``decode`` and
    ``refresh``, and ``detect_addresses``, the addresses needing token detection before
    refreshing balances. Only native assets and ERC-20 tokens on the same chain
    request a refresh. Missing NFT observations remain unknown and do not request
    detection. Decoding includes transactions still missing receipts.
    Refresh decisions use each bucket's latest observation, even if a different bucket
    has a newer observation than its saved comparison.

    **Example Request**:

    .. http:example:: curl wget httpie python-requests

      GET /api/1/balances/historical/reconciliation?location=ethereum&location_label=0x9531C059098e3d194fF87FebB587aB07B30B1306&status=mismatch HTTP/1.1
      Host: localhost:5042

    :query string location: Optional. Only report this location.
    :query string location_label: Optional. Only report this account. An empty value selects the buckets without an account.
    :query string asset: Optional. Only report assets whose identifier, symbol or name contains this text, case-insensitively.
    :query status: Optional comma separated or repeated list of statuses (``blocked``, ``not_compared``, ``pending``, ``reconciled``, ``mismatch``). Only filters ``buckets``, never the counts.
    :query int limit: Optional. Maximum number of buckets to return, between 1 and 500. Defaults to 50.
    :query int offset: Optional. Number of buckets to skip. Defaults to 0.

    **Example Response**:

    .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
        "result": {
          "stale": false,
          "processing": false,
          "totals": {"blocked": 0, "not_compared": 2, "pending": 0, "reconciled": 5, "mismatch": 1},
          "buckets_total": 8,
          "accounts": [{
            "location": "ethereum",
            "location_label": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
            "is_exchange": false,
            "counts": {"blocked": 0, "not_compared": 2, "pending": 0, "reconciled": 5, "mismatch": 1},
            "last_compared_at": 1710000200,
            "last_event_ts": 1710000000000,
            "history_synced_to": 1710000100,
            "buckets": [{
              "protocol": null,
              "asset": "ETH",
              "status": "mismatch",
              "reasons": [],
              "derived_balance": "1.5",
              "observed_balance": "1.4",
              "observed_at": 1710000150,
              "last_event_ts": 1710000000000,
              "issue_id": 12,
              "issue_kind": "current_balance_mismatch",
              "check": {
                "derived_balance": "1.5",
                "observed_balance": "1.4",
                "observed_at": 1710000150,
                "compared_at": 1710000200,
                "delta": "-0.1"
              },
              "stop": null
            }],
            "pagination": {"limit": 50, "offset": 0, "total": 1}
          }]
        },
        "message": ""
      }

    :resjson bool stale: Whether history events changed since the balances were last derived.
    :resjson bool processing: Whether balances are being processed right now.
    :resjson object totals: The number of buckets per status.
    :resjson int buckets_total: The number of buckets in all statuses.
    :resjson list[object] accounts: One entry per location and account.
    :resjson bool is_exchange: Whether the location is an exchange. Exchange balances are not compared.
    :resjson int last_compared_at: When a bucket of the account was last compared, in seconds, or ``null``.
    :resjson int last_event_ts: The timestamp of the last event behind the derived balance, in milliseconds, or ``null``.
    :resjson int history_synced_to: Up to when the account's transactions have been queried, in seconds, or ``null``.
    :resjson list[object] buckets: The buckets of the account. Only present when both ``location`` and ``location_label`` are given.
    :resjson list[string] reasons: Why the bucket was not compared or its comparison is not current, e.g. ``protocol_bucket``, ``observation_missing`` or ``history_not_synced``.
    :resjson object check: The last saved comparison, or ``null``. ``delta`` is the observed minus the derived balance.
    :resjson object stop: The event at which processing of the bucket stopped, or ``null``. Holds ``event_identifier``, ``event_timestamp`` (milliseconds), ``derived_balance_before_event``, ``negative_amount`` and ``group_identifier``.
    :resjson int issue_id: The data issue raised for the bucket, or ``null``.
    :resjson object pagination: The ``limit``, the ``offset`` and the ``total`` buckets matching the filters. Only present along with ``buckets``.
    :statuscode 200: Report returned.
    :statuscode 400: Validation error.
    :statuscode 401: No user is currently logged in.
    :statuscode 404: The accounting update is disabled.
    :statuscode 500: Internal rotki error.

  .. http:post:: /api/(version)/balances/historical/asset/series

    Gets historical balance series for one account and asset, grouped by matching
    location and protocol buckets. Each point is the bucket balance after the event at
    that timestamp. A point where the bucket was emptied has a ``"0"`` value.
    The entries order is not guaranteed and clients should not rely on it.
    The required selector is ``location_label`` and ``asset``. Optional ``location`` and
    ``protocol`` filters only narrow that selector; if omitted, matching locations and
    protocols are returned as separate series records.

    .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/asset/series HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "asset": "ETH",
          "location_label": "0x1234567890AbcdEF1234567890aBcdef12345678",
          "from_timestamp": 1714521600,
          "to_timestamp": 1714608000
        }

      :reqjsonarr string asset: The asset identifier to query balance series for.
      :reqjsonarr string location_label: The account/address label to query.
      :reqjsonarr integer from_timestamp: (Optional, default 0) Inclusive start timestamp.
      :reqjsonarr integer to_timestamp: (Optional, default now) Inclusive end timestamp.
      :reqjsonarr string location: (Optional) Filter balances by location.
      :reqjsonarr string location_scope: (Optional) How ``location`` matches. ``exact`` (default) matches only the given location. ``subtree`` also matches every location below it in the location tree, so ``{"location": "banks", "location_scope": "subtree"}`` matches every bank. The subtree of ``total`` is every location.
      :reqjsonarr string protocol: (Optional) Filter balances by protocol.

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "processing_required": false,
            "entries": [
              {
                "location": "ethereum",
                "location_label": "0x1234567890AbcdEF1234567890aBcdef12345678",
                "protocol": null,
                "asset": "ETH",
                "times": [1714521600, 1714608000],
                "values": ["1.0", "1.25"]
              }
            ]
          },
          "status_code": 200
        }

      :resjson bool processing_required: Whether historical events exist but need processing.
      :resjson list entries: (Only present when data is available) Series records with ``location``, ``location_label``, ``protocol``, ``asset``, ``times`` and ``values``.
      :statuscode 200: Historical balance series returned
      :statuscode 400: Malformed query
      :statuscode 403: User does not have premium access
      :statuscode 404: No historical data found
      :statuscode 409: User is not logged in
      :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/balances/historical/asset

    Gets historical balance amounts for a specific asset within a given time range, calculated from processing of historical events.
    It's the total amount of asset held at each timestamp where a change occurred.

    .. note::
        If processing reveals a negative total balance amount at any point, the response will include amounts up to
        the event that caused the negative balance. No amounts after this point are returned.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/asset HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "asset": "BTC",
          "from_timestamp": 1672531200,
          "to_timestamp": 1675209600
        }

      :reqjsonarr string asset: The asset identifier to query balance amounts for. This is mutually exclusive with the collection id
      :reqjson integer collection_id: Collection id to query balance amounts. This is mutually exclusive with the asset
      :reqjsonarr integer from_timestamp: The start timestamp of the query range
      :reqjsonarr integer to_timestamp: The end timestamp of the query range

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "times": [1672531200, 1673308800, 1674518400],
            "values": ["1.5", "2.0", "1.8"]
          },
          "status_code": 200
        }

      :resjson list[integer] times: Timestamps of balance changes.
      :resjson list last_group_identifier: (Optional) A list containing [identifier, group_identifier] of the event that caused the negative balance amount.
      :resjson list[string] values: Net asset balance amount at each corresponding timestamp.
      :statuscode 200: Historical balances returned
      :statuscode 400: Malformed query
      :statuscode 401: User is not logged in
      :statuscode 403: User does not have premium access
      :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/balances/historical/netvalue

      Retrieves daily asset balances within a specified time range.

      Balances are aggregated per day, with timestamps normalized to midnight UTC.
      For queries within a single day, one entry is returned for that day.

      .. note::
          Returns raw asset balances. Price conversion and net value calculation
          are handled by the frontend.

      **Example Request:**

        .. http:example:: curl wget httpie python-requests

          POST /api/1/balances/historical/netvalue HTTP/1.1
          Host: localhost:5042
          Content-Type: application/json;charset=UTF-8

          {
            "from_timestamp": 1672531200,
            "to_timestamp": 1675209600
          }

        :reqjsonarr integer from_timestamp: The start timestamp of the query range
        :reqjsonarr integer to_timestamp: The end timestamp of the query range

      **Example Response:**

        .. sourcecode:: http

          HTTP/1.1 200 OK
          Content-Type: application/json

          {
            "message": "",
            "result": {
              "processing_required": false,
              "times": [1672531200, 1673308800, 1674518400],
              "values": [
                {"BTC": "2.0", "ETH": "10.0", "EUR": "20000"},
                {"BTC": "2.2", "ETH": "10.0", "EUR": "16800"},
                {"BTC": "1.7", "ETH": "9.8", "EUR": "17040"}
              ]
            },
            "status_code": 200
          }

        :resjson bool processing_required: True if events exist but haven't been processed yet. False otherwise.
        :resjson list[integer] times: Timestamps (day start) at which balances were calculated. Only present when data is available.
        :resjson list[object] values: Asset balances at each corresponding timestamp. Each object maps asset identifiers to their balance amounts. Only present when data is available.
        :statuscode 200: Historical balances returned
        :statuscode 400: Malformed query
        :statuscode 401: User is not logged in
        :statuscode 403: User does not have premium access
        :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/balances/historical/asset/prices
    Gets historical price data for a specific asset within a given time range at specified intervals.
    Returns both the available prices and timestamps where price data is missing.

    With ``only_cache_period``, the endpoint uses cached prices within the specified number of seconds of each timestamp. If a direct price is missing, it can combine a cached USD quote with a cached exchange rate. Both prices must be within the requested window, and the exchange rate must be from the requested UTC day.

    .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/asset/prices HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "asset": "BTC",
          "interval": 86400,
          "from_timestamp": 1672531200,
          "to_timestamp": 1675209600,
          "async_query": false
        }

    :reqjsonarr string asset: The asset identifier to query prices for
    :reqjsonarr integer interval: The time interval between price queries in seconds
    :reqjsonarr integer from_timestamp: The start timestamp of the query range
    :reqjsonarr integer to_timestamp: The end timestamp of the query range
    :reqjsonarr integer exclude_timestamps: (Optional) List of timestamps to exclude from price queries.
    :reqjson integer only_cache_period: (Optional) Time period in seconds around each timestamp to search for cached prices. If omitted, falls back to querying historical prices
    :reqjsonarr boolean async_query: (Optional) Whether to process the request asynchronously

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "prices": {
              "1672531200": "20000",
              "1672617600": "19500",
              "1672704000": "19800"
            },
            "no_prices_timestamps": [1672790400],
            "rate_limited_prices_timestamps": [1672876800],
            "failed_prices_timestamps": [1672963200]
          }
        }

      :resjson object prices: Mapping of timestamps to price values in user's profit currency
      :resjson list[integer] no_prices_timestamps: List of timestamps where price data was not available
      :resjson list[integer] rate_limited_prices_timestamps: List of timestamps where price queries were rate-limited by the data provider
      :resjson list[integer] failed_prices_timestamps: List of timestamps where the data provider could not be reached, for example because of a network error. Unlike ``no_prices_timestamps`` these are worth querying again later.
      :statuscode 200: Historical prices returned
      :statuscode 400: Malformed query
      :statuscode 401: User is not logged in
      :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/balances/historical/onchain

    Query the historical on-chain balance of an asset at a specific timestamp using archive nodes.
    Supports native tokens and ERC20 tokens on EVM chains.

    .. note::
      This endpoint requires an archive node to be available for the specified chain.
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

    **Example Request (Native Token):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/onchain HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "timestamp": 1609459200,
          "evm_chain": "ethereum",
          "address": "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
          "asset": "ETH"
        }

    **Example Request (ERC20 Token):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/onchain HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "timestamp": 1609459200,
          "evm_chain": "ethereum",
          "address": "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
          "asset": "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"
        }

    :reqjson integer timestamp: The Unix timestamp at which to query the balance
    :reqjson string evm_chain: The EVM chain name (e.g., "ethereum", "optimism", "arbitrum_one")
    :reqjson string address: The EVM address to query the balance for
    :reqjson string asset: The asset identifier (native token or ERC20 token on the specified chain)

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "result": {
            "ETH": "8.275127966894157145"
          },
          "message": ""
        }

    :resjson object result: Mapping of asset identifier to balance amount as string
    :statuscode 200: Historical on-chain balance returned successfully
    :statuscode 400: Invalid request (future timestamp, wrong chain for asset, invalid chain)
    :statuscode 401: User is not logged in
    :statuscode 403: User does not have premium access
    :statuscode 409: No archive node available for the specified chain
    :statuscode 502: Failed to query balance from archive node

  .. http:post:: /api/(version)/balances/historical/onchain/changes

    Compares the wallet balance change from the end of the preceding block to the end of the
    requested block with the sum of locally decoded wallet effects, including gas. As in
    historical balance processing, ignored assets are excluded and groups ignored for PnL
    still affect balances. Wallet events without a transaction reference, including validator
    withdrawals, count when their timestamp matches the block timestamp. Both archive balance
    reads bypass the balance cache.
    Requires premium, ``ROTKI_ACCOUNTING_UPDATE=True`` and an archive node.
    Local history may be incomplete. Rebases and transfer fees can affect the comparison.

    :reqjson string evm_chain: EVM chain name
    :reqjson string address: Wallet address
    :reqjson string asset: Native asset or ERC20 token on that chain
    :reqjson integer block_number: Positive block number
    :reqjson boolean async_query: Optional, defaults to false
    :resjson string status: ``match`` or ``discrepancy`` for the whole block
    :resjson string balance_before: Archive balance at the preceding block
    :resjson string balance_after: Archive balance at the requested block
    :resjson string onchain_change: Balance after minus balance before
    :resjson string decoded_change: Sum of recorded wallet effects
    :resjson string difference: On-chain change minus decoded change
    :resjson boolean direction_mismatch: True when the two changes have opposite signs
    :resjson list[object] transactions: Local group identifiers and signed net amounts
    :resjson string attribution: Always ``block_only``, even with one local transaction
    :resjson string local_coverage: Always ``unverified``
    :statuscode 200: Comparison completed or asynchronous task started
    :statuscode 400: Invalid block, chain, address or asset
    :statuscode 401: User is not logged in
    :statuscode 403: User does not have premium access
    :statuscode 404: Accounting update is disabled
    :statuscode 409: ``result.code`` is ``archive_node_required`` or ``archive_data_unavailable``

  .. http:post:: /api/(version)/balances/historical/onchain/divergence

    Finds the first historical balance checkpoint where rotki's tracked wallet balance starts to
    persistently diverge from the on-chain balance returned by an archive node. This is intended to
    debug accounting refactor balance mismatches for a specific EVM address and asset.

    The search uses the processed historical balance checkpoints for the given chain, address and
    asset, checks that an archive node is connected, then probes on-chain balances directly
    with a binary search, bypassing the balance cache. The result identifies the last matching
    checkpoint and the first diverged checkpoint, along with every probe performed during the
    search. It assumes the mismatch persists once it begins. Transient mismatches that later
    resolve are outside the scope of the search.

    If ``to_timestamp`` falls in the second when processing stopped on a negative balance,
    the search includes the calculated balance after the stopping event as its final checkpoint.
    This requires at least one earlier processed checkpoint. A first spend with no earlier
    checkpoint still returns ``no_checkpoints``.

    .. note::
      This endpoint is only available when the accounting refactor feature flag is enabled
      (``ROTKI_ACCOUNTING_UPDATE=True``). It requires an archive node to be available for the
      specified chain. This endpoint can also be queried asynchronously by using
      ``"async_query": true``.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/balances/historical/onchain/divergence HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "evm_chain": "arbitrum_one",
          "address": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
          "asset": "ETH",
          "tolerance": "0.0033305072912590555",
          "to_timestamp": 1755037590
        }

    :reqjson string evm_chain: The EVM chain name (e.g., "ethereum", "optimism", "arbitrum_one")
    :reqjson string address: The EVM address whose wallet balance should be checked
    :reqjson string asset: Native asset, ERC20 token or individual ERC1155 token on the specified chain. ERC721 collection balances cannot verify individual tokens.
    :reqjson int[optional] issue_id: Search a wallet issue, including a resolved or dismissed one. The chain, address, asset and ``to_timestamp`` must match the issue. Omit ``from_timestamp`` and ``tolerance``. This search compares balances exactly and shares an identical in-flight investigation. A mismatched scope, an incomplete balance rebuild or a change to history during the search returns HTTP 409.
    :reqjson string[optional] tolerance: Maximum absolute difference treated as a match. Defaults to ``"0"``.
    :reqjson int[optional] from_timestamp: Inclusive lower bound, in seconds, for the period checked by the search. When positive, the tracked balance entering the period (at ``from_timestamp - 1``) is verified against the archive node first; if it already differs, the search stops with ``diverged_before_period``. If omitted or ``null``, the search starts at the first tracked checkpoint.
    :reqjson int[optional] to_timestamp: Inclusive upper bound, in seconds, for the period checked by the search. Checkpoints after that second are ignored, so a divergence that a later event corrects can still be found. When ``to_timestamp`` falls after the last tracked checkpoint at or before it, the tracked balance at ``to_timestamp`` is also compared against the chain as the final point of the period. If omitted or ``null``, all checkpoints are considered.

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "status": "diverged",
            "location": "arbitrum_one",
            "address": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
            "asset": "ETH",
            "total_events": 106,
            "tolerance": "0.0033305072912590555",
            "last_matching": {
              "event_identifier": 12345,
              "group_identifier": "421610x7e3b7cc64daf94ed14d47743908cf1ef11be0da3adaf9887d59847330230882c",
              "tx_hash": "0x7e3b7cc64daf94ed14d47743908cf1ef11be0da3adaf9887d59847330230882c",
              "timestamp": 1755037576,
              "block_number": 371234567,
              "tracked_balance": "0.005964804719627",
              "onchain_balance": "0.005964804719627",
              "difference": "0"
            },
            "first_diverged": {
              "event_identifier": 12346,
              "group_identifier": "421610x4e2dab3d32fbec3123de4f83fd2dc3becb7cf3a7bbfcb75d8dc35d1a80a355b3",
              "tx_hash": "0x4e2dab3d32fbec3123de4f83fd2dc3becb7cf3a7bbfcb75d8dc35d1a80a355b3",
              "timestamp": 1755037590,
              "block_number": 371234580,
              "tracked_balance": "1.60181176561987326",
              "onchain_balance": "1.609610590731148371",
              "difference": "0.007798825111275111"
            },
            "probes": [{
              "event_index": 1,
              "matches": true,
              "event": {
                "event_identifier": 12000,
                "group_identifier": "421610x...",
                "tx_hash": "0x...",
                "timestamp": 1735689600,
                "block_number": 290000000,
                "tracked_balance": "0.004369412502091037",
                "onchain_balance": "0.004369412502091037",
                "difference": "0"
              }
            }]
          },
          "status_code": 200
        }

    :resjson string status: ``"diverged"``, ``"diverged_from_start"``, ``"diverged_before_period"``, ``"no_divergence"`` or ``"no_checkpoints"``. ``"diverged_before_period"`` means the balance entering ``from_timestamp`` already differed from the on-chain balance, so the search stopped without bisecting the period. ``"no_checkpoints"`` means there are no processed wallet balance checkpoints in the searched range (and both boundary events are ``null``).
    :resjson string location: The chain/location checked
    :resjson string address: The checked EVM address
    :resjson string asset: The checked asset identifier
    :resjson integer total_events: Number of tracked wallet-balance checkpoints considered
    :resjson string tolerance: The tolerance used for match comparisons
    :resjson object/null last_matching: Last checkpoint where tracked and on-chain balances matched
    :resjson object/null first_diverged: First checkpoint where tracked and on-chain balances diverged
    :resjson string/null tx_hash: In each checkpoint event, the transaction hash of the event, or ``null`` if the event is not tied to a transaction. ``group_identifier`` is the history event group and is prefixed with the chain id.
    :resjson list[object] probes: Ordered list of balance probes performed by the binary search
    :statuscode 200: Divergence search completed successfully
    :statuscode 400: Invalid request (wrong chain for asset, invalid chain, negative tolerance)
    :statuscode 401: User is not logged in
    :statuscode 403: User does not have premium access
    :statuscode 404: Accounting refactor feature flag is disabled
    :statuscode 409: No archive node connected (``archive_node_required``) or archive query failed (``archive_data_unavailable``)


Refetch transactions for a specific time period
===================================================

.. http:get:: /api/(version)/blockchains/transactions/refetch

   Check the local database after decoding a refetched EVM account window. This does not query indexers.
   A successful decode task can leave transactions pending, for example when a receipt is still unavailable.

   :query string chain: Required EVM chain identifier.
   :query string address: Required EVM account.
   :query int from_timestamp: Inclusive start in seconds, defaulting to zero.
   :query int to_timestamp: Inclusive end in seconds, defaulting to the current time.
   :resjson bool needs_decoding: True if any transaction in this window still lacks a decoded marker.
   :statuscode 200: The local check completed.
   :statuscode 400: Invalid chain, address or interval.
   :statuscode 401: User is not logged in.

.. http:post:: /api/(version)/blockchains/transactions/refetch

   Doing a POST on the transactions refetch endpoint will force a re-query of transactions for the
   specified time period. This is useful to recover potentially missed transactions due to API
   issues or other temporary failures. Unlike normal transaction queries, this ignores query
   range checks.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/transactions/refetch HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": false,
          "from_timestamp": 1640995200,
          "to_timestamp": 1672531200,
          "chain": "eth",
          "address": "0xb8553D9ee35dd23BB96fbd679E651B929821969B"
      }

   :reqjson bool async_query: If true, the query will be processed asynchronously.
   :reqjson int from_timestamp: Start of the time period to refetch transactions for.
   :reqjson int to_timestamp: End of the time period to refetch transactions for.
   :reqjson string chain: The chain to query (e.g., "eth", "optimism", "solana"). Only supports Solana and EVM chains.
   :reqjson string address: Optional. The address to query transactions for. If not provided, all tracked addresses for the specified chain will be queried.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "new_transactions_count": 2,
              "new_transactions": {
                  "eth": [
                      "0x1234...",
                      "0xabcd..."
                  ]
              }
          },
          "message": ""
      }

   :resjson bool needs_decoding: Present and true when a refetch for one EVM chain and address inserted no new hashes but the requested interval still contains undecoded transactions for that address, including transactions without receipts.
   :resjson int new_transactions_count: The number of new transactions found and added to the database.
   :resjson dict new_transactions: Mapping of chain to list of new transaction hashes.
   :resjson list new_transactions[chain]: New transaction hashes for the chain (Solana uses the transaction signature).
   :statuscode 200: Transactions successfully refetched. Bulk requests can skip failed addresses.
   :statuscode 502: The indexer failed or returned invalid data for a request specifying both chain and address.
   :statuscode 401: User is not logged in.
   :statuscode 400: Invalid parameters such as from_timestamp > to_timestamp. Address not tracked by rotki.
   :statuscode 500: Internal rotki error


Get EVM transactions status
===========================

.. http:get:: /api/(version)/blockchains/evm/transactions/status

   Doing a GET on this endpoint returns how recently the transactions of all EVM chains were queried and how many of them are waiting to be decoded.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/blockchains/evm/transactions/status HTTP/1.1
      Host: localhost:5042

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {"last_queried_ts": 1600000000, "undecoded_tx_count": 3, "has_evm_accounts": true},
          "message": ""
      }

   :resjson integer last_queried_ts: The last timestamp until which EVM transactions were queried, or 0 if they never were.
   :resjson integer undecoded_tx_count: The number of transactions waiting to be decoded.
   :resjson boolean has_evm_accounts: Whether any EVM account is tracked.

   :statuscode 200: Status successfully queried.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.


Get history status summary
==========================

.. http:get:: /api/(version)/history/status/summary

   Doing a GET on this endpoint will query status information about how recently all EVM chains
   and exchanges have been queried for transactions/events and how many transactions are waiting to be decoded.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request**:

   .. http:example:: curl wget httpie python-requests

      GET /api/1/history/status/summary HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false}

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {"result": {"evm_last_queried_ts": 1600000000, "exchanges_last_queried_ts": 1599999000, "undecoded_tx_count": 3, "has_evm_accounts": true, "has_exchanges_accounts": true}, "message": "" }

   :resjson object result: An object containing the status data
   :resjson integer evm_last_queried_ts: The last timestamp when transactions for all EVM chains have been queried.
   :resjson integer exchanges_last_queried_ts: The last timestamp when history events for all exchanges have been queried.
   :resjson integer undecoded_tx_count: The number of transactions waiting to be decoded.
   :resjson boolean has_evm_accounts: Whether there are any EVM accounts added to rotki.
   :resjson boolean has_exchanges_accounts: Whether there are any exchange accounts added to rotki.
   :statuscode 200: Status successfully queried.
   :statuscode 401: User is not logged in.
   :statuscode 409: Other error. Check error message for details.
   :statuscode 500: Internal rotki error


Active management
==================

  .. http:post:: /api/(version)/wallet/transfer/token

    Prepares a token transfer transaction without submitting it to the blockchain. This endpoint returns the transaction data needed to perform an ERC20 token transfer.

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/wallet/transfer/token HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "from_address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
          "to_address": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
          "token": "eip155:1/erc20:0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84",
          "amount": "0.000000000000000001"
        }

    :reqjson string from_address: The address from which the tokens will be sent
    :reqjson string to_address: The address to which the tokens will be sent
    :reqjson string token: The token identifier in the format eip155:{chain_id}/erc20:{contract_address}
    :reqjson string amount: The amount of tokens to transfer as a string

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "chainId": 1,
            "from": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
            "to": "0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84",
            "data": "0xa9059cbb0000000000000000000000009531c059098e3d194ff87febb587ab07b30b13060000000000000000000000000000000000000000000000000000000000000001"
          },
          "status_code": 200
        }

    :resjson object result: The transaction data needed for the token transfer
    :resjson integer chainId: The chain ID of the blockchain network
    :resjson string from: The sender's address
    :resjson string to: The token contract address
    :resjson string data: The encoded transaction data for the token transfer
    :statuscode 200: Transaction data successfully prepared
    :statuscode 400: Malformed request
    :statuscode 409: Error preparing the payload
    :statuscode 500: Internal Rotki error

  .. http:post:: /api/(version)/wallet/transfer/native

    Prepares a native cryptocurrency transfer transaction without submitting it to the blockchain. This endpoint returns the transaction data needed to perform a transfer of the blockchain's native asset (e.g., ETH).

    **Example Request:**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/wallet/transfer/native HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "from_address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
          "to_address": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
          "amount": "0.0003",
          "chain": "ethereum"
        }

    :reqjson string from_address: The address from which the native cryptocurrency will be sent
    :reqjson string to_address: The address to which the native cryptocurrency will be sent
    :reqjson string amount: The amount of native cryptocurrency to transfer as a string
    :reqjson string chain: The EVM chain name (e.g., "ethereum" for Ethereum)

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "message": "",
          "result": {
            "from": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
            "to": "0x9531C059098e3d194fF87FebB587aB07B30B1306",
            "value": 300000000000000,
            "nonce": 55
          },
          "status_code": 200
        }

    :resjson object result: The transaction data needed for the native transfer
    :resjson string from: The sender's address
    :resjson string to: The recipient's address
    :resjson integer value: The amount to transfer in the smallest unit of the native cryptocurrency
    :resjson integer nonce: The transaction nonce
    :statuscode 200: Transaction data successfully prepared
    :statuscode 400: Malformed request
    :statuscode 409: Error preparing the payload
    :statuscode 500: Internal Rotki error


  .. http:post:: /api/(version)/wallet/interacted

    Checks if the address in the `from` interacted with the address in the `to`. This interaction check is unidirectional, meaning it only verifies if `from_address` has interacted with `to_address`, not the other way around.

    **Example Request:**
        .. http:example:: curl wget httpie python-requests

          POST /api/1/wallet/interacted HTTP/1.1
          Host: localhost:5042
          Content-Type: application/json;charset=UTF-8

          {
              "from_address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
              "to_address": "0x9531C059098e3d194fF87FebB587aB07B30B1306"
          }

      :reqjson string from_address: The address from which the interaction is being checked.
      :reqjson string to_address: The address with which the interaction is being checked.

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "result": true
        }

    :resjson boolean result: Indicates whether the `from_address` has interacted with the `to_address`.
    :statuscode 200: Interaction check successful.
    :statuscode 400: Malformed request.
    :statuscode 500: Internal Rotki error.

  .. http:post:: /api/(version)/wallet/balance

    Queries the token or native asset balance for a given EVM chain and address.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

    **Example Request (Native Balance):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/wallet/balance HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "evm_chain": "ethereum",
          "address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
          "asset": "ETH",
          "async_query": false
        }

    **Example Request (ERC20 Balance):**

      .. http:example:: curl wget httpie python-requests

        POST /api/1/wallet/balance HTTP/1.1
        Host: localhost:5042
        Content-Type: application/json;charset=UTF-8

        {
          "evm_chain": "ethereum",
          "address": "0xc37b40ABdB939635068d3c5f13E7faF686F03B65",
          "asset": "eip155:1/erc20:0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84",
          "async_query": false
        }

    :reqjson string evm_chain: The EVM chain to query (e.g., `"ethereum"`, `"optimism"`).
    :reqjson string address: The address whose balance should be queried.
    :reqjson string asset: The asset identifier. Use the native symbol (e.g., `"ETH"`) or an ERC20 format like `"eip155:1/erc20:0x..."`.

    **Example Response:**

      .. sourcecode:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
          "result": "23.755147",
          "message": ""
        }

    :resjson string result: The balance with decimals already adjusted to the asset's precision.
    :statuscode 200: Balance retrieved successfully.
    :statuscode 400: Malformed request.
    :statuscode 409: Error querying the RPC or mismatch between asset and chain provided.
    :statuscode 500: Internal Rotki error.


Ethereum staking events
==============================

.. http:delete:: /api/(version)/blockchains/eth2/stake/events

   Doing a DELETE on this endpoint will reset Ethereum staking events data by removing all stored events of the specified type and clearing associated cache entries to enable fresh data retrieval.

   **Example Request**

   .. http:example:: curl wget httpie python-requests

       DELETE /api/1/blockchains/eth2/stake/events HTTP/1.1
       Host: localhost:5042
       Content-Type: application/json;charset=UTF-8

       {"entry_type": "eth_withdrawal_event"}

   :reqjson string entry_type: The type of staking events to reset. Must be either ``eth_block_event`` or ``eth_withdrawal_event``.

   **Example Response**

   .. sourcecode:: http

       HTTP/1.1 200 OK
       Content-Type: application/json

       {
         "result": true,
         "message": ""
       }

   :resjson boolean result: Returns ``true`` when the reset operation completes successfully.

   :statuscode 200: Reset operation completed successfully.
   :statuscode 400: Failed to validate the data or invalid entry type provided.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:put:: /api/(version)/blockchains/eth2/stake/events

   Doing a PUT on this endpoint will reprocess the Ethereum block production events in the db, updating the event type depending on whether the fee receiver address is tracked, and combining block events with evm tx events.

   **Example Request**

   .. http:example:: curl wget httpie python-requests

       PUT /api/1/blockchains/eth2/stake/events HTTP/1.1
       Host: localhost:5042
       Content-Type: application/json;charset=UTF-8

       {
            "block_numbers": [10001, 10002],
            "async_query": false
       }

   :reqjson list(integer)[optional] block_numbers: List of block numbers for which to redecode events. Redecodes all events when omitted.

   **Example Response**

   .. sourcecode:: http

       HTTP/1.1 200 OK
       Content-Type: application/json

       {
         "result": true,
         "message": ""
       }

   :resjson boolean result: Returns ``true`` when the redecode operation completes successfully.

   :statuscode 200: Redecode operation completed successfully.
   :statuscode 400: Failed to validate the data or invalid entry type provided.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

Refetch ETH staking events
===================================

.. http:post:: /api/(version)/blockchains/eth2/events/refetch

   Doing a POST on this endpoint will force a re-query of ETH staking events (block productions or withdrawals) for the specified validators or addresses. This is useful to recover potentially missed events due to indexer errors or other temporary failures.

   For block production events, beaconcha.in does not support time range filtering, so all blocks for the targeted validators are re-queried regardless of the provided time range. This operation can be expensive in terms of API usage.

   For withdrawal events, etherscan is queried for the specified time range.

   Existing events are not deleted. Duplicates are handled automatically.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``

   **Example Request (block productions by validator indices)**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/eth2/events/refetch HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false, "entry_type": "block productions", "validator_indices": [12345, 67890]}

   **Example Request (withdrawals by addresses)**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/eth2/events/refetch HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false, "entry_type": "eth withdrawals", "addresses": ["0x4c66C2055f6A7A01e102Bde8d8d71d1D36667e21"], "from_timestamp": 1640995200, "to_timestamp": 1672531200}

   **Example Request (all tracked validators)**:

   .. http:example:: curl wget httpie python-requests

      POST /api/1/blockchains/eth2/events/refetch HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {"async_query": false, "entry_type": "block productions"}

   :reqjson bool async_query: If true, the query will be processed asynchronously.
   :reqjson string entry_type: The type of staking events to refetch. Must be either ``block productions`` or ``eth withdrawals``.
   :reqjson list[int] validator_indices: Optional. A list of one or more validator indices to refetch events for. Can't specify both ``validator_indices`` and ``addresses`` in the same query.
   :reqjson list[string] addresses: Optional. A list of one or more withdrawal addresses to refetch events for. Can't specify both ``validator_indices`` and ``addresses`` in the same query.
   :reqjson int from_timestamp: Optional. Start of the time period. Defaults to 0. Only meaningful for withdrawal events since beaconcha.in does not support time range filtering.
   :reqjson int to_timestamp: Optional. End of the time period. Defaults to current time. Only meaningful for withdrawal events since beaconcha.in does not support time range filtering.

   .. note::
      If neither ``validator_indices`` nor ``addresses`` is provided, events are refetched for all tracked validators.

   **Example Response**:

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "total": 3,
              "per_validator": {
                  "12345": 2,
                  "67890": 1
              },
              "per_address": {
                  "0x4c66C2055f6A7A01e102Bde8d8d71d1D36667e21": 2,
                  "0xAbCdEf0123456789AbCdEf0123456789AbCdEf01": 1
              }
          },
          "message": ""
      }

   :resjson object result: An object containing the breakdown of newly added events during the refetch operation.
   :resjson int result.total: The total number of newly added events.
   :resjson object result.per_validator: A mapping of validator index to the number of newly added events for that validator. Only validators with new events are included.
   :resjson object result.per_address: A mapping of reward/withdrawal address to the number of newly added events for that address. For block productions this is the fee recipient address, for withdrawals this is the withdrawal address. Only addresses with new events are included.

   :statuscode 200: Refetch operation completed successfully.
   :statuscode 400: Invalid parameters such as providing both validator_indices and addresses, validator indices not tracked by rotki, or no tracked validators found.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: eth2 module is not active.
   :statuscode 502: Could not reach external data sources (beaconcha.in or etherscan).
   :statuscode 500: Internal rotki error.


Solana Token Migration
======================

.. http:post:: /api/(version)/solana/tokens/migrate

   Migrates a user-added Solana token to the proper token type. This endpoint creates a new Solana token with the provided address and metadata, replaces all references in the database, and cleans up the migration table if necessary. This is a temporary endpoint to correct custom user input solana tokens input before release 1.40.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Request**

   .. http:example:: curl wget httpie python-requests

      POST /api/1/solana/tokens/migrate HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "async_query": false,
          "old_asset": "RAYDIUMSOL",
          "address": "So11111111111111111111111111111111111112",
          "decimals": 9,
          "token_kind": "spl_token"
      }

   :reqjson bool async_query: Optional. Whether to process the request asynchronously. Defaults to false.
   :reqjson string old_asset: The old asset identifier to migrate from. Must exist in the user_added_solana_tokens table.
   :reqjson string address: The new Solana address (mint address) for the token
   :reqjson int decimals: The number of decimal places for the token
   :reqjson string token_kind: The type of Solana token. Must be either "spl_token" or "spl_nft"

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :resjson bool result: Boolean denoting success or failure of the migration operation.
   :statuscode 200: Token migration completed successfully.
   :statuscode 400: Failed to validate the data or invalid parameters provided.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Token does not exist in user_added_solana_tokens table, or failed to create the new Solana token due to unknown asset or input error.
   :statuscode 500: Internal rotki error.

Monerium OAuth
===============

.. http:get:: /api/(version)/services/monerium

   Doing a GET on this endpoint returns the Monerium authentication status.

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "authenticated": true,
              "user_email": "alice@example.com",
              "default_profile_id": "profile-123",
              "profiles": [],
              "expires_at": 1700000000
          },
          "message": ""
      }

   :resjson object result: Status payload describing the saved Monerium OAuth credentials.
   :resjson bool authenticated: ``true`` when access tokens are stored, ``false`` otherwise.
   :resjson str user_email: Email address of the connected Monerium account. Present only when authenticated.
   :resjson str default_profile_id: Identifier of the default Monerium profile. Present only when authenticated.
   :resjson list profiles: List of available Monerium profiles with metadata. Present only when authenticated.
   :resjson int expires_at: Unix timestamp when the cached access token expires. Present only when authenticated.

   :statuscode 200: Status queried successfully.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:put:: /api/(version)/services/monerium

   Doing a PUT on this endpoint stores Monerium OAuth tokens obtained from the external OAuth flow and fetches the user context.

   **Example Request**

   .. http:example:: curl wget httpie python-requests

      PUT /api/1/services/monerium HTTP/1.1
      Host: localhost:5042
      Content-Type: application/json;charset=UTF-8

      {
          "access_token": "access-token",
          "refresh_token": "refresh-token",
          "expires_in": 3600
      }

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "success": true,
              "message": "Successfully authenticated with Monerium",
              "user_email": "alice@example.com",
              "default_profile_id": "profile-123",
              "profiles": []
          },
          "message": ""
      }

   :reqjson str access_token: Access token returned by the Monerium OAuth callback.
   :reqjson str refresh_token: Refresh token returned by the OAuth callback.
   :reqjson int expires_in: Lifetime of the access token in seconds.
   :resjson object result: Confirmation payload containing the stored user context.
   :resjson bool success: ``true`` when the credentials were stored successfully.
   :resjson str message: Confirmation message returned by rotki.
   :resjson str user_email: Email address retrieved from Monerium.
   :resjson str default_profile_id: Default profile identifier fetched from Monerium.
   :resjson list profiles: List of Monerium profiles associated with the account.
   :statuscode 200: Credentials stored successfully.
   :statuscode 400: Failed to validate or store the credentials, or Monerium returned an error.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

.. http:delete:: /api/(version)/services/monerium

   Doing a DELETE on this endpoint removes stored Monerium OAuth credentials.

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :statuscode 200: Credentials removed successfully.
   :statuscode 401: No user is currently logged in.
   :statuscode 500: Internal rotki error.

GnosisPay admins
=================

.. http:get:: /api/(version)/services/gnosispay/admins

   Retrieve tracked Gnosis addresses whose corresponding safe has at least one administrator
   reported by the Gnosis Pay contract.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "0xaCFEb570426e260Eb930971FE528c8014f1002a0": [
                  "0x37f18A82493cdF80675fF01e58c1A1b39637cf50",
                  "0xc37b40ABdB939635068d3c5f13E7faF686F03B65"
              ]
          },
          "message": ""
      }

   :resjson object result: Mapping of tracked safe addresses to the list of admin addresses.
   :statuscode 200: The request was successful.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Error querying the on chain information.
   :statuscode 502: Failed to query the external contract.

GnosisPay Safe migration
=========================

.. http:get:: /api/(version)/services/gnosispay/migration

   Retrieve the Gnosis Pay Safe migration address that is not yet tracked by rotki. An address is
   returned only when exactly one of the previous and new Safes is tracked. The
   ``untracked_addresses`` list is empty when both or neither Safe is tracked, or when there is no
   previous Safe.

   .. note::
      This endpoint can also be queried asynchronously by using ``"async_query": true``.

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": {
              "migration_id": "safe-replacement-2026-06",
              "untracked_addresses": [
                  {
                      "address": "0x2222222222222222222222222222222222222222",
                      "type": "new"
                  }
              ]
          },
          "message": ""
      }

   :resjson string result.migration_id: Identifier of the Gnosis Pay Safe migration.
   :resjson array result.untracked_addresses: Safe addresses that should be offered for tracking.
   :resjson string result.untracked_addresses[].address: Untracked Gnosis Chain Safe address.
   :resjson string result.untracked_addresses[].type: Whether the address is the ``old`` or ``new`` Safe.
   :statuscode 200: The request was successful.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Gnosis Pay credentials are missing or the Gnosis Pay API query failed.

GnosisPay nonce
================

.. http:get:: /api/(version)/services/gnosispay/nonce

   Retrieve a SIWE nonce from the Gnosis Pay public API. The nonce is returned as plain text.

   .. note::
      This endpoint can be queried asynchronously via ``"async_query": true``.

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": "e9d4b01d-8f3b-43d3-8d52-4d7e1c6fa4b1",
          "message": ""
      }

   :resjson string result: SIWE nonce obtained from the Gnosis Pay API.
   :statuscode 200: The request was successful.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Failed to query the Gnosis Pay API.

GnosisPay SIWE token
=====================

.. http:post:: /api/(version)/services/gnosispay/token

   Use the signed SIWE message to retrieve a Gnosis Pay session token and store it in rotki.

   **Example Request**

   .. sourcecode:: http

      POST /api/1/services/gnosispay/token HTTP/1.1
      Content-Type: application/json

      {
          "message": "rotki wants you to sign in with your Ethereum account...",
          "signature": "0x4f4c1df6..."
      }

   **Example Response**

   .. sourcecode:: http

      HTTP/1.1 200 OK
      Content-Type: application/json

      {
          "result": true,
          "message": ""
      }

   :reqjson string message: SIWE message that was signed.
   :reqjson string signature: Signature produced by the user's wallet.
   :resjson string result: true if it was saved successfully.
   :statuscode 200: The request was successful.
   :statuscode 401: No user is currently logged in.
   :statuscode 409: Failed to verify the SIWE signature with Gnosis Pay.
