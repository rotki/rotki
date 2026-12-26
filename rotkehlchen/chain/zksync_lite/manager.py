import json
import logging
from collections import defaultdict
from http import HTTPStatus
from json.decoder import JSONDecodeError
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import urlencode

import requests
from sqlcipher3.dbapi2 import IntegrityError

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet
from rotkehlchen.api.websockets.typedefs import ProgressUpdateSubType, WSMessageType
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    asset_normalized_value,
    get_or_create_evm_token,
)
from rotkehlchen.chain.ethereum.modules.zksync.constants import (
    CPT_ZKSYNC,
    ZKSYNC_LITE_SUNSET_CLAIM,
)
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.manager import ChainManagerWithTransactions, ChainWithEoA
from rotkehlchen.concurrency import cancellable_sleep
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL, ZERO
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.db.cache import DBCacheDynamic
from rotkehlchen.db.constants import HISTORY_MAPPING_KEY_STATE, HistoryMappingState
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import (
    DataIntegrityError,
    NotERC20Conformant,
    RecoverableRemoteError,
    RemoteError,
    cause_for_status,
    remote_error_for_status,
)
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.history.events.structures.evm_event import (
    BRIDGE_EXTRA_DATA_KEY,
    BridgeExtraData,
    EvmEvent,
)
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.locations.constants import (
    LOCATION_ZKSYNC_LITE,
)
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_int_from_str,
    deserialize_str,
)
from rotkehlchen.types import (
    ChainID,
    ChecksumEvmAddress,
    EvmlikeChain,
    EVMTxHash,
    SupportedBlockchain,
    Timestamp,
    deserialize_evm_tx_hash,
)
from rotkehlchen.utils.misc import iso8601ts_to_timestamp, set_user_agent, ts_sec_to_ms
from rotkehlchen.utils.network import create_session
from rotkehlchen.utils.serialization import jsonloads_dict

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from eth_typing.abi import ABI

    from rotkehlchen.assets.asset import Asset, CryptoAsset
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.fval import FVal

from .constants import ZKL_IDENTIFIER, ZKSYNCLITE_MAX_LIMIT
from .structures import ZKSyncLiteSwapData, ZKSyncLiteTransaction, ZKSyncLiteTXType

ZKSYNC_LITE_ELIGIBILITY_URL: Final = 'https://lite.zksync.io/api/eligibility'
# Minimal ABI for ZKSync Lite sunset claim contract isClaimed(uint256) view call
ZKSYNC_LITE_SUNSET_CLAIM_ABI: Final[ABI] = [{'inputs': [{'name': 'index', 'type': 'uint256'}], 'name': 'isClaimed', 'outputs': [{'name': '', 'type': 'bool'}], 'stateMutability': 'view', 'type': 'function'}]  # noqa: E501

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _make_bridge_extra_data(
        from_chain: int | str,
        to_chain: int | str,
        from_address: ChecksumEvmAddress | None,
        to_address: ChecksumEvmAddress | None,
) -> dict[str, BridgeExtraData]:
    """Create the extra data of a bridge event between ethereum and zksync lite.

    Local equivalent of chain/evm/decoding/utils.py::make_bridge_extra_data which
    also accepts the serialized SupportedBlockchain string of the non-EVM zksync
    lite chain as a chain value. None addresses are omitted.
    """
    bridge_data = BridgeExtraData(from_chain=from_chain, to_chain=to_chain)
    if from_address is not None:
        bridge_data['from_address'] = from_address
    if to_address is not None:
        bridge_data['to_address'] = to_address
    return {BRIDGE_EXTRA_DATA_KEY: bridge_data}


