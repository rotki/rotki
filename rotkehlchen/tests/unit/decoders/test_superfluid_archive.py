"""Replay real USDCx logs against separately captured Arbitrum archive state."""

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.chain.arbitrum_one.modules.cctp.constants import USDC_IDENTIFIER_ARB
from rotkehlchen.chain.arbitrum_one.types import ArbitrumOneTransaction
from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.decoding.constants import ERC20_OR_ERC721_TRANSFER
from rotkehlchen.chain.evm.decoding.structures import DecoderContext
from rotkehlchen.chain.evm.decoding.superfluid.constants import (
    CPT_SUPERFLUID,
    FLOW_UPDATED_TOPIC,
    TOKEN_DOWNGRADED_TOPIC,
)
from rotkehlchen.chain.evm.structures import EvmTxReceipt, EvmTxReceiptLog
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.factories import make_ethereum_transaction
from rotkehlchen.types import ChainID, deserialize_evm_tx_hash
from rotkehlchen.utils.misc import bytes_to_address
from tools.scripts import capture_superfluid

if TYPE_CHECKING:
    from rotkehlchen.chain.arbitrum_one.decoding.decoder import ArbitrumOneTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.evm_event import EvmEvent
    from rotkehlchen.types import ChecksumEvmAddress

USDCX: Final = string_to_evm_address('0xFc55F2854e74b4f42D01a6d3DAAC4c52D9dfdcFf')
USDC: Final = string_to_evm_address(USDC_IDENTIFIER_ARB.split(':')[-1])
UNWRAPS: Final = {
    408606545: 2,
    350103980: 11300,
    353180487: 3600,
    378154403: 1000,
    378155248: 1000,
    378155627: 27000,
    395371438: 21198,
    401798477: 5994,
}
CASES: Final = json.loads(
    (Path(__file__).parents[2] / 'data' / 'superfluid_arbitrum.json').read_text(),
)


def _inventory(state: dict[str, str]) -> int:
    """These accounts have no owed deposit. Locked collateral still belongs to the sender."""
    assert int(state['owed']) == 0
    return int(state['available']) + int(state['deposit'])


def _rates(point: dict[str, Any]) -> dict[tuple[str, str], int]:
    return {(f['sender'], f['receiver']): int(f['rate']) for f in point['flows']}


def _receipt_log(raw: dict[str, Any]) -> EvmTxReceiptLog:
    return EvmTxReceiptLog(
        log_index=raw['index'],
        address=string_to_evm_address(raw['address']),
        topics=[bytes.fromhex(t[2:]) for t in raw['topics']],
        data=bytes.fromhex(raw['data'][2:]),
    )


def _check_unwrap(
        decoder: ArbitrumOneTransactionDecoder,
        point: dict[str, Any],
        owner: ChecksumEvmAddress,
        amount: int,
) -> tuple[EvmEvent, EvmEvent]:
    """Replay the three redemption logs in a fee-free transaction envelope."""
    assert len(point['logs']) == 3, point['block']
    tx_hash, = {raw['tx'] for raw in point['logs']}
    logs = [_receipt_log(raw) for raw in point['logs']]
    burn, payment, downgrade = logs
    assert burn.address == downgrade.address == USDCX
    assert burn.topics[0] == payment.topics[0] == ERC20_OR_ERC721_TRANSFER
    assert bytes_to_address(burn.topics[2]) == ZERO_ADDRESS
    assert payment.address == USDC
    assert bytes_to_address(payment.topics[1]) == USDCX
    assert downgrade.topics[0] == TOKEN_DOWNGRADED_TOPIC
    assert bytes_to_address(downgrade.topics[1]) == owner
    tx = ArbitrumOneTransaction(
        tx_hash=deserialize_evm_tx_hash(tx_hash), chain_id=ChainID.ARBITRUM_ONE,
        block_number=point['block'], timestamp=point['timestamp'], from_address=owner,
        to_address=USDCX, value=0, gas=0, gas_price=0, gas_used=0, input_data=b'',
        nonce=0, tx_type=2, db_id=0,
    )
    gas, returned, redeemed = decoder.decode_transaction_without_persistence(
        transaction=tx, tx_receipt=EvmTxReceipt(
            tx_hash=tx.tx_hash, chain_id=tx.chain_id, contract_address=None,
            status=True, tx_type=tx.tx_type, logs=logs,
        ), reload=False,
    )
    assert gas.event_subtype == HistoryEventSubType.FEE
    assert returned.event_type == HistoryEventType.SPEND
    assert returned.event_subtype == HistoryEventSubType.RETURN_WRAPPED
    assert returned.asset.identifier == f'eip155:42161/erc20:{USDCX}'
    assert redeemed.event_type == HistoryEventType.WITHDRAWAL
    assert redeemed.event_subtype == HistoryEventSubType.REDEEM_WRAPPED
    assert redeemed.asset.identifier == USDC_IDENTIFIER_ARB
    assert returned.amount == redeemed.amount == amount
    assert returned.location_label == redeemed.location_label == owner
    assert returned.counterparty == redeemed.counterparty == CPT_SUPERFLUID
    return returned, redeemed


