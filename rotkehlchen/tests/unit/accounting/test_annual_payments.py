import json
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import MagicMock, patch

import pytest
from eth_utils import to_checksum_address

from rotkehlchen.accounting.annual.history import iter_movements
from rotkehlchen.accounting.annual.payments import confirmed_payments, preview_payments
from rotkehlchen.accounting.annual.types import Movement
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.concurrency import TaskCancelledError
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BTC, A_ETH
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.bitcoin_event import BitcoinEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS
from rotkehlchen.types import BTCTxId, TimestampMS, deserialize_evm_tx_hash

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = ANNUAL_CLOSE_MARKS

EVM_TX: Final = '0x' + 'ab' * 32
BTC_TX: Final = 'c3' * 32
WALLET: Final = Bucket('ethereum', to_checksum_address(b'\xa7' * 20), None, 'ETH')
RECEIPT: Final = Movement(
    'receipt:1', 1, ONE, None, WALLET, 'receive', 'review', payment_tx=EVM_TX,
)


def _expected_digest(leg: Movement) -> str:
    return sha256(json.dumps((
        leg.source_details, leg.category, leg.treatment, leg.notes,
    )).encode()).hexdigest()


def _selection(payment: dict[str, Any], index: int = 0) -> dict[str, Any]:
    return {
        'location': payment['location'], 'tx_hash': payment['tx_hash'],
        **payment['candidates'][index],
    }


def test_preview_only_requires_a_unique_selected_column() -> None:
    """Unrelated columns can be repeated or unnamed in a spreadsheet export."""
    data = (
        'Note,,External ID,,Note\n'
        f'private,hidden,ethereum:{EVM_TX},unrelated,bitcoin:{BTC_TX}'
    )
    assert preview_payments([RECEIPT], data) == preview_payments(
        [RECEIPT], f'External ID\nethereum:{EVM_TX}',
    )
    with pytest.raises(InputError, match='duplicate columns'):
        preview_payments([RECEIPT], data.replace('Note,,', ' External ID ,,'))


def test_native_receipt_eligibility(database: DBHandler) -> None:
    """Only incoming NONE and PAYMENT on-chain receipts carry their native transaction ID."""
    events = [EvmEvent(
        tx_ref=deserialize_evm_tx_hash(EVM_TX),
        group_identifier='custom-group',
        sequence_index=index,
        timestamp=TimestampMS(1234),
        event_type=kind,
        event_subtype=subtype,
        asset=A_ETH,
        amount=FVal('0.000000000000000001'),
        location=LOCATION_ETHEREUM,
        location_label=WALLET.location_label,
        address=to_checksum_address(b'\x92' * 20),
        notes='Unrelated event notes',
    ) for index, (kind, subtype) in enumerate((
        (HistoryEventType.RECEIVE, HistoryEventSubType.NONE),
        (HistoryEventType.RECEIVE, HistoryEventSubType.PAYMENT),
        (HistoryEventType.RECEIVE, HistoryEventSubType.GRANT),
        (HistoryEventType.RECEIVE, HistoryEventSubType.REWARD),
        (HistoryEventType.RECEIVE, HistoryEventSubType.BRIDGE),
        (HistoryEventType.SPEND, HistoryEventSubType.PAYMENT),
        (HistoryEventType.TRANSFER, HistoryEventSubType.NONE),
    ))]
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=[
            *events, HistoryEvent(
                group_identifier=f'1{EVM_TX}', sequence_index=0, timestamp=TimestampMS(1000),
                event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH, amount=ONE, location=LOCATION_ETHEREUM,
            ),
        ])
    legs = list(iter_movements(database, 1, 2))
    assert [leg.payment_tx for leg in legs] == ['', EVM_TX, EVM_TX, '', '', '', '', '']
    assert preview_payments(legs, f'External ID\nethereum:{EVM_TX.upper()}') == {
        'payments': [{
            'location': 'ethereum', 'tx_hash': EVM_TX, 'occurrences': 1,
            'candidates': [{
                'source_digest': _expected_digest(leg),
                'ref': leg.ref, 'asset': 'ETH', 'amount': '0.000000000000000001',
                'address': WALLET.location_label, 'timestamp': 1,
            } for leg in legs[1:3]],
        }],
        'skipped': 0, 'invalid': 0,
    }