class ZksyncLiteManager(ChainManagerWithTransactions[ChecksumEvmAddress], ChainWithEoA):

    def __init__(
            self,
            ethereum_inquirer: EthereumInquirer,
            database: DBHandler,
    ) -> None:
        self.database = database
        self.session = create_session()
        set_user_agent(self.session)
        self.id_to_token: dict[int, CryptoAsset] = {}
        self.eth = A_ETH.resolve_to_crypto_asset()
        self.ethereum_inquirer = ethereum_inquirer

    def _get_token_and_amount_by_id_or_log(
            self,
            entry: dict,
            asset_key: str,
            amount_key: str | None = 'amount',
    ) -> tuple[CryptoAsset, FVal] | None:
        """Helper function. May raise KeyError"""
        if (asset := self._get_token_by_id(entry['op'][asset_key])) is None:
            log.error(  # also happens for all NFT transfers -- since we ignore nfts in lite
                f'Skipping zksync lite transaction {entry} with unknown token id {entry["op"][asset_key]}',  # noqa: E501
            )
            return None

        amount = ZERO
        if amount_key:
            amount_raw = deserialize_int_from_str(
                symbol=entry['op'][amount_key],
                location='zksync transaction',
            )
            amount = asset_normalized_value(amount_raw, asset)

        return asset, amount

    def _query_api(
            self,
            url: str,
            options: dict[str, Any] | None = None,
            timeout: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Queries zksync lite api v0.2

        https://docs.zksync.io/apiv02-docs/
        Unfortunately docs are offline and they don't fix them. Thankfully wayback machine has this
        https://web.archive.org/web/20230926085214/https://docs.zksync.io/apiv02-docs/#

        May raise:
        - RecoverableRemoteError (a RemoteError) if the server can't be reached, keeps
        rate limiting us or responds with a 408 or 5xx error. These may go away by themselves.
        - RemoteError if an unexpected response is returned
        """
        query_str = 'https://api.zksync.io/api/v0.2/' + url
        if options:
            query_str += f'?{urlencode(options)}'

        backoff = 1
        backoff_limit = 33
        timeout = timeout or CachedSettings().get_timeout_tuple()
        while backoff < backoff_limit:
            log.debug(f'Querying zksync lite: {query_str}')
            try:
                response = self.session.get(query_str, timeout=timeout)
            except requests.exceptions.RequestException as e:
                raise RecoverableRemoteError(
                    f'ZKSync Lite API request failed due to {e!s}',
                    cause=FailureCause.NETWORK,
                ) from e

            if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                log.debug(
                    f'Got too many requests error from zksync lite. Will '
                    f'backoff for {backoff} seconds.',
                )
                cancellable_sleep(backoff)
                backoff *= 2
                continue

            if response.status_code != HTTPStatus.OK:
                raise remote_error_for_status(
                    response.status_code,
                    f'ZKSync Lite API request {response.url} failed '
                    f'with HTTP status code {response.status_code} and text '
                    f'{response.text}',
                )

            try:
                json_ret = jsonloads_dict(response.text)
            except JSONDecodeError as e:
                raise RemoteError(
                    f'ZKSync Lite API request {response.url} returned invalid '
                    f'JSON response: {response.text}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            if (result := json_ret.get('result')) is None:
                raise RemoteError(
                    f'Unexpected format of ZKSync lite response for request {response.url}. '
                    f'Missing a result in response. Response was: {response.text}',
                    cause=FailureCause.BAD_DATA,
                )

            # success, break out of the loop and return result
            return result

        raise RecoverableRemoteError(
            'Getting zksync lite too many requests error even after we incrementally backed off',
            cause=FailureCause.RATE_LIMITED,
        )

    def _get_cached_or_query_eligibility(self, address: ChecksumEvmAddress) -> dict[str, Any]:
        """Return sunset eligibility data from cache or query the eligibility API.

        Valid responses are cached permanently. Malformed API responses are returned but not
        cached.

        May raise:
        - RemoteError if there are problems reaching the eligibility API or with the response.
        """
        with self.database.conn.read_ctx() as cursor:
            cached_response = self.database.get_dynamic_cache(
                cursor=cursor,
                name=DBCacheDynamic.ZKSYNC_LITE_ELIGIBILITY,
                address=address,
            )

        if isinstance(cached_response, str):
            try:
                return jsonloads_dict(cached_response)
            except JSONDecodeError:
                log.error(
                    'Invalid cached ZKSync Lite eligibility response for %s: %s',
                    address,
                    cached_response,
                )

        try:
            response = self.session.post(
                ZKSYNC_LITE_ELIGIBILITY_URL,
                json={'address': address},
                timeout=CachedSettings().get_timeout_tuple(),
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'ZKSync Lite eligibility API request failed due to {e!s}',
                cause=FailureCause.NETWORK,
            ) from e

        if response.status_code != HTTPStatus.OK:
            raise RemoteError(
                f'ZKSync Lite eligibility API request {response.url} failed with HTTP status '
                f'code {response.status_code} and text {response.text}',
                cause=cause_for_status(response.status_code),
            )

        try:
            eligibility = jsonloads_dict(response.text)
        except JSONDecodeError as e:
            raise RemoteError(
                f'ZKSync Lite eligibility API request {response.url} returned invalid JSON '
                f'response: {response.text}',
                cause=FailureCause.BAD_DATA,
            ) from e

        can_cache = True
        try:
            if deserialize_evm_address(eligibility['address']) != address:
                log.error(
                    'ZKSync Lite eligibility response address mismatch for %s. Response was: %s',
                    address,
                    eligibility,
                )
                can_cache = False
            elif not isinstance(tokens := eligibility['tokens'], list):
                log.error(
                    'Invalid ZKSync Lite eligibility tokens for %s: %s',
                    address,
                    eligibility,
                )
                can_cache = False
            else:
                for token in tokens:
                    if not isinstance(token, dict):
                        log.error(
                            'Invalid ZKSync Lite eligibility token for %s: %s',
                            address,
                            token,
                        )
                        can_cache = False
                        break
                    if not isinstance(token['claimIndex'], int):
                        log.error(
                            'Invalid ZKSync Lite eligibility claimIndex for %s: %s',
                            address,
                            token,
                        )
                        can_cache = False
                        break
                    deserialize_evm_address(token['tokenAddress'])
                    deserialize_int_from_str(
                        symbol=token['rawBalance'],
                        location='zksync lite eligibility balance',
                    )
        except (DeserializationError, KeyError) as e:
            msg = f'missing key {e!s}' if isinstance(e, KeyError) else str(e)
            log.error(
                'Invalid ZKSync Lite eligibility response for %s due to %s. Response was: %s',
                address,
                msg,
                eligibility,
            )
            can_cache = False

        if can_cache:
            with self.database.conn.write_ctx() as write_cursor:
                self.database.set_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.ZKSYNC_LITE_ELIGIBILITY,
                    value=json.dumps(eligibility, separators=(',', ':')),
                    address=address,
                )

        return eligibility

    def _query_and_save_transactions_from_hash(
            self,
            address: ChecksumEvmAddress,
            from_hash: str,
            direction: Literal['older', 'newer'],
    ) -> None:
        """Query and save transactions before or since the transaction specified with from_hash."""
        input_transactions: set[ZKSyncLiteTransaction] = set()
        for new_transactions in self._query_zksync_api_transactions(
                address=address,
                from_hash=from_hash,
                direction=direction,
        ):
            if (
                from_hash != 'latest' and
                len(new_transactions) != 0 and
                str(new_transactions[0].tx_hash) == from_hash
            ):
                # When there are already transactions in the database, and new ones are queried
                # using from_hash, the API includes the from_hash transaction in its response,
                # so it must be removed to avoid adding duplicate entries to the database.
                new_transactions.pop(0)

            if len(new_transactions) == 0:
                continue

            unique_transactions = set(new_transactions)
            existing_txs = len(unique_transactions.intersection(input_transactions))
            if existing_txs != 0:
                log.debug(f'Got {existing_txs} already queried transactions during pagination')
                unique_transactions -= input_transactions

            with self.database.conn.write_ctx() as write_cursor:
                self._add_zksynctxs_db(
                    write_cursor=write_cursor,
                    transactions=unique_transactions,
                )

            input_transactions |= unique_transactions

    def _create_tokens_mapping(self) -> None:
        from_idx = 0
        while True:
            options = {'from': from_idx, 'direction': 'newer', 'limit': ZKSYNCLITE_MAX_LIMIT}
            response = self._query_api(url='tokens', options=options)
            result = response.get('list', None)
            if result is None:
                msg = 'Unexpected zksync lite tokens response. Could not find result in the response.'  # noqa: E501
                log.error(f'{msg} Response: {response}')
                raise RemoteError(msg, cause=FailureCause.BAD_DATA)

            asset: CryptoAsset
            for entry in result[0 if from_idx == 0 else 1:]:
                try:  # if not first page we skip first since the from_idx repeats first entry
                    token_id = entry['id']
                    address = deserialize_evm_address(entry['address'])
                    if address == ZERO_ADDRESS:
                        asset = self.eth
                    else:
                        try:
                            asset = get_or_create_evm_token(
                                userdb=self.database,
                                evm_address=address,
                                chain_id=ChainID.ETHEREUM,
                                evm_inquirer=self.ethereum_inquirer,
                                encounter=TokenEncounterInfo(description='Querying zksync lite tokens mapping'),  # noqa: E501
                            )
                        except NotERC20Conformant:
                            log.warning(
                                f'ZKSync lite token id {token_id} with address {address} '
                                f'is unknown and as such will be ignored.',
                            )
                            continue

                    self.id_to_token[token_id] = asset

                except (DeserializationError, KeyError) as e:
                    msg = str(e)
                    if isinstance(e, KeyError):
                        msg = f'missing key {e!s}'
                    log.error(f'ZKSync lite token entry {entry} failed to be parsed due to {msg}')
                    continue

            # Check if we need to paginate further
            if len(result) < ZKSYNCLITE_MAX_LIMIT:
                break

            from_idx = result[-1]['id']  # result can't be empty here due to above

    def _get_token_by_id(self, token_id: int) -> CryptoAsset | None:
        if type(token_id) is not int:
            return None

        if len(self.id_to_token) == 0:
            self._create_tokens_mapping()

        return self.id_to_token.get(token_id, None)

    def _deserialize_zksync_transaction(
            self,
            entry: dict[str, Any],
            concerning_address: ChecksumEvmAddress | None,
    ) -> ZKSyncLiteTransaction | None:
        from_address = None
        to_address = None
        swap_data = None
        try:
            if (status := entry.get('status', 'finalized')) != 'finalized':
                log.debug(f'Skipping zksynce lite transaction {entry} due to {status=}')
                return None

            if not isinstance(entry['op'], dict):
                raise DeserializationError('Invalid zkSync Lite operation')
            if type(block_number := entry['blockNumber']) is not int or not 0 <= block_number < 2**63:  # noqa: E501
                raise DeserializationError('Invalid zkSync Lite block number')

            tx_hash = deserialize_evm_tx_hash(deserialize_str(entry['txHash']))
            tx_type = ZKSyncLiteTXType.deserialize(entry['op']['type'])
            timestamp = iso8601ts_to_timestamp(deserialize_str(entry['createdAt']))
            fee_str = entry['op'].get('fee')
            fee_raw = None
            amount = ZERO
            if fee_str is not None:
                fee_raw = deserialize_int_from_str(
                    symbol=fee_str,
                    location='zksync transaction',
                )

            if tx_type == ZKSyncLiteTXType.DEPOSIT:
                from_address = deserialize_evm_address(entry['op']['from'])
                to_address = deserialize_evm_address(entry['op']['to'])
                if (asset_amount := self._get_token_and_amount_by_id_or_log(entry, 'tokenId')) is None:  # noqa: E501
                    return None
                asset, amount = asset_amount

            elif tx_type == ZKSyncLiteTXType.CHANGEPUBKEY:
                from_address = deserialize_evm_address(entry['op']['account'])
                if (asset_amount := self._get_token_and_amount_by_id_or_log(
                        entry=entry,
                        asset_key='feeToken',
                        amount_key='fee',
                )) is None:
                    return None
                asset = asset_amount[0]  # there is no amount. Just fee

            elif tx_type == ZKSyncLiteTXType.FORCEDEXIT:
                from_address = concerning_address  # like FULLEXIT the amount is missing in the API
                to_address = deserialize_evm_address(entry['op']['target'])
                if (asset_amount := self._get_token_and_amount_by_id_or_log(
                        entry=entry,
                        asset_key='token',
                        amount_key=None,
                )) is None:
                    return None
                asset, amount = asset_amount

            elif tx_type == ZKSyncLiteTXType.FULLEXIT:
                from_address = concerning_address
                to_address = concerning_address
                # for some reason the transaction hash for full exit is in op and their
                # one under entry is not corresponding to anything in zkscan.
                # also amount is missing
                tx_hash = deserialize_evm_tx_hash(deserialize_str(entry['op']['ethHash']))
                if (asset_amount := self._get_token_and_amount_by_id_or_log(
                        entry=entry,
                        asset_key='tokenId',
                        amount_key=None,
                )) is None:
                    return None
                asset, amount = asset_amount

            elif tx_type == ZKSyncLiteTXType.SWAP:
                from_address = concerning_address
                to_address = concerning_address
                if (asset_amount := self._get_token_and_amount_by_id_or_log(
                        entry=entry,
                        asset_key='feeToken',
                        amount_key='fee',
                )) is None:
                    return None
                asset, amount = asset_amount  # for swaps this is the fee/fee token

                if not isinstance(orders := entry['op']['orders'], list) or len(orders) != 2:
                    raise DeserializationError('Expected two orders in a zkSync Lite swap')

                swap_asset_data = []
                for idx, order in enumerate(orders):
                    if not isinstance(order, dict):
                        raise DeserializationError('Invalid order in a zkSync Lite swap')
                    if (swap_asset := self._get_token_by_id(order['tokenSell'])) is None:
                        log.error(f'Could not deserialize zksync lite swap entry sell token at idx {idx} of {entry}')  # noqa: E501
                        return None

                    amount_raw = deserialize_int_from_str(
                        symbol=order['amount'],
                        location='zksync swap transaction',
                    )
                    swap_amount = asset_normalized_value(amount_raw, swap_asset)
                    swap_asset_data.append((swap_asset, swap_amount))

                swap_data = ZKSyncLiteSwapData(
                    from_asset=swap_asset_data[0][0],
                    from_amount=swap_asset_data[0][1],
                    to_asset=swap_asset_data[1][0],
                    to_amount=swap_asset_data[1][1],
                )

            else:  # transfer/withdraw
                from_address = deserialize_evm_address(entry['op']['from'])
                to_address = deserialize_evm_address(entry['op']['to'])
                if (asset_amount := self._get_token_and_amount_by_id_or_log(entry, 'token')) is None:  # noqa: E501
                    return None
                asset, amount = asset_amount

        except (DeserializationError, KeyError) as e:
            error = str(e)
            if isinstance(e, KeyError):
                error = f'missing key {e!s}'

            log.error(
                f'Could not deserialize zksync lite transaction {entry} due to {error}',
            )
        else:
            if from_address is None:
                log.error('Missing account for zkSync Lite %s transaction %s', tx_type, tx_hash)
                return None

            return ZKSyncLiteTransaction(
                tx_hash=tx_hash,
                tx_type=tx_type,
                timestamp=timestamp,
                block_number=block_number,
                from_address=from_address,
                to_address=to_address,
                asset=asset,
                amount=amount,
                fee=asset_normalized_value(fee_raw, asset) if fee_raw else None,
                swap_data=swap_data,
            )

        return None

    def _query_zksync_api_transactions(
            self,
            address: ChecksumEvmAddress,
            from_hash: str,
            direction: Literal['older', 'newer'],
    ) -> Iterator[list[ZKSyncLiteTransaction]]:
        transactions = []
        last_tx_hash = ''
        while True:
            options = {'from': from_hash, 'limit': ZKSYNCLITE_MAX_LIMIT, 'direction': direction}
            response = self._query_api(
                url=f'accounts/{address}/transactions',
                options=options,
            )
            result = response.get('list', None)
            if result is None:
                msg = 'Unexpected zksync transactions response. Could not find result in the response.'  # noqa: E501
                log.error(f'{msg} Response: {response}')
                raise RemoteError(msg, cause=FailureCause.BAD_DATA)

            for idx, entry in enumerate(result):
                if idx == 0 and entry['txHash'] == last_tx_hash:
                    continue  # at pagination first tx is last query's last

                tx = self._deserialize_zksync_transaction(entry, concerning_address=address)
                if tx:
                    transactions.append(tx)
                    last_tx_hash = entry['txHash']

            yield transactions
            if len(result) < ZKSYNCLITE_MAX_LIMIT:
                break  # no need to paginate further

            from_hash = result[-1]['txHash']
            transactions = []

    def query_single_transaction(
            self,
            tx_hash: EVMTxHash,
            concerning_address: ChecksumEvmAddress | None,
            save: bool = True,
    ) -> ZKSyncLiteTransaction | None:
        """Fetch a transaction. A redecode saves it with the replacement events instead.

        In case of error returns None and logs the error.
        """
        try:
            response = self._query_api(url=f'transactions/{tx_hash!s}/data')
        except RemoteError as e:
            log.error(f'Could not find {tx_hash!s} transaction from zksync lite api due to {e!s}')
            return None

        if not isinstance(response, dict) or not isinstance(tx_entry := response.get('tx'), dict):
            log.error(f'Could not find {tx_hash!s} transaction from zksync lite api. Response: {response}')  # noqa: E501
            return None

        if (tx := self._deserialize_zksync_transaction(entry=tx_entry, concerning_address=concerning_address)) is None:  # noqa: E501
            log.error(f'Could not deserialize {tx_hash!s} transaction. Got None')
            return None

        if tx.tx_hash != tx_hash:
            log.error('Requested zkSync Lite transaction %s but got %s', tx_hash, tx.tx_hash)
            return None

        if save:
            with self.database.user_write() as write_cursor:
                self._add_zksynctxs_db(write_cursor=write_cursor, transactions=[tx])

        return tx

    def _add_zksynctxs_db(
            self,
            write_cursor: DBCursor,
            transactions: Iterable[ZKSyncLiteTransaction],
            replace: bool = False,
    ) -> None:
        conflict_action = 'REPLACE' if replace else 'IGNORE'
        for transaction in transactions:
            try:
                write_cursor.execute(
                    f'INSERT OR {conflict_action} INTO zksynclite_transactions(tx_hash, type, timestamp, '  # noqa: E501
                    'block_number, from_address, to_address, asset, amount, fee) '
                    'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    transaction.serialize_for_db(),
                )
                if write_cursor.rowcount == 0:
                    continue  # already saved, e.g. by the history sync of another address

                if transaction.tx_type == ZKSyncLiteTXType.SWAP:
                    identifier = write_cursor.lastrowid
                    write_cursor.execute(
                        'INSERT INTO zksynclite_swaps(tx_id, from_asset, from_amount, '
                        'to_asset, to_amount) VALUES(?, ?, ?, ?, ?)',
                        transaction.swap_data.serialize_for_db(identifier),  # type: ignore  # swap_data exists for swap
                    )
            except IntegrityError as e:
                if replace:
                    raise DataIntegrityError(f'Could not replace zkSync Lite transaction {transaction.tx_hash!s}') from e  # noqa: E501

                log.error(f'Did not add zksync transaction {transaction} to the DB due to {e!s}')
                continue

    def get_db_transactions(
            self,
            queryfilter: str = '',
            bindings: tuple = (),
    ) -> list[ZKSyncLiteTransaction]:
        """Gets any zksynclite transactions from the DB depending on the given filter"""
        transactions = []
        with self.database.conn.read_ctx() as cursor:
            cursor.execute(
                f'SELECT tx_id, from_asset, from_amount, to_asset, to_amount '
                f'FROM zksynclite_swaps WHERE tx_id IN '
                f'(SELECT identifier FROM zksynclite_transactions{queryfilter})',
                bindings,
            )
            swap_data = {row[0]: row[1:] for row in cursor}

            cursor.execute(
                f'SELECT identifier, tx_hash, type, timestamp, block_number, from_address, '
                f'to_address, asset, amount, fee FROM zksynclite_transactions{queryfilter}',
                bindings,
            )
            for entry in cursor:
                swap_result = None
                try:
                    tx = ZKSyncLiteTransaction.deserialize_from_db(entry[1:])
                    if tx.tx_type == ZKSyncLiteTXType.SWAP:
                        if (tx_data := swap_data.get(entry[0])) is None:
                            log.error(f'Could not deserialize zksync lite transaction from the DB due to not finding swap data for tx_id: {entry[0]}')  # noqa: E501
                            continue

                        tx.swap_data = ZKSyncLiteSwapData.deserialize_from_db(tx_data)

                    transactions.append(tx)
                except (DeserializationError, UnknownAsset) as e:
                    log.error(
                        f'Could not deserialize zksync lite transaction {entry} with {swap_result=} from the DB due to {e!s}',  # noqa: E501
                    )
                continue

        return transactions

    def fetch_transactions(
            self,
            address: ChecksumEvmAddress,
    ) -> None:
        """Fetch and save all zksync transactions once per address.

        ZKSync Lite is shut down, so its transaction history no longer changes. A per-address
        marker avoids both using another address's cursor and querying immutable history again.
        """
        with self.database.conn.read_ctx() as cursor:
            if (
                isinstance(history_sync_cache := self.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED,
                    address=address,
                ), int) and
                history_sync_cache == 1
            ):
                return

        try:
            self._query_and_save_transactions_from_hash(
                address=address,
                from_hash='latest',
                direction='older',
            )
            with self.database.conn.write_ctx() as write_cursor:
                if write_cursor.execute(
                    'SELECT COUNT(*) FROM blockchain_accounts WHERE blockchain=? AND account=?',
                    (SupportedBlockchain.ZKSYNC_LITE.value, address),
                ).fetchone()[0] == 0:
                    return  # removed while fetching. Its removal already cleared the marker

                self.database.set_dynamic_cache(
                    write_cursor=write_cursor,
                    name=DBCacheDynamic.ZKSYNC_LITE_HISTORY_SYNCED,
                    value=1,
                    address=address,
                )
        except RemoteError as e:
            log.error(
                f'Got error "{e!s}" while querying zksync lite transactions '
                f'from zksync api. Transactions not added to the DB. {address=}',
            )

    def query_transactions(
            self,
            addresses: list[ChecksumEvmAddress],
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> None:
        for address in addresses:
            self.fetch_transactions(address=address)

    def query_balances(
            self,
            addresses: Sequence[ChecksumEvmAddress],
    ) -> dict[ChecksumEvmAddress, BalanceSheet]:
        """Get unclaimed ZKSync Lite sunset balances via the eligibility API and onchain claims.

        Balances come from https://lite.zksync.io/api/eligibility. Only tokens whose sunset
        claim index is not yet marked as claimed on Ethereum are returned. Addresses with no
        remaining unclaimed tokens are cached to skip future API and RPC queries.

        May raise:
        - RemoteError
        """
        balances: defaultdict[ChecksumEvmAddress, BalanceSheet] = defaultdict(BalanceSheet)
        claim_contract = EvmContract(
            address=ZKSYNC_LITE_SUNSET_CLAIM,
            abi=ZKSYNC_LITE_SUNSET_CLAIM_ABI,
        )
        unclaimed_entries: list[tuple[ChecksumEvmAddress, CryptoAsset, FVal]] = []
        for address in addresses:
            with self.database.conn.read_ctx() as cursor:
                balances_claimed = self.database.get_dynamic_cache(
                    cursor=cursor,
                    name=DBCacheDynamic.ZKSYNC_LITE_BALANCES_CLAIMED,
                    address=address,
                )
                if isinstance(balances_claimed, int) and balances_claimed == 1:
                    balances[address] = BalanceSheet()
                    continue

            try:
                response = self._get_cached_or_query_eligibility(address=address)
                if not isinstance(tokens := response.get('tokens'), list):
                    raise RemoteError(
                        f'Unexpected zksync lite eligibility response. Missing tokens list. '
                        f'Response was: {response}',
                        cause=FailureCause.BAD_DATA,
                    )

                entries: list[tuple[int, CryptoAsset, FVal]] = []
                parsing_failed = False
                for token in tokens:
                    if not isinstance(token, dict):
                        parsing_failed = True
                        log.error('Unexpected zksync lite eligibility token entry %s', token)
                        continue
                    if not isinstance(claim_index := token.get('claimIndex'), int):
                        parsing_failed = True
                        log.error('Invalid claimIndex in zksync lite eligibility token %s', token)
                        continue
                    try:
                        token_address = deserialize_evm_address(token['tokenAddress'])
                        if token_address == ZERO_ADDRESS:
                            asset = self.eth
                        else:
                            asset = get_or_create_evm_token(
                                userdb=self.database,
                                evm_address=token_address,
                                chain_id=ChainID.ETHEREUM,
                                evm_inquirer=self.ethereum_inquirer,
                                encounter=TokenEncounterInfo(
                                    description='Querying zksync lite eligibility token',
                                ),
                            )
                        amount = asset_normalized_value(
                            amount=deserialize_int_from_str(
                                symbol=token['rawBalance'],
                                location='zksync lite eligibility balance',
                            ),
                            asset=asset,
                        )
                    except (DeserializationError, KeyError, NotERC20Conformant, RemoteError) as e:
                        parsing_failed = True
                        msg = f'missing key {e!s}' if isinstance(e, KeyError) else str(e)
                        log.error(
                            'Failed to parse zksync lite eligibility token %s due to %s',
                            token,
                            msg,
                        )
                        continue

                    entries.append((claim_index, asset, amount))

                if len(entries) == 0:
                    if len(tokens) == 0:
                        with self.database.conn.write_ctx() as write_cursor:
                            self.database.set_dynamic_cache(
                                write_cursor=write_cursor,
                                name=DBCacheDynamic.ZKSYNC_LITE_BALANCES_CLAIMED,
                                value=1,
                                address=address,
                            )
                    balances[address] = BalanceSheet()
                    continue

                claimed_results = self.ethereum_inquirer.multicall_specific(
                    contract=claim_contract,
                    method_name='isClaimed',
                    arguments=[[entry[0]] for entry in entries],
                )
                all_claimed = True
                for idx, claimed_result in enumerate(claimed_results):
                    if claimed_result[0] is True:
                        continue

                    all_claimed = False
                    asset, amount = entries[idx][1], entries[idx][2]
                    unclaimed_entries.append((address, asset, amount))

                if all_claimed and parsing_failed is False:
                    with self.database.conn.write_ctx() as write_cursor:
                        self.database.set_dynamic_cache(
                            write_cursor=write_cursor,
                            name=DBCacheDynamic.ZKSYNC_LITE_BALANCES_CLAIMED,
                            value=1,
                            address=address,
                        )

            except RemoteError as e:
                log.error('Failed to query zksync balances for %s due to %s', address, e)

        if len(unclaimed_entries) != 0:
            try:
                prices = Inquirer.find_holding_prices(
                    list(dict.fromkeys(asset for _, asset, _ in unclaimed_entries)),
                )
            except RemoteError as e:
                log.error(
                    'Error processing zksync lite balance entries due to inability to '
                    'query prices: %s. Skipping balance entries',
                    e,
                )
            else:
                for address, asset, amount in unclaimed_entries:
                    balances[address].assets[asset][DEFAULT_BALANCE_LABEL] = Balance(
                        amount=amount,
                        value=prices.get(asset, ZERO_PRICE) * amount,
                    )

        return dict(balances)

    @staticmethod
    def redecode_status(
            cursor: DBCursor,
            tx_hash: EVMTxHash,
            delete_customized: bool,
    ) -> Literal['new', 'preserve', 'replace']:
        """An edit or match protects the whole transaction, even across event groups."""
        if (row := cursor.execute(
            'SELECT M.value FROM chain_events_info C '
            'CROSS JOIN history_events H ON H.identifier=C.identifier '
            'LEFT JOIN history_events_mappings M '
            'ON H.identifier=M.parent_identifier AND M.name=? AND M.value IN (?, ?) '
            'WHERE C.tx_ref=? AND H.location=? ORDER BY M.value DESC LIMIT 1',
            (
                HISTORY_MAPPING_KEY_STATE,
                HistoryMappingState.MATCHED.serialize_for_db(),
                None if delete_customized else HistoryMappingState.CUSTOMIZED.serialize_for_db(),
                tx_hash,
                LOCATION_ZKSYNC_LITE,
            ),
        ).fetchone()) is None:
            return 'new'

        return 'preserve' if row[0] is not None else 'replace'

    def decode_transaction(
            self,
            transaction: ZKSyncLiteTransaction,
            tracked_addresses: Sequence[ChecksumEvmAddress],
            replace_transaction: bool = False,
            delete_customized: bool = False,
    ) -> bool:
        """Save decoded events atomically. Return False for a protected transaction."""
        group_identifier = ZKL_IDENTIFIER.format(tx_hash=str(transaction.tx_hash))
        dbevents = DBHistoryEvents(self.database)
        with self.database.user_write() as write_cursor:
            # Check again under the write lock in case an event changed during the lookup.
            if (status := self.redecode_status(
                cursor=write_cursor,
                tx_hash=transaction.tx_hash,
                delete_customized=delete_customized,
            )) != 'preserve':
                if replace_transaction:
                    self._add_zksynctxs_db(write_cursor, [transaction], replace=True)

                if status == 'replace':
                    dbevents.delete_events_and_track(
                        write_cursor=write_cursor,
                        where_clause=(
                            'WHERE identifier IN (SELECT identifier FROM chain_events_info '
                            'WHERE tx_ref=?) AND location=?'
                        ),
                        where_bindings=(transaction.tx_hash, LOCATION_ZKSYNC_LITE),
                    )

                events = self._decode_events(transaction, tracked_addresses, group_identifier)
                if replace_transaction and status == 'replace' and len(events) == 0:
                    raise DataIntegrityError(f'No replacement events for zkSync Lite transaction {transaction.tx_hash!s}')  # noqa: E501

                for event in events:
                    if dbevents.add_history_event(write_cursor, event) is None:
                        raise DataIntegrityError(f'Could not save events for zkSync Lite transaction {transaction.tx_hash!s}')  # noqa: E501

            write_cursor.execute(
                'UPDATE zksynclite_transactions SET is_decoded=1 WHERE tx_hash=?',
                (transaction.tx_hash,),
            )

        return status != 'preserve'

    @staticmethod
    def _decode_events(
            transaction: ZKSyncLiteTransaction,
            tracked_addresses: Sequence[ChecksumEvmAddress],
            group_identifier: str,
    ) -> list[EvmEvent]:
        target = None
        tracked_from = transaction.from_address in tracked_addresses
        tracked_to = transaction.to_address in tracked_addresses
        events = []
        bridge_extra_data: dict[str, BridgeExtraData] | None = None
        event_data: list[tuple[int, HistoryEventType, HistoryEventSubType, Asset, FVal, ChecksumEvmAddress, ChecksumEvmAddress | None, str]] = []  # noqa: E501
        match transaction.tx_type:
            case ZKSyncLiteTXType.DEPOSIT:

                # This is a deposit from L1 to ZKSync Lite. from is in L1. to is in L2
                if tracked_to:  # decode only if receiver in zksync lite is ours
                    suffix = ''
                    if transaction.from_address != transaction.to_address:
                        suffix = f' address {transaction.to_address}'
                    notes = f'Bridge {transaction.amount} {transaction.asset.resolve_to_asset_with_symbol().symbol} from Ethereum to ZKSync Lite{suffix}'  # noqa: E501
                    bridge_extra_data = _make_bridge_extra_data(
                        from_chain=ChainID.ETHEREUM.serialize(),
                        to_chain=SupportedBlockchain.ZKSYNC_LITE.serialize(),
                        from_address=transaction.from_address,
                        to_address=transaction.to_address,
                    )
                    event_data.append((
                        0,
                        HistoryEventType.WITHDRAWAL,
                        HistoryEventSubType.BRIDGE,
                        transaction.asset,
                        transaction.amount,
                        transaction.to_address,  # type:ignore [arg-type]  # to_address should exist here
                        None,
                        notes,
                    ))

            case ZKSyncLiteTXType.WITHDRAW:
                # This is a withdrawal from ZKSync lite to L1. from is in L2 to is in L1
                if tracked_from:  # decode only if sender in zksync lite is ours
                    suffix = ''
                    if transaction.from_address != transaction.to_address:
                        suffix = f' address {transaction.to_address}'
                    notes = f'Bridge {transaction.amount} {transaction.asset.resolve_to_asset_with_symbol().symbol} from ZKSync Lite to Ethereum{suffix}'  # noqa: E501
                    bridge_extra_data = _make_bridge_extra_data(
                        from_chain=SupportedBlockchain.ZKSYNC_LITE.serialize(),
                        to_chain=ChainID.ETHEREUM.serialize(),
                        from_address=transaction.from_address,
                        to_address=transaction.to_address,
                    )
                    event_data.append((
                        0,
                        HistoryEventType.DEPOSIT,
                        HistoryEventSubType.BRIDGE,
                        transaction.asset,
                        transaction.amount,
                        transaction.from_address,
                        transaction.to_address,
                        notes,
                    ))

            case ZKSyncLiteTXType.TRANSFER:
                # Similar to chain/evm/decoding/base.py. Can abstract somehow?
                if tracked_from and tracked_to:
                    event_data.append((
                        0,
                        HistoryEventType.TRANSFER,
                        HistoryEventSubType.NONE,
                        transaction.asset,
                        transaction.amount,
                        transaction.from_address,
                        transaction.to_address,
                        f'Transfer {transaction.amount} {transaction.asset.resolve_to_asset_with_symbol().symbol} to {transaction.to_address}',  # noqa: E501
                    ))
                elif tracked_from:
                    event_data.append((
                        0,
                        HistoryEventType.SPEND,
                        HistoryEventSubType.NONE,
                        transaction.asset,
                        transaction.amount,
                        transaction.from_address,
                        transaction.to_address,
                        f'Send {transaction.amount} {transaction.asset.resolve_to_asset_with_symbol().symbol} to {transaction.to_address}',  # noqa: E501
                    ))
                elif tracked_to:
                    event_data.append((  # type: ignore[arg-type] # to_address exists here
                        0,
                        HistoryEventType.RECEIVE,
                        HistoryEventSubType.NONE,
                        transaction.asset,
                        transaction.amount,
                        transaction.to_address,
                        transaction.from_address,
                        f'Receive {transaction.amount} {transaction.asset.resolve_to_asset_with_symbol().symbol} from {transaction.from_address}',  # noqa: E501
                    ))

            case ZKSyncLiteTXType.FULLEXIT | ZKSyncLiteTXType.FORCEDEXIT:
                event_data.append((
                    0,
                    HistoryEventType.INFORMATIONAL,
                    HistoryEventSubType.NONE,
                    transaction.asset,
                    transaction.amount,
                    transaction.from_address,
                    transaction.to_address,
                    f'{"Full" if transaction.tx_type == ZKSyncLiteTXType.FULLEXIT else "Forced"} exit to Ethereum{"" if transaction.from_address == transaction.to_address else f" address {transaction.to_address}"}',  # noqa: E501
                ))

            case ZKSyncLiteTXType.CHANGEPUBKEY:
                if transaction.fee:
                    event_data.append((
                        0,
                        HistoryEventType.SPEND,
                        HistoryEventSubType.FEE,
                        transaction.asset,
                        transaction.fee,
                        transaction.from_address,
                        transaction.to_address,
                        f'Spend {transaction.fee} {transaction.asset.resolve_to_asset_with_symbol().symbol} to ChangePubKey',  # noqa: E501
                    ))
                else:
                    log.error(f'Found zksync lite ChangePubKey transaction {transaction} with no fee field. Skipping')  # noqa: E501

            case ZKSyncLiteTXType.SWAP:
                assert transaction.swap_data, 'Swap data exist for SWAP type'
                from_asset = transaction.swap_data.from_asset.resolve_to_asset_with_symbol()
                to_asset = transaction.swap_data.to_asset.resolve_to_asset_with_symbol()
                event_data.extend([(
                    0,
                    HistoryEventType.TRADE,
                    HistoryEventSubType.SPEND,
                    from_asset,
                    transaction.swap_data.from_amount,
                    transaction.from_address,
                    transaction.to_address,
                    f'Swap {transaction.swap_data.from_amount} {from_asset.symbol} via ZKSync Lite',  # noqa: E501
                ), (
                    1,
                    HistoryEventType.TRADE,
                    HistoryEventSubType.RECEIVE,
                    to_asset,
                    transaction.swap_data.to_amount,
                    transaction.from_address,
                    transaction.to_address,
                    f'Receive {transaction.swap_data.to_amount} {to_asset.symbol} as the result of a swap via ZKSync Lite',  # noqa: E501
                )])

        for sequence_index, event_type, event_subtype, asset, amount, location_label, target, notes in event_data:  # noqa: E501
            events.append(EvmEvent(
                group_identifier=group_identifier,
                tx_ref=transaction.tx_hash,
                sequence_index=sequence_index,
                timestamp=ts_sec_to_ms(transaction.timestamp),
                location=LOCATION_ZKSYNC_LITE,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=asset,
                amount=amount,
                location_label=location_label,
                address=target,
                notes=notes,
            ))

        if bridge_extra_data is not None and len(events) != 0:
            # the bridge event is always first. Labeling it with the bridge it went through
            # is what pairs it with its ethereum leg, which carries the same counterparty.
            events[0].extra_data = bridge_extra_data
            events[0].counterparty = CPT_ZKSYNC

        if (
            transaction.fee is not None and
            len(events) != 0 and
            events[0].event_type != HistoryEventType.RECEIVE and  # sender pays
            events[0].event_subtype != HistoryEventSubType.FEE  # ChangePubKey is itself a fee
        ):
            if events[0].event_type in (HistoryEventType.SPEND, HistoryEventType.TRANSFER):
                fee_type = 'Transfer'
            elif events[0].event_type == HistoryEventType.TRADE:
                fee_type = 'Swap'
            else:
                fee_type = 'Bridging'

            events.append(EvmEvent(
                group_identifier=group_identifier,
                tx_ref=transaction.tx_hash,
                sequence_index=events[-1].sequence_index + 1,
                timestamp=ts_sec_to_ms(transaction.timestamp),
                location=LOCATION_ZKSYNC_LITE,
                event_type=events[0].event_type,
                # Combinations that can come up are:
                # DEPOSIT/FEE, WITHDRAWAl/FEE, SPEND/FEE, TRANSFER/FEE
                event_subtype=HistoryEventSubType.FEE,
                asset=transaction.asset,
                amount=transaction.fee,
                location_label=events[0].location_label,
                address=target,
                notes=f'{fee_type} fee of {transaction.fee} {transaction.asset.resolve_to_asset_with_symbol().symbol}',  # noqa: E501,
                counterparty=events[0].counterparty,  # the bridge for a bridging fee, nothing otherwise  # noqa: E501
            ))

        return events

    def decode_undecoded_transactions(
            self,
            force_redecode: bool,
            send_ws_notifications: bool = False,
    ) -> int:
        """Return the number decoded, excluding protected transactions.

        A forced pass also considers previously decoded transactions. Websocket progress
        counts all transactions checked, including the ones that keep their events.
        """
        queryfilter, bindings = '', ()
        if not force_redecode:
            queryfilter, bindings = ' WHERE is_decoded=?', (0,)  # type: ignore

        transactions = self.get_db_transactions(queryfilter, bindings)
        if len(transactions) == 0:
            return 0

        with self.database.conn.read_ctx() as cursor:
            tracked_addresses = self.database.get_blockchain_accounts(cursor).zksync_lite

        total_transactions = len(transactions)
        decoded_count = 0
        for tx_index, transaction in enumerate(transactions):
            if self.decode_transaction(transaction, tracked_addresses):
                decoded_count += 1

            if send_ws_notifications and tx_index % 10 == 0:
                self.database.msg_aggregator.add_message(
                    message_type=WSMessageType.PROGRESS_UPDATES,
                    data={
                        'chain': EvmlikeChain.ZKSYNC_LITE,
                        'subtype': str(ProgressUpdateSubType.UNDECODED_TRANSACTIONS),
                        'total': total_transactions,
                        'processed': tx_index,
                    },
                )

        if send_ws_notifications:
            self.database.msg_aggregator.add_message(
                message_type=WSMessageType.PROGRESS_UPDATES,
                data={
                    'chain': EvmlikeChain.ZKSYNC_LITE,
                    'subtype': str(ProgressUpdateSubType.UNDECODED_TRANSACTIONS),
                    'total': total_transactions,
                    'processed': total_transactions,
                },
            )

        return decoded_count