@pytest.mark.parametrize(('case', 'arbitrum_one_accounts', 'blocks'), [
    ('both_endpoints', [
        '0x56a1A34F0d33788ebA53e2706854A37A5F275536',
        '0x706A70067BE19BdadBea3600Db0626859Ff25D74',
    ], [408603631, 408603632, 408604632, 408605635, 408606545, 408631021]),
    ('rate_changes_and_overlap', ['0xF6e750553b0ccB6EFFF7abc020F31b82461E6aEF'], [
        408617614, 408617615, 408618370, 408625000, 408630818, 408632302, 408632461,
        408632619, 408640000,
    ]),
    ('stream_to_unwrap', ['0xc132fC52992eB435Ed672B191Ec4aEB62d608222'], [
        345435275, 345435276, 350103980, 353180487, 370000000, 378154403, 378155248,
        378155627, 395371438, 396415845, 398400000, 400418298, 401798477,
    ]),
])
def test_superfluid_archive(
        database: DBHandler,
        arbitrum_one_transaction_decoder: ArbitrumOneTransactionDecoder,
        arbitrum_one_accounts: list[ChecksumEvmAddress],
        case: str,
        blocks: list[int],
) -> None:
    """Only the opening state seeds replay. Subsequent contract reads are independent checks."""
    with database.conn.read_ctx() as cursor, patch(
        'rotkehlchen.chain.evm.decoding.superfluid.decoder.globaldb_get_general_cache_values',
        return_value=[f'{USDCX},{USDC}'],
    ):
        arbitrum_one_transaction_decoder.reload_specific_decoders(cursor, {'Superfluid'})

    asset = CASES[case]['asset']
    assert asset == f'eip155:42161/erc20:{USDCX}'
    get_or_create_evm_token(
        userdb=database,
        evm_address=USDCX,
        chain_id=ChainID.ARBITRUM_ONE,
        name='Super USD Coin',
        symbol='USDCx',
        decimals=18,
        protocol=CPT_SUPERFLUID,
    )
    assert [p['block'] for p in CASES[case]['points']] == blocks
    opening, *points = CASES[case]['points']
    assert all(set(p['balances']) == set(arbitrum_one_accounts) for p in CASES[case]['points'])
    balances: dict[str, int] = {
        a: _inventory(opening['balances'][a]) for a in arbitrum_one_accounts
    }
    rates = _rates(opening)
    previous = opening['timestamp']

    def move(sender: str, receiver: str, amount: int) -> None:
        if sender in balances:
            balances[sender] -= amount
        if receiver in balances:
            balances[receiver] += amount

    for point in points:
        elapsed = point['timestamp'] - previous
        assert elapsed >= 0
        for (sender, receiver), rate in rates.items():
            move(sender, receiver, rate * elapsed)
        previous = point['timestamp']

        if (amount := UNWRAPS.get(point['block'])) is not None:
            _check_unwrap(
                arbitrum_one_transaction_decoder, point, arbitrum_one_accounts[0], amount,
            )

        for raw in point['logs']:
            log = _receipt_log(raw)
            if log.address == USDC or log.topics[0] == TOKEN_DOWNGRADED_TOPIC:
                assert point['block'] in UNWRAPS
                continue

            if log.topics[0] == ERC20_OR_ERC721_TRANSFER:
                assert log.address == USDCX
                move(
                    bytes_to_address(log.topics[1]),
                    bytes_to_address(log.topics[2]),
                    int.from_bytes(log.data),
                )
                continue

            assert log.topics[0] == FLOW_UPDATED_TOPIC
            output = arbitrum_one_transaction_decoder.decode_by_address_rules(DecoderContext(
                tx_log=log,
                transaction=replace(
                    make_ethereum_transaction(
                        tx_hash=deserialize_evm_tx_hash(raw['tx']),
                        timestamp=point['timestamp'],
                    ),
                    chain_id=ChainID.ARBITRUM_ONE,
                    block_number=point['block'],
                ),
                action_items=[],
                all_logs=[log],
                decoded_events=[],
            ), strict=True)
            assert output.events is not None
            event, = output.events
            assert event.asset.identifier == asset
            assert (data := event.extra_data) is not None
            rates[data['sender'], data['receiver']] = (
                FVal(data['flow_rate_per_second']) * 10**18
            ).to_int(exact=True)

        assert rates == _rates(point), point['block']
        for account, balance in balances.items():
            state = point['balances'][account]
            assert balance == _inventory(state), (point['block'], account)
            assert sum(
                rate * ((receiver == account) - (sender == account))
                for (sender, receiver), rate in rates.items()
            ) == int(state['net_rate']), (point['block'], account)