def test_bitcoin_multiple_outputs(database: DBHandler) -> None:
    """A repeated payment link may select exactly one of the transaction's tracked outputs."""
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=[
            BitcoinEvent(
                tx_ref=BTCTxId(BTC_TX.upper()), group_identifier='fictional-batch',
                sequence_index=index, timestamp=TimestampMS(1700), asset=A_BTC,
                event_type=kind, event_subtype=HistoryEventSubType.NONE,
                location_label=f'wallet-{index}', amount=FVal(amount),
            ) for index, (kind, amount) in enumerate((
                (HistoryEventType.SPEND, '1'),
                (HistoryEventType.RECEIVE, '0.01'),
                (HistoryEventType.RECEIVE, '0.02'),
            ))
        ])
    legs = list(iter_movements(database, 1, 2))
    assert [leg.payment_tx for leg in legs] == ['', BTC_TX, BTC_TX]
    with database.user_write() as cursor:
        cursor.executemany(
            'INSERT INTO bitcoin_events_addresses(event_identifier, address) VALUES(?, ?)',
            [(legs[0].source_ids[0], address) for address in ('recipient-b', 'recipient-a')],
        )
    updated = next(iter_movements(database, 1, 2))
    assert updated.source_details == (('recipient-a', ''), ('recipient-b', ''))
    result = preview_payments(legs, (
        '\ufeff"Order, number","Transaction"\r\n'
        f'"ignored, ""text""","https://mempool.space/tx/{BTC_TX}; bitcoin:{BTC_TX}"\r\n'
        f'"second\nline",https://blockstream.info/tx/{BTC_TX.upper()}#details\r\n'
    ), column='Transaction')
    assert result == {
        'payments': [{
            'location': 'bitcoin', 'tx_hash': BTC_TX, 'occurrences': 3,
            'candidates': [
                {'ref': legs[1].ref, 'asset': 'BTC', 'amount': '0.01',
                 'address': 'wallet-1', 'timestamp': 1,
                 'source_digest': _expected_digest(legs[1])},
                {'ref': legs[2].ref, 'asset': 'BTC', 'amount': '0.02',
                 'address': 'wallet-2', 'timestamp': 1,
                 'source_digest': _expected_digest(legs[2])},
            ],
        }],
        'skipped': 0, 'invalid': 0,
    }
    payment, = result['payments']
    assert confirmed_payments(legs, [second := _selection(payment, 1)]) == {
        legs[2].ref: f'Confirmed invoiced payment from bitcoin transaction {BTC_TX}',
    }
    with pytest.raises(InputError, match='only once'):
        confirmed_payments(legs, [_selection(payment), second])


@pytest.mark.parametrize(('host', 'location'), [
    ('etherscan.io', 'ethereum'),
    ('optimistic.etherscan.io', 'optimism'),
    ('basescan.org', 'base'),
    ('arbiscan.io', 'arbitrum one'),
    ('polygonscan.com', 'polygon pos'),
    ('gnosisscan.io', 'gnosis'),
    ('bscscan.com', 'binance sc'),
    ('scrollscan.com', 'scroll'),
    ('hyperevmscan.io', 'hyperliquid'),
    ('monadscan.com', 'monad'),
    ('sonicscan.org', 'sonic'),
    ('robinhoodchain.blockscout.com', 'robinhood'),
    ('explorer.inkonchain.com', 'ink'),
])
def test_explorer_and_explicit_references(host: str, location: str) -> None:
    leg = replace(RECEIPT, destination=WALLET._replace(location=location))
    result = preview_payments([leg], (
        f'External ID\nHTTPS://{host.upper()}/tx/{EVM_TX.upper()}/?ignored=yes#eventlog\n'
        f'{location.replace(" ", "_")}:{EVM_TX}'
    ))
    assert result == {
        'payments': [{
            'location': location, 'tx_hash': EVM_TX, 'occurrences': 2,
            'candidates': [{
                'ref': 'receipt:1', 'asset': 'ETH', 'amount': '1',
                'source_digest': _expected_digest(leg),
                'address': WALLET.location_label, 'timestamp': 1,
            }],
        }],
        'skipped': 0, 'invalid': 0,
    }


