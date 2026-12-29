import logging
from functools import cache
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from eth_abi import encode as encode_abi
from eth_utils import to_checksum_address, to_hex
from web3 import Web3

from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    asset_normalized_value,
    get_or_create_evm_token,
)
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.decoding.types import get_versioned_counterparty_label
from rotkehlchen.chain.decoding.utils import maybe_reshuffle_events
from rotkehlchen.chain.ethereum.oracles.constants import UNISWAP_FACTORY_ADDRESSES
from rotkehlchen.chain.ethereum.utils import MULTICALL_CHUNKS, generate_address_via_create2
from rotkehlchen.chain.evm.contracts import EvmContract, EvmContracts
from rotkehlchen.chain.evm.decoding.structures import ActionItem, DecoderContext, EvmDecodingOutput
from rotkehlchen.chain.evm.decoding.uniswap.utils import get_position_price_from_underlying
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.constants.resolver import tokenid_to_collectible_id
from rotkehlchen.errors.defi import DefiPoolError
from rotkehlchen.errors.misc import ContractReverted, RemoteError, RequestTooLargeError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import ChecksumEvmAddress, Price, TokenKind
from rotkehlchen.utils.misc import get_chunks

from .constants import UNISWAP_V3_NFT_MANAGER_ADDRESSES

if TYPE_CHECKING:
    from collections.abc import Callable

    from eth_typing import ABI
    from web3.types import BlockIdentifier

    from rotkehlchen.assets.asset import Asset, EvmToken
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import EvmTransaction

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

POOL_INIT_CODE_HASH: Final = '0xe34f199b19b2b4f47f68442619d555527d244f78a3297ea89325f843f87b8b54'


class CryptoAssetAmount(NamedTuple):
    """This is used to represent a pair of resolved crypto asset to an amount."""
    asset: EvmToken
    amount: FVal


def _get_single_asset_events_data(
        events: list[EvmEvent],
) -> tuple[Asset, FVal] | None:
    """Return the common asset and total amount for events involving exactly one asset."""
    if len(events) == 0:
        return None

    asset = events[0].asset
    if any(event.asset != asset for event in events[1:]):
        return None

    return asset, sum((event.amount for event in events), start=FVal(0))


def decode_uniswap_v3_like_router_swap(
        transaction: EvmTransaction,
        decoded_events: list[EvmEvent],
        counterparty: str,
        spend_notes: str,
        receive_notes: str,
        source_counterparties: set[str] | None = None,
        retain_non_swap_events: bool = True,
) -> list[EvmEvent]:
    """Consolidate the tracked endpoints of a Uniswap V3-like router swap.

    Supports split and multi-hop routes with a single source and destination asset, and subtracts
    same-asset refunds from the amount spent. ``spend_notes`` and ``receive_notes`` may contain
    ``{amount}`` and ``{symbol}`` placeholders.
    """
    allowed_counterparties = source_counterparties or set()
    spend_events, receive_events = [], []
    for event in decoded_events:
        if (
                event.location_label != transaction.from_address or
                (
                    event.counterparty is not None and
                    event.counterparty not in allowed_counterparties
                )
        ):
            continue

        if (
                (event.event_type == HistoryEventType.SPEND and event.event_subtype == HistoryEventSubType.NONE) or  # noqa: E501
                (event.event_type == HistoryEventType.TRADE and event.event_subtype == HistoryEventSubType.SPEND)  # noqa: E501
        ):
            spend_events.append(event)
        elif (
                (event.event_type == HistoryEventType.RECEIVE and event.event_subtype == HistoryEventSubType.NONE) or  # noqa: E501
                (event.event_type == HistoryEventType.TRADE and event.event_subtype == HistoryEventSubType.RECEIVE)  # noqa: E501
        ):
            receive_events.append(event)

    if (spend_data := _get_single_asset_events_data(spend_events)) is None:
        return decoded_events

    source_asset, spend_amount = spend_data
    refund_events = [event for event in receive_events if event.asset == source_asset]
    destination_events = [event for event in receive_events if event.asset != source_asset]
    if (receive_data := _get_single_asset_events_data(destination_events)) is None:
        return decoded_events

    if len(refund_events) != 0:
        spend_amount -= sum((event.amount for event in refund_events), start=FVal(0))
        if spend_amount <= FVal(0):
            return decoded_events

    gas_event = next(
        (event for event in decoded_events if event.counterparty == CPT_GAS),
        None,
    )
    if retain_non_swap_events is False and gas_event is None:
        return decoded_events

    _, receive_amount = receive_data
    spend_event, receive_event = spend_events[0], destination_events[0]
    for event, event_subtype, amount, notes in (
            (spend_event, HistoryEventSubType.SPEND, spend_amount, spend_notes),
            (receive_event, HistoryEventSubType.RECEIVE, receive_amount, receive_notes),
    ):
        event.event_type = HistoryEventType.TRADE
        event.event_subtype = event_subtype
        event.amount = amount
        event.location_label = transaction.from_address
        event.counterparty = counterparty
        event.address = transaction.to_address
        event.notes = notes.format(amount=amount, symbol=event.asset.symbol_or_name())

    if retain_non_swap_events is False:
        assert gas_event is not None
        gas_event.sequence_index = 0
        spend_event.sequence_index = 1
        receive_event.sequence_index = 2
        return [gas_event, spend_event, receive_event]

    removed_event_ids = {
        id(event)
        for event in (*spend_events[1:], *destination_events[1:], *refund_events)
    }
    result = [event for event in decoded_events if id(event) not in removed_event_ids]
    maybe_reshuffle_events(
        ordered_events=[spend_event, receive_event],
        events_list=result,
    )
    return result