def test_superfluid_capture_block_identity() -> None:
    """Adjacent Arbitrum blocks can have the same timestamp and different rates."""
    before, after = CASES['rate_changes_and_overlap']['points'][:2]
    assert before['timestamp'] == after['timestamp']
    header = {
        'number': hex(after['block']), 'hash': after['hash'], 'timestamp': hex(after['timestamp']),
    }
    log = {
        'address': USDCX, 'blockNumber': header['number'], 'blockHash': before['hash'],
    }
    with (
        requests.Session() as session,
        patch.object(capture_superfluid, 'get_logs', return_value=[log]),
        patch.object(capture_superfluid, 'rpc', return_value=header) as rpc,
    ):
        with pytest.raises(ValueError, match='Inconsistent block identity'):
            capture_superfluid.capture(session, [], [after['block']])

        rpc.return_value = '0x' + '00' * 32
        capture_superfluid.read_state(
            session, after['hash'], capture_superfluid.CFA, 'getNetFlow',
            [USDCX, next(iter(after['balances']))], ['int96'],
        )
        assert rpc.call_args.args[-1] == {'blockHash': after['hash'], 'requireCanonical': True}


def test_superfluid_capture_ignores_anonymous_log() -> None:
    """A LOG0 alongside an unwrap must not hide either redemption leg."""
    point = CASES['stream_to_unwrap']['points'][-1]
    expected = [{
        'blockNumber': hex(point['block']), 'logIndex': hex(raw['index']),
        'transactionHash': raw['tx'], 'address': raw['address'], 'topics': raw['topics'],
    } for raw in point['logs']]
    receipt = {'logs': [{'address': USDCX, 'topics': []}, *expected]}
    with requests.Session() as session, patch.object(
        capture_superfluid, 'rpc', side_effect=[[expected[0]], [], [], [], receipt],
    ):
        assert capture_superfluid.get_logs(
            session, list(point['balances']), point['block'], point['block'],
        ) == expected