def test_chain_scope_and_unmatched_references() -> None:
    """Keep distinct networks even when their transaction hashes are identical."""
    data = (
        f'External ID\nhttps://basescan.org/tx/{EVM_TX}; ethereum:{EVM_TX}\n'
        f'https://www.blockchain.com/explorer/transactions/bch/{BTC_TX}\n'
        f'https://zkscan.io/explorer/transactions/{EVM_TX}\n'
    )
    base = replace(RECEIPT, ref='base', destination=WALLET._replace(location='base'))
    result = preview_payments(legs := [RECEIPT, base], data)
    assert [
        (item['location'], item['tx_hash'], [row['ref'] for row in item['candidates']])
        for item in result['payments']
    ] == [
        ('base', EVM_TX, ['base']),
        ('ethereum', EVM_TX, ['receipt:1']),
        ('bitcoin cash', BTC_TX, []),
        ('zksync lite', EVM_TX, []),
    ]
    assert set(confirmed_payments(legs, [
        _selection(item) for item in result['payments'][:2]
    ])) == {'base', 'receipt:1'}


def test_solana_references_are_case_sensitive() -> None:
    prefix = str(Signature.from_bytes(b'\x19' * 64))[:-1]
    leg = replace(
        RECEIPT, destination=Bucket('solana', 'wallet', None, 'SOL'), payment_tx=prefix + 'A',
    )
    result = preview_payments([leg], (
        f'External ID\nhttps://solscan.io/tx/{prefix}A\nsolana:{prefix}A\n'
        f'solana:{prefix}a\nsolana:{"0" * 88}'
    ))
    matched, other = result['payments']
    assert matched['tx_hash'] == prefix + 'A' and matched['occurrences'] == 2
    assert len(matched['candidates']) == 1
    assert other['tx_hash'] == prefix + 'a' and other['candidates'] == []
    assert result['invalid'] == 1


def test_nonchain_and_malformed_references_stay_private() -> None:
    invalid = (
        'https://etherscan.io/tx/0xabcd',
        f'https://etherscan.io.invalid/tx/{EVM_TX}',
        f'https://etherscan.io@other.invalid/tx/{EVM_TX}',
        f'https://etherscan.io/address/{EVM_TX}',
        f'https://mempool.space/testnet/tx/{BTC_TX}',
        f'https://etherscan.io/tx/{EVM_TX}/other',
        f'bitcoin:{EVM_TX}', f'ethereum:{BTC_TX}', f'unsupported:{EVM_TX}',
        'bitcoin:not-a-hash', '0xnot-a-hash', BTC_TX,
    )
    assert preview_payments([RECEIPT], (
        'External ID,Notes\n'
        f'order-123,ethereum:{EVM_TX}\n'
        'provider:unrelated,fictional\n'
        'https://example.invalid/order/123,ignored\n'
        ',empty\n'
        f'{";".join(invalid)},invalid\n'
    )) == {'payments': [], 'skipped': 4, 'invalid': len(invalid)}


@pytest.mark.parametrize(('data', 'message'), [
    ('', 'missing the selected column'),
    ('other\nfictional', 'missing the selected column'),
    ('selected,selected\nfictional,value', 'duplicate columns'),
    ('selected,other\nfictional', 'Unexpected field count'),
    ('selected\nfictional,extra', 'Unexpected field count'),
    ('selected\n"fictional', 'Invalid payment CSV'),
    ('selected\n"fictional"tail', 'Invalid payment CSV'),
])
def test_redacted_csv_errors(data: str, message: str) -> None:
    with pytest.raises(InputError, match=message) as exc:
        preview_payments([], data.replace('selected', 'fictional-column'), 'fictional-column')
    assert 'fictional' not in str(exc.value)


@pytest.fixture(name='selection')
def fixture_selection() -> dict[str, Any]:
    payment, = preview_payments([RECEIPT], f'External ID\nethereum:{EVM_TX}')['payments']
    return _selection(payment)