def _compute_pool_address(
        uniswap_v3_factory_address: ChecksumEvmAddress,
        token0_address_raw: str,
        token1_address_raw: str,
        fee: int,
) -> ChecksumEvmAddress:
    """
    Generate the pool address from the Uniswap Factory Address, a pair of tokens
    and the fee using CREATE2 opcode.

    May raise:
    - DeserializationError
    """
    token_0 = to_checksum_address(token0_address_raw)
    token_1 = to_checksum_address(token1_address_raw)
    # Sort the addresses
    if int(token_0, 16) < int(token_1, 16):
        parameters = [token_0, token_1, fee]
    else:
        parameters = [token_1, token_0, fee]

    return generate_address_via_create2(
        address=uniswap_v3_factory_address,
        salt=to_hex(Web3.keccak(encode_abi(['address', 'address', 'uint24'], parameters))),
        init_code=POOL_INIT_CODE_HASH,
        is_init_code_hashed=True,
    )


class _Position(NamedTuple):
    """The immutable pool and tick range, followed by the mutable manager balances."""
    token0: str
    token1: str
    fee: int
    lower: int
    upper: int
    liquidity: int
    last_inside0: int
    last_inside1: int
    owed0: int
    owed1: int


@cache
def _pool_abi() -> ABI:
    """Keep a stable ABI object for the Web3 contract cache across positions and refreshes."""
    abi = EvmContracts.abi_or_none('UNISWAP_V3_POOL', fallback_to_packaged_db=True)
    assert abi is not None, 'Missing Uniswap V3 pool ABI'
    return abi


def _position_manager(evm_inquirer: EvmNodeInquirer) -> EvmContract:
    return EvmContract(
        address=UNISWAP_V3_NFT_MANAGER_ADDRESSES[evm_inquirer.chain_id],
        abi=evm_inquirer.contracts.erc721_abi,
    )


def _claimable_amount(
        tick: int,
        lower: int,
        upper: int,
        liquidity: int,
        global_growth: int,
        outside_lower: int,
        outside_upper: int,
        last_inside: int,
        owed: int,
) -> int:
    """Add growth since the last update to the raw amount held by the manager.
    Growth wraps at uint256. The stored amount can also include withdrawn principal.
    """
    below = outside_lower if tick >= lower else global_growth - outside_lower
    above = outside_upper if tick < upper else global_growth - outside_upper
    delta = (global_growth - below - above - last_inside) % (1 << 256)
    return owed + liquidity * delta // (1 << 128)


def _price_position(
        evm_inquirer: EvmNodeInquirer,
        position: _Position,
        tick: int,
        claimable_raw: tuple[int, int],
        price_func: Callable[[Asset], Price],
        historical: bool,
) -> Price:
    return get_position_price_from_underlying(
        evm_inquirer=evm_inquirer,
        token0_raw_address=position.token0,
        token1_raw_address=position.token1,
        tick_lower=position.lower,
        tick_upper=position.upper,
        liquidity=position.liquidity,
        tick=tick,
        claimable_raw=claimable_raw,
        price_func=price_func,
        require_complete=historical,
    )