@pytest.mark.parametrize(('field', 'value'), [
    ('ref', 'unrelated'), ('location', 'base'), ('tx_hash', '0x' + BTC_TX),
    ('asset', 'TEST'), ('amount', '0.99'), ('address', 'other-wallet'), ('timestamp', 2),
    ('timestamp', True), ('amount', 1), ('tx_hash', None), ('ref', []),
])
def test_confirmation_rechecks_identity(
        selection: dict[str, Any],
        field: str,
        value: Any,
) -> None:
    with pytest.raises(InputError, match=r'[Pp]ayment selection') as exc:
        confirmed_payments([RECEIPT], [{**selection, field: value}])
    assert EVM_TX not in str(exc.value)
    assert RECEIPT.ref not in str(exc.value)


@pytest.mark.parametrize('legs', [
    [],
    [replace(RECEIPT, payment_tx='')],
    [replace(RECEIPT, source=WALLET, treatment='transfer')],
    [replace(RECEIPT, destination=None, source=WALLET)],
    [replace(RECEIPT, problem='Incomplete transfer')],
    [replace(RECEIPT, pair='swap')],
    [replace(RECEIPT, matched_ref='linked')],
])
def test_disqualified_receipt(legs: list[Movement], selection: dict[str, Any]) -> None:
    payment, = preview_payments(legs, f'External ID\nethereum:{EVM_TX}')['payments']
    assert payment['candidates'] == []
    with pytest.raises(InputError, match='no longer matches'):
        confirmed_payments(legs, [selection])


def test_confirm_once(selection: dict[str, Any]) -> None:
    assert confirmed_payments([RECEIPT], []) == {}
    uppercase = {**selection, 'tx_hash': EVM_TX.upper()}
    assert confirmed_payments([RECEIPT], [uppercase]) == {
        RECEIPT.ref: f'Confirmed invoiced payment from ethereum transaction {EVM_TX}',
    }
    with pytest.raises(InputError, match='only once'):
        confirmed_payments([RECEIPT], [selection, uppercase])
    with pytest.raises(InputError, match='only once'):
        confirmed_payments([RECEIPT], [selection, {**selection, 'location': 'base'}])
    with pytest.raises(InputError, match='no longer matches'):
        confirmed_payments([RECEIPT, RECEIPT], [selection])


def test_single_history_scan_per_phase() -> None:
    hashes = [f'0x{index:064x}' for index in range(512)]
    legs = MagicMock(spec=list)
    legs.__iter__.return_value = [
        replace(RECEIPT, ref=str(index), payment_tx=tx_hash)
        for index, tx_hash in enumerate(hashes)
    ]
    result = preview_payments(legs, 'External ID\n' + '\n'.join(
        f'ethereum:{tx_hash};ethereum:{tx_hash}' for tx_hash in reversed(hashes)
    ))
    legs.__iter__.assert_called_once_with()
    assert len(result['payments']) == len(hashes)
    assert all(payment['occurrences'] == 2 for payment in result['payments'])
    reasons = confirmed_payments(legs, [_selection(payment) for payment in result['payments']])
    assert legs.__iter__.call_count == 2
    assert len(reasons) == len(hashes)


def test_payment_cancellation(selection: dict[str, Any]) -> None:
    with (
        patch('rotkehlchen.accounting.annual.payments.checkpoint', side_effect=TaskCancelledError),
        pytest.raises(TaskCancelledError),
    ):
        preview_payments([], f'External ID\nethereum:{EVM_TX}')
    with (
        patch(
            'rotkehlchen.accounting.annual.payments.checkpoint',
            side_effect=[None, TaskCancelledError],
        ),
        pytest.raises(TaskCancelledError),
    ):
        confirmed_payments([RECEIPT], [selection])


@pytest.mark.parametrize('separator', ['?', '#'])
def test_private_url_metadata(separator: str) -> None:
    assert preview_payments(
        [RECEIPT],
        f'External ID\nhttps://etherscan.io/tx/{EVM_TX}{separator}memo;bitcoin:{BTC_TX}',
    ) == preview_payments([RECEIPT], f'External ID\nethereum:{EVM_TX}')