def _decode_result(
        results: list[tuple[bool, bytes]],
        index: int,
        contract: EvmContract,
        method: str,
        arguments: list[int] | None = None,
) -> tuple[Any, ...]:
    if index >= len(results) or not results[index][0]:
        raise DeserializationError(f'Missing {method} result for {contract.address}')

    return contract.decode(results[index][1], method, arguments)


def _price_active_position(
        evm_inquirer: EvmNodeInquirer,
        manager: EvmContract,
        token: EvmToken,
        token_id: int,
        position: _Position,
        pool: EvmContract,
        results: list[tuple[bool, bytes]] | None,
        price_func: Callable[[Asset], Price],
        block_identifier: BlockIdentifier,
        historical: bool,
) -> Price:
    """A missing fee read must not discard an otherwise valid current liquidity quote."""
    def read(index: int, method: str, arguments: list[int] | None = None) -> tuple[Any, ...]:
        if results is not None:
            return _decode_result(results, index, pool, method, arguments)

        value = pool.call(evm_inquirer, method, arguments, block_identifier=block_identifier)
        return tuple(value) if isinstance(value, (tuple, list)) else (value,)

    tick = None
    try:
        if block_identifier == 'latest' and results is not None and len(results) > 5:
            if results[5][0] is False:
                log.debug('Uniswap V3 position reverted during refresh', token=token)
                return ZERO_PRICE

            position = _Position(*_decode_result(results, 5, manager, 'positions', [token_id])[2:])
            if position.liquidity == 0:  # removed between the two requests
                return _price_position(
                    evm_inquirer, position, position.lower, (position.owed0, position.owed1),
                    price_func, historical,
                )

        slot = read(0, 'slot0')
        if len(slot) < 2 or not isinstance(slot[1], int):
            raise DeserializationError('Invalid Uniswap V3 slot0')
        tick = slot[1]
        if block_identifier == 'latest' and (results is None or len(results) <= 5):
            raise DeserializationError('Missing same-block position data')

        growth0 = read(1, 'feeGrowthGlobal0X128')
        growth1 = read(2, 'feeGrowthGlobal1X128')
        lower = read(3, 'ticks', [position.lower])
        upper = read(4, 'ticks', [position.upper])
        if (
            len(lower) < 8 or len(upper) < 8 or lower[7] is not True or upper[7] is not True or
            len(growth0) != 1 or len(growth1) != 1 or
            not all(isinstance(value, int) for value in (
                growth0[0], growth1[0], lower[2], lower[3], upper[2], upper[3],
            ))
        ):
            raise DeserializationError('Invalid fee growth or uninitialized tick for active liquidity')  # noqa: E501

        claimable = (
            _claimable_amount(
                tick, position.lower, position.upper, position.liquidity, growth0[0],
                lower[2], upper[2], position.last_inside0, position.owed0,
            ),
            _claimable_amount(
                tick, position.lower, position.upper, position.liquidity, growth1[0],
                lower[3], upper[3], position.last_inside1, position.owed1,
            ),
        )
    except DeserializationError as e:
        if historical:
            raise

        log.warning(
            'Incomplete Uniswap V3 position quote, omitting unconfirmed growth',
            token=token, pool=pool.address, error=str(e),
        )
        if tick is None:
            try:
                slot = pool.call(evm_inquirer, 'slot0', block_identifier=block_identifier)
                if (
                    not isinstance(slot, (tuple, list)) or
                    len(slot) < 2 or not isinstance(slot[1], int)
                ):
                    raise DeserializationError('Invalid Uniswap V3 slot0')
                tick = slot[1]
            except (RemoteError, DeserializationError) as error:
                log.warning(
                    'Missing Uniswap V3 tick, valuing only stored amounts owed',
                    token=token, pool=pool.address, error=str(error),
                )
                position = position._replace(liquidity=0)
                tick = position.lower
        claimable = position.owed0, position.owed1

    return _price_position(evm_inquirer, position, tick, claimable, price_func, historical)


def _query_pool_batches(
        evm_inquirer: EvmNodeInquirer,
        calls: list[tuple[ChecksumEvmAddress, str]],
        stride: int,
        block_identifier: BlockIdentifier,
        historical: bool,
) -> list[list[tuple[bool, bytes]]]:
    """Retry oversized batches at position boundaries to keep each snapshot together."""
    try:
        results = evm_inquirer.multicall_2(
            calls=calls,
            require_success=False,
            block_identifier=block_identifier,
        )
    except RequestTooLargeError as e:
        if len(calls) > stride:
            middle = (len(calls) // stride // 2) * stride
            return [
                result for batch in (calls[:middle], calls[middle:])
                for result in _query_pool_batches(
                    evm_inquirer, batch, stride, block_identifier, historical,
                )
            ]

        if historical:
            raise

        log.warning('Uniswap V3 position exceeds provider limit', pool=calls[0][0], error=str(e))
        return [[]]
    except RemoteError as e:
        if historical:
            raise

        log.warning('Uniswap V3 pool multicall failed', pool=calls[0][0], error=str(e))
        results = []

    return [results[i:i + stride] for i in range(0, len(calls), stride)]


def _price_positions(
        evm_inquirer: EvmNodeInquirer,
        manager: EvmContract,
        positions: dict[EvmToken, tuple[int, _Position]],
        price_func: Callable[[Asset], Price],
        block_identifier: BlockIdentifier,
        historical: bool,
) -> dict[EvmToken, Price]:
    """Batch pool reads for active positions. At latest, read the mutable position state
    again in the very same call as the pool, since a collection can change it between calls.
    """
    prices: dict[EvmToken, Price] = {}
    pools: dict[EvmToken, EvmContract] = {}
    calls: list[tuple[ChecksumEvmAddress, str]] = []
    direct = (
        isinstance(block_identifier, int) and
        block_identifier < evm_inquirer.contract_multicall.deployed_block
    )
    for token, (token_id, position) in positions.items():
        if position.liquidity == 0:
            prices[token] = _price_position(
                evm_inquirer, position, position.lower, (position.owed0, position.owed1),
                price_func, historical,
            )
            continue

        pools[token] = pool = EvmContract(
            address=_compute_pool_address(
                uniswap_v3_factory_address=UNISWAP_FACTORY_ADDRESSES[3][evm_inquirer.chain_id],
                token0_address_raw=position.token0,
                token1_address_raw=position.token1,
                fee=position.fee,
            ),
            abi=_pool_abi(),
        )
        if direct:
            continue  # The pool existed before the chain's Multicall contract.

        calls.extend((
            (pool.address, pool.encode('slot0')),
            (pool.address, pool.encode('feeGrowthGlobal0X128')),
            (pool.address, pool.encode('feeGrowthGlobal1X128')),
            (pool.address, pool.encode('ticks', [position.lower])),
            (pool.address, pool.encode('ticks', [position.upper])),
        ))
        if block_identifier == 'latest':
            calls.append((manager.address, manager.encode('positions', [token_id])))

    if len(pools) == 0:
        return prices

    batches = None if direct else _query_pool_batches(
        evm_inquirer, calls, len(calls) // len(pools), block_identifier, historical,
    )
    for idx, (token, pool) in enumerate(pools.items()):
        token_id, position = positions[token]
        try:
            prices[token] = _price_active_position(
                evm_inquirer=evm_inquirer,
                manager=manager,
                token=token,
                token_id=token_id,
                position=position,
                pool=pool,
                results=None if batches is None else batches[idx],
                price_func=price_func,
                block_identifier=block_identifier,
                historical=historical,
            )
        except RemoteError as e:
            if historical:
                raise
            log.error('Failed to query Uniswap V3 liquidity', token=token, error=str(e))

    return prices


def _query_uniswap_v3_position(
        evm_inquirer: EvmNodeInquirer,
        token: EvmToken,
        price_func: Callable[[Asset], Price],
        block_identifier: BlockIdentifier,
        historical: bool,
) -> Price | None:
    """Read the NFT manager first so a burned position can be distinguished from a pool error."""
    if (collectible_id := tokenid_to_collectible_id(identifier=token.identifier)) is None:
        log.error('Can not read a Uniswap V3 position without a token ID', token=token)
        return None

    manager = _position_manager(evm_inquirer)
    try:
        result = manager.call(
            node_inquirer=evm_inquirer,
            method_name='positions',
            arguments=[token_id := int(collectible_id)],
            block_identifier=block_identifier,
        )
    except ContractReverted as e:
        log.debug('Uniswap V3 position reverted, so it holds nothing', token=token, error=str(e))
        return ZERO_PRICE
    except ValueError as e:
        log.error('Can not read a Uniswap V3 position', token=token, error=str(e))
        return None

    if not isinstance(result, (tuple, list)) or len(result) != 12:
        log.error('Incomplete Uniswap V3 position', token=token)
        return None

    try:
        return _price_positions(
            evm_inquirer=evm_inquirer,
            manager=manager,
            positions={token: (token_id, _Position(*result[2:]))},
            price_func=price_func,
            block_identifier=block_identifier,
            historical=historical,
        ).get(token)
    except ContractReverted as e:  # a pool revert does not mean the position was burned
        raise RemoteError(str(e), cause=e.cause) from e
    except (DeserializationError, DefiPoolError) as e:
        log.error('Failed to value Uniswap V3 position', token=token, error=str(e))
        return None


def get_uniswap_v3_position_price(
        evm_inquirer: EvmNodeInquirer,
        token: EvmToken,
        price_func: Callable[[Asset], Price],
        block_identifier: BlockIdentifier = 'latest',
) -> Price:
    """Price a current position, retaining its active liquidity on a failed fee read."""
    try:
        return _query_uniswap_v3_position(
            evm_inquirer, token, price_func, block_identifier, historical=False,
        ) or ZERO_PRICE
    except RemoteError as e:
        log.error('Failed to query a Uniswap V3 position', token=token, error=str(e))
        return ZERO_PRICE


def get_uniswap_v3_position_prices(
        evm_inquirer: EvmNodeInquirer,
        tokens: list[EvmToken],
        price_func: Callable[[Asset], Price],
) -> dict[EvmToken, Price]:
    """Price a group of known positions on one chain in two round trips per batch."""
    manager = _position_manager(evm_inquirer)
    prices: dict[EvmToken, Price] = {}
    price_func = cache(price_func)  # shared underlyings need one price per query
    for chunk in get_chunks(tokens, n=MULTICALL_CHUNKS):
        token_ids = {
            token: int(collectible_id) for token in chunk
            if (collectible_id := tokenid_to_collectible_id(token.identifier)) is not None and
            collectible_id.isdecimal()
        }
        if len(token_ids) == 0:
            continue

        try:
            results = evm_inquirer.multicall_2(
                calls=[
                    (manager.address, manager.encode('positions', [token_id]))
                    for token_id in token_ids.values()
                ],
                require_success=False,
            )
        except RemoteError as e:
            log.warning('Failed to batch Uniswap V3 positions', tokens=chunk, error=str(e))
            for token in chunk:
                prices[token] = get_uniswap_v3_position_price(evm_inquirer, token, price_func)
            continue

        positions = {}
        for idx, (token, token_id) in enumerate(token_ids.items()):
            try:
                raw = _decode_result(results, idx, manager, 'positions', [token_id])
            except DeserializationError as e:
                log.error('Could not read Uniswap V3 position', token=token, error=str(e))
                continue

            positions[token] = token_id, _Position(*raw[2:])

        prices.update(_price_positions(
            evm_inquirer=evm_inquirer,
            manager=manager,
            positions=positions,
            price_func=price_func,
            block_identifier='latest',
            historical=False,
        ))

    return prices


def query_uniswap_v3_position_price(
        evm_inquirer: EvmNodeInquirer,
        token: EvmToken,
        price_func: Callable[[Asset], Price],
        block_identifier: BlockIdentifier,
) -> Price | None:
    """Return zero for burned positions and None for incomplete historical valuations.
    Raises RemoteError on RPC failure so callers can distinguish outages from misses.
    """
    return _query_uniswap_v3_position(
        evm_inquirer, token, price_func, block_identifier, historical=True,
    )


def decode_uniswap_v3_like_deposit_or_withdrawal(
        context: DecoderContext,
        is_deposit: bool,
        counterparty: str,
        token0_raw_address: str,
        token1_raw_address: str,
        amount0_raw: int,
        amount1_raw: int,
        position_id: int,
        evm_inquirer: EvmNodeInquirer,
        display_name: str | None = None,
        native_payment: EvmEvent | None = None,
) -> EvmDecodingOutput:
    """This method decodes a Uniswap V3 like LP liquidity increase or decrease.

    Examples of such transactions are:
    https://etherscan.io/tx/0x6bf3588f669a784adf5def3c0db149b0cdbcca775e472bb35f00acedee263c4c (deposit)
    https://etherscan.io/tx/0x76c312fe1c8604de5175c37dcbbb99cc8699336f3e4840e9e29e3383970f6c6d (withdrawal)
    """  # noqa: E501
    new_action_items = []
    if display_name is None:
        display_name = get_versioned_counterparty_label(counterparty)
    if is_deposit:
        notes = f'Deposit {{amount}} {{asset}} to {display_name} LP {position_id}'
        from_event_type = HistoryEventType.SPEND
        to_event_type = HistoryEventType.DEPOSIT
        to_event_subtype = HistoryEventSubType.DEPOSIT_TO_PROTOCOL
    else:  # can only be 'removal'
        notes = f'Remove {{amount}} {{asset}} from {display_name} LP {position_id}'
        from_event_type = HistoryEventType.RECEIVE
        to_event_type = HistoryEventType.WITHDRAWAL
        to_event_subtype = HistoryEventSubType.WITHDRAW_FROM_PROTOCOL

    resolved_assets_and_amounts: list[CryptoAssetAmount] = []
    for token, amount in (
            (deserialize_evm_address(token0_raw_address), amount0_raw),
            (deserialize_evm_address(token1_raw_address), amount1_raw),
    ):
        token_with_data = get_or_create_evm_token(
            userdb=evm_inquirer.database,
            evm_address=token,
            chain_id=evm_inquirer.chain_id,
            token_kind=TokenKind.ERC20,
            evm_inquirer=evm_inquirer,
            encounter=TokenEncounterInfo(tx_ref=context.transaction.tx_hash),
        )
        resolved_assets_and_amounts.append(CryptoAssetAmount(
            asset=token_with_data,
            amount=asset_normalized_value(amount, token_with_data),
        ))

    found_events = [False, False]
    refund_event = None
    for event in context.decoded_events:
        if event.event_subtype != HistoryEventSubType.NONE:
            continue  # Avoid performing other checks if the event has a subtype other than NONE

        for idx, resolved_asset_amount in enumerate(resolved_assets_and_amounts):
            if found_events[idx]:
                continue  # Skip if we already found an event for this token

            if resolved_asset_amount.asset == evm_inquirer.wrapped_native_token and event.asset == evm_inquirer.native_token:  # noqa: E501
                maybe_event_asset_symbol = event.asset.symbol_or_name()
            else:
                if event.asset != resolved_asset_amount.asset:
                    continue

                maybe_event_asset_symbol = resolved_asset_amount.asset.symbol

            if (
                    from_event_type == HistoryEventType.SPEND and
                    event.event_type == HistoryEventType.RECEIVE
            ):
                # Unlike approved tokens where the contract requests an exact amount,
                # the approximate amount of the native asset sent may require a refund.
                refund_event = event
            elif event.event_type == from_event_type or event is native_payment:
                if event is native_payment:
                    if event.amount != resolved_asset_amount.amount:
                        continue
                    event.address = context.tx_log.address
                elif event.amount != resolved_asset_amount.amount:
                    if (
                            refund_event is not None and
                            event.amount - refund_event.amount == resolved_asset_amount.amount
                    ):
                        event.amount = resolved_asset_amount.amount
                    else:
                        continue

                event.extra_data = (event.extra_data or {}) | {'liquidity_pool': True}
                found_events[idx] = True
                event.event_type = to_event_type
                event.event_subtype = to_event_subtype
                event.counterparty = counterparty
                event.notes = notes.format(amount=event.amount, asset=maybe_event_asset_symbol)
                break

    if refund_event is not None:
        context.decoded_events.remove(refund_event)

    for resolved_asset_amount, found in zip(resolved_assets_and_amounts, found_events, strict=False):  # noqa: E501
        if found:
            continue  # Skip events that were found in decoded_events and are already modified.

        new_action_items.append(
            ActionItem(
                action='transform',
                from_event_type=from_event_type,
                from_event_subtype=HistoryEventSubType.NONE,
                asset=resolved_asset_amount.asset,
                amount=resolved_asset_amount.amount,
                to_event_type=to_event_type,
                to_event_subtype=to_event_subtype,
                to_notes=notes.format(
                    amount=resolved_asset_amount.amount,
                    asset=resolved_asset_amount.asset.symbol,
                ),
                to_counterparty=counterparty,
                extra_data={'liquidity_pool': True},
            ),
        )

    return EvmDecodingOutput(
        action_items=new_action_items,
        matched_counterparty=counterparty,
    )
