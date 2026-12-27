from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

import pytest

from rotkehlchen.accounting.annual.engine import calculate
from rotkehlchen.accounting.annual.history import iter_movements
from rotkehlchen.accounting.annual.service import (
    AnnualCloseConflict,
    approve_revision,
    calculate_revision,
)
from rotkehlchen.accounting.annual.types import Movement
from rotkehlchen.accounting.cost_basis.eth2 import validator_eth2_bucket
from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION
from rotkehlchen.chain.ethereum.modules.eth2.structures import ValidatorType
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_BTC, A_CETH, A_ETH, A_EUR, A_WETH
from rotkehlchen.constants.limits import FREE_HISTORY_EVENTS_LIMIT
from rotkehlchen.db.constants import HistoryEventLinkType
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.swap import SwapEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_COINBASE,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS
from rotkehlchen.tests.utils.cost_basis_report import add_eth2_validators
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_ethereum_transaction, make_evm_tx_hash
from rotkehlchen.types import Timestamp, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.types import ChecksumEvmAddress, EVMTxHash

pytestmark = ANNUAL_CLOSE_MARKS

WALLET: Final = Bucket(LOCATION_ETHEREUM, TEST_ADDR1, None, A_ETH.identifier)


def _event(
        group: str,
        kind: HistoryEventType = HistoryEventType.RECEIVE,
        subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        *,
        at: int = 1000,
        index: int = 0,
        amount: str = '1',
        asset: Asset = A_ETH,
        location: LocationIdentifier = LOCATION_ETHEREUM,
        location_label: ChecksumEvmAddress | None = TEST_ADDR1,
        address: ChecksumEvmAddress | None = None,
        counterparty: str | None = None,
        tx_ref: EVMTxHash | None = None,
) -> EvmEvent:
    return EvmEvent(
        group_identifier=group,
        tx_ref=tx_ref or make_evm_tx_hash(),
        timestamp=TimestampMS(at),
        sequence_index=index,
        event_type=kind,
        event_subtype=subtype,
        amount=FVal(amount),
        asset=asset,
        location=location,
        location_label=location_label,
        address=address,
        counterparty=counterparty,
    )


def _store(database: DBHandler, *events: HistoryBaseEntry) -> list[int]:
    history = DBHistoryEvents(database)
    identifiers = []
    with database.user_write() as cursor:
        for event in events:
            identifier = history.add_history_event(write_cursor=cursor, event=event)
            assert identifier is not None
            identifiers.append(identifier)

    return identifiers


def _link(database: DBHandler, kind: HistoryEventLinkType, left: int, right: int) -> None:
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO history_event_links(left_event_id, right_event_id, link_type) '
            'VALUES(?, ?, ?)',
            (left, right, kind.serialize_for_db()),
        )


def _eth_report(database: DBHandler, *, principal: bool = False) -> dict[str, Any]:
    return calculate(database=database, inputs={
        'year': 1970,
        'principal_protocols': ['lender'] if principal else [],
        'mappings': [{'asset': A_WETH.identifier, 'pool': A_ETH.identifier}],
        'prices': [
            {'asset': 'ETH', 'timestamp': ts, 'price': '2', 'reason': 'Synthetic quote'}
            for ts in (1, 31536000)
        ],
    }, previous=None)


@pytest.mark.parametrize('db_settings', [{'annual_close_enabled': True}])
def test_annual_order_at_shared_block_time(database: DBHandler) -> None:
    """A later block's payment can spend an earlier grant even if its group sorts first."""
    debit = _event('a-payment', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT)
    credit = _event('z-grant', subtype=HistoryEventSubType.GRANT)
    _store(database, debit, credit)
    before = _eth_report(database)
    assert any('Insufficient ETH inventory' in row['message'] for row in before['issues'])
    with database.user_write() as cursor:
        DBEvmTx(database).add_transactions(
            write_cursor=cursor,
            evm_transactions=[
                replace(
                    make_ethereum_transaction(tx_hash=event.tx_ref, timestamp=Timestamp(1)),
                    block_number=block,
                ) for event, block in ((debit, 20), (credit, 19))
            ],
            relevant_address=None,
        )

    draft = calculate_revision(database, inputs={
        'year': 1970,
        'prices': [{'asset': 'ETH', 'timestamp': 1, 'price': '2', 'reason': 'Synthetic quote'}],
    })
    report = draft['report']
    assert [row['group'] for row in report['journal']] == ['z-grant', 'a-payment']
    assert report['issues'] == []
    assert report['history_digest'] != before['history_digest']
    assert report['total_pnl'] == '2'

    with database.user_write() as cursor:
        cursor.execute(
            'UPDATE evm_transactions SET block_number=21 WHERE tx_hash=?', (credit.tx_ref,),
        )
    with pytest.raises(AnnualCloseConflict, match='History has changed'):
        approve_revision(database, draft['identifier'])


def test_complete_read_only_interval(database: DBHandler) -> None:
    """Include the last millisecond, skip ignored groups and close the snapshot before yielding."""
    first = _event('first', subtype=HistoryEventSubType.GRANT, index=1500)
    first.notes = 'Synthetic grant'
    last_id, first_id, *_ = _store(
        database,
        (last := _event('last', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT, at=2999)),
        first,
        _event('previous', at=999),
        _event('next', at=3000),
        _event('ignored action', at=1500),
        _event('ignored asset', asset=A_BTC),
        _event('zero', amount='0'),
        _event('approval', HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE),
        EthWithdrawalEvent(
            validator_index=11,
            timestamp=TimestampMS(1750),
            amount=ONE,
            withdrawal_address=TEST_ADDR2,
            is_exit=False,
        ),
    )
    with database.conn.write_ctx() as cursor:  # no last_write_ts update after total_changes()
        database.add_to_ignored_action_ids(write_cursor=cursor, identifiers=['ignored action'])
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_BTC)
        changes = cursor.execute('SELECT total_changes()').fetchone()

    expected = [
        Movement(f'first:1500:{first_id}', 1, ONE, None, WALLET, 'grant', 'income',
                 notes='Synthetic grant', group='first', source_ids=(first_id,),
                 source_keys=(f'ethereum:1500:tx:{first.tx_ref}',)),
        Movement(f'last:0:{last_id}', 2, ONE, WALLET, None, 'payment', 'payment',
                 group='last', source_ids=(last_id,),
                 source_keys=(f'ethereum:0:tx:{last.tx_ref}',)),
    ]
    assert list(iter_movements(database, 1, 3)) == expected
    assert list(iter_movements(database, 3, 3)) == []
    movements = iter_movements(database, 1, 3)
    assert next(movements) == expected[0]
    with database.user_write() as cursor:
        assert cursor.execute('SELECT total_changes()').fetchone() == changes
        cursor.execute('UPDATE history_events SET amount=? WHERE identifier=?', ('2', last_id))
    assert list(movements) == expected[1:]
    assert list(iter_movements(database, 1, 3))[-1].amount == FVal(2)


def test_ignored_assets_are_local_to_the_history_snapshot(database: DBHandler) -> None:
    """A concurrent change must apply only to the next close, including mixed groups."""
    _store(database, _event('mixed'), _event('mixed', index=1, asset=A_BTC))
    with database.conn.read_snapshot_ctx() as snapshot:
        assert snapshot.execute('SELECT COUNT(*) FROM history_events').fetchone() == (2,)
        with database.user_write() as cursor:
            database.add_to_ignored_assets(write_cursor=cursor, asset=A_BTC)
        assert [leg.bucket.asset for leg in iter_movements(database, 1, 2)] == ['ETH', 'BTC']

    assert [leg.bucket.asset for leg in iter_movements(database, 1, 2)] == ['ETH']


def test_receipts_spends_and_noops(database: DBHandler) -> None:
    profit = _event('derived', subtype=HistoryEventSubType.REWARD)
    profit.extra_data = {'lp_profit': {'task_id': 'lp', 'exit_event_id': 123}}
    _store(
        database,
        _event('a', subtype=HistoryEventSubType.DONATE),
        _event('b', subtype=HistoryEventSubType.PAYMENT),
        _event('c', HistoryEventType.STAKING, HistoryEventSubType.REWARD),
        _event('d', HistoryEventType.SPEND, HistoryEventSubType.FEE, amount='1e-18'),
        _event('e'),
        _event('f', HistoryEventType.SPEND),
        _event('g', HistoryEventType.LOSS),
        _event('h', subtype=HistoryEventSubType.INTEREST),
        _event('i', subtype=HistoryEventSubType.AIRDROP),
        _event('j', subtype=HistoryEventSubType.SPAM),
        _event('k', HistoryEventType.EXCHANGE_ADJUSTMENT, HistoryEventSubType.SPEND),
        _event('l', HistoryEventType.TRANSFER, address=TEST_ADDR1),
        profit,
    )
    legs = list(iter_movements(database, 0, 2))
    assert [(leg.category, leg.treatment) for leg in legs] == [
        ('donation', 'income'), ('payment received', 'income'), ('reward', 'income'),
        ('fee', 'expense'), ('receive', 'review'), ('spend', 'review'), ('loss', 'expense'),
        ('interest', 'income'), ('airdrop', 'income'), ('spam', 'exclude'),
    ]
    assert legs[3].amount == FVal('1e-18')
    assert all(not leg.problem for leg in legs)


def test_unwrapped_protocol_principal_is_opt_in(database: DBHandler) -> None:
    _store(
        database,
        _event('a', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
               counterparty='lender'),
        _event('b', HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
               counterparty='lender', amount='1.5'),
    )
    assert [leg.treatment for leg in iter_movements(database, 1, 2)] == ['transfer', 'transfer']
    assert [leg.treatment for leg in iter_movements(
        database, 1, 2, principal_protocols=frozenset({'lender'}),
    )] == ['principal_in', 'principal_out']


def test_native_buckets_and_unit_conversions(database: DBHandler) -> None:
    _store(
        database,
        _event('a', HistoryEventType.TRANSFER, address=TEST_ADDR2),
        _event('b', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
               counterparty='protocol'),
        _event('c', HistoryEventType.WITHDRAWAL, HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
               counterparty='protocol'),
        _event('d', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
        _event('d', HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, index=1),
        _event('d', subtype=HistoryEventSubType.RECEIVE_WRAPPED, index=2, asset=A_WETH),
        _event('e', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, asset=A_WETH),
        _event('e', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED, index=1),
    )
    legs = list(iter_movements(database, 0, 2))
    assert [(leg.source, leg.destination) for leg in legs] == [
        (WALLET, WALLET._replace(location_label=TEST_ADDR2)),
        (WALLET, protocol := WALLET._replace(protocol='protocol')),
        (protocol, WALLET),
        (WALLET, wrapped := WALLET._replace(asset=A_WETH.identifier)),
        (wrapped, WALLET),
    ]
    assert all(leg.treatment == 'transfer' and not leg.problem for leg in legs)


@pytest.mark.parametrize('principal', [False, True])
def test_wrapped_payment_cannot_use_a_later_receipt_in_the_same_transaction(
        database: DBHandler,
        principal: bool,
) -> None:
    _, deposit, payment, receipt = _store(
        database,
        _event('grant', subtype=HistoryEventSubType.GRANT),
        _event('wrap', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
               tx_ref=(tx_ref := make_evm_tx_hash()), counterparty='lender'),
        _event('wrap', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT,
               tx_ref=tx_ref, index=1, asset=A_WETH),
        _event('wrap', subtype=HistoryEventSubType.RECEIVE_WRAPPED, index=2, asset=A_WETH,
               tx_ref=tx_ref, counterparty='lender'),
    )
    report = _eth_report(database, principal=principal)
    assert any(
        issue['blocking'] and issue['ref'] == f'wrap:1:{payment}' and
        'Negative' in issue['message'] for issue in report['issues']
    )
    sent, spent, received = report['journal'][1:]
    assert sent['ref'] == received['matched_ref'] == f'wrap:0:{deposit}'
    assert spent['ref'] == f'wrap:1:{payment}'
    assert received['ref'] == sent['matched_ref'] == f'wrap:2:{receipt}'
    assert sent['destination'] == received['source']
    assert sent['destination']['location'] == ASSET_MOVEMENT_TRANSIT_LOCATION
    assert received['treatment'] == ('principal_in' if principal else 'transfer')


def test_lending_principal_tracks_underlying_and_preserves_receipt_units(
        database: DBHandler,
) -> None:
    deposit, mint, burn, _, redeem, _ = _store(
        database,
        _event('deposit', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
               amount='12.34', counterparty='lender'),
        _event('deposit', subtype=HistoryEventSubType.RECEIVE_WRAPPED, index=1, asset=A_WETH,
               amount='1.000000000000000001', counterparty='lender'),
        _event('redeem', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, at=1500,
               asset=A_WETH, amount='0.5', counterparty='lender'),
        _event('redeem', subtype=HistoryEventSubType.INTEREST, index=1, asset=A_WETH, at=1500,
               amount='0.02', counterparty='lender'),
        _event('redeem', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
               at=1500, index=2, amount='6.7', counterparty='lender'),
        _event('redeem', subtype=HistoryEventSubType.PAYMENT, index=3, asset=A_WETH, at=1500,
               amount='0.03', counterparty='lender'),
    )
    default = list(iter_movements(database, 1, 2))
    assert default == list(iter_movements(
        database, 1, 2, principal_protocols=frozenset({'other'}),
    ))
    assert [leg.treatment for leg in default] == [
        'review', 'review', 'review', 'income', 'review', 'income',
    ]
    assert all(default[i].problem for i in (0, 1, 2, 4))

    inbound, outbound, interest, arrival, payment = list(iter_movements(
        database, 1, 2, principal_protocols=frozenset({'lender'}),
    ))
    assert (interest, payment) == (default[3], default[5])
    assert inbound.source == arrival.destination == WALLET
    assert inbound.destination == outbound.source == WALLET._replace(protocol='lender')
    assert outbound.destination == arrival.source
    assert arrival.source is not None
    assert arrival.source.location == ASSET_MOVEMENT_TRANSIT_LOCATION
    assert arrival.source.asset == A_ETH.identifier
    assert inbound.treatment == 'principal_in' and outbound.treatment == 'principal_out'
    assert arrival.treatment == 'transfer' and arrival.wrapped_amount is None
    assert inbound.amount == FVal('12.34') and outbound.amount == arrival.amount == FVal('6.7')
    assert inbound.wrapped_asset == outbound.wrapped_asset == A_WETH.identifier
    assert inbound.wrapped_amount == FVal('1.000000000000000001')
    assert outbound.wrapped_amount == FVal('0.5')
    assert inbound.ref == f'deposit:0:{deposit}' and inbound.matched_ref == f'deposit:1:{mint}'
    assert outbound.ref == arrival.matched_ref == f'redeem:0:{burn}'
    assert arrival.ref == outbound.matched_ref == f'redeem:2:{redeem}'
    assert inbound.group == 'deposit' and outbound.group == 'redeem'
    assert not inbound.problem and not outbound.problem and not arrival.problem


def test_redemption_settles_principal_and_yield_after_an_intervening_fee(
        database: DBHandler,
) -> None:
    _store(
        database,
        _event('grant', subtype=HistoryEventSubType.GRANT, amount='1.5'),
        _event('supply', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
               at=1100, tx_ref=(supply := make_evm_tx_hash()), counterparty='lender'),
        _event('supply', subtype=HistoryEventSubType.RECEIVE_WRAPPED, at=1100, index=1,
               asset=A_CETH, amount='50', tx_ref=supply, counterparty='lender'),
        _event('redeem', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED, at=1200,
               asset=A_CETH, amount='50', tx_ref=(redeem := make_evm_tx_hash()),
               counterparty='lender'),
        _event('redeem', HistoryEventType.SPEND, HistoryEventSubType.FEE, at=1200,
               index=1, amount='0.1', tx_ref=redeem),
        _event('redeem', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
               at=1200, index=2, amount='1.2', tx_ref=redeem, counterparty='lender'),
    )
    report = _eth_report(database, principal=True)
    assert report['issues'] == []
    assert [(row['category'], row['amount']) for row in report['journal']] == [
        ('grant', '1.5'), ('principal deposit', '1'), ('principal redemption', '1'),
        ('protocol yield', '0.2'), ('fee', '0.1'), ('transfer', '1.2'),
    ]
    assert len(report['positions']) == 1 and report['positions'][0]['amount'] == '1.6'


def test_principal_is_opt_in_even_for_equal_units(database: DBHandler) -> None:
    _store(
        database,
        _event('deposit', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
               counterparty='lender'),
        _event('deposit', subtype=HistoryEventSubType.RECEIVE_WRAPPED, index=1, asset=A_WETH,
               counterparty='lender'),
        _event('deposit', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT, index=2,
               asset=A_WETH, amount='0.25', counterparty='lender'),
        _event('deposit', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
               index=3, counterparty='other'),
        _event('deposit', subtype=HistoryEventSubType.RECEIVE_WRAPPED, index=4, asset=A_WETH,
               counterparty='other'),
    )
    ordinary, payment, other = list(iter_movements(database, 1, 2))
    assert ordinary.treatment == 'transfer'
    assert ordinary.destination == WALLET._replace(asset=A_WETH.identifier)
    assert ordinary.wrapped_amount is None and ordinary.wrapped_asset == ''
    assert payment.treatment == 'payment' and other.treatment == 'transfer'
    principal, *remaining = list(iter_movements(
        database, 1, 2, principal_protocols=frozenset({'lender'}),
    ))
    assert remaining == [payment, other]
    assert principal.treatment == 'principal_in'
    assert principal.destination == WALLET._replace(protocol='lender')
    assert principal.wrapped_amount == principal.amount == ONE


@pytest.mark.parametrize(('protocol', 'account', 'location', 'at', 'asset'), [
    ('other', TEST_ADDR1, LOCATION_ETHEREUM, 1000, A_WETH),
    (None, TEST_ADDR1, LOCATION_ETHEREUM, 1000, A_WETH),
    ('lender', TEST_ADDR2, LOCATION_ETHEREUM, 1000, A_WETH),
    ('lender', TEST_ADDR1, LOCATION_ARBITRUM_ONE, 1000, A_WETH),
    ('lender', TEST_ADDR1, LOCATION_ETHEREUM, 1001, A_WETH),
    ('lender', TEST_ADDR1, LOCATION_ETHEREUM, 1000, A_ETH),
])
def test_malformed_principal_must_not_fall_back_to_an_equal_unit_transfer(
        database: DBHandler,
        protocol: str | None,
        account: ChecksumEvmAddress,
        location: LocationIdentifier,
        at: int,
        asset: Asset,
) -> None:
    _store(
        database,
        _event('deposit', HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
               counterparty='lender'),
        _event('deposit', subtype=HistoryEventSubType.RECEIVE_WRAPPED, index=1, asset=asset,
               location=location, location_label=account, at=at, counterparty=protocol),
    )
    legs = list(iter_movements(database, 1, 2, principal_protocols=frozenset({'lender'})))
    assert len(legs) == 2
    assert all(leg.problem and leg.treatment == 'review' and leg.matched_ref == '' for leg in legs)


def test_incomplete_or_ambiguous_lending_redemptions_stay_blocked(database: DBHandler) -> None:
    _store(
        database,
        _event('ignored', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
               asset=A_BTC, counterparty='lender'),
        _event('ignored', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
               index=1, counterparty='lender'),
        _event('missing', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
               asset=A_WETH, counterparty='lender'),
        _event('protocol', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
               asset=A_WETH),
        _event('protocol', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
               index=1, counterparty='lender'),
        _event('unknown', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
               asset=A_WETH, counterparty='lender', location_label=None),
        _event('unknown', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
               index=1, counterparty='lender', location_label=None),
        _event('wrong', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
               asset=A_WETH, counterparty='lender'),
        _event('wrong', subtype=HistoryEventSubType.RETURN_WRAPPED,
               index=1, counterparty='lender'),
        _event('zero', HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED,
               asset=A_WETH, amount='0', counterparty='lender'),
        _event('zero', HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED,
               index=1, counterparty='lender'),
    )
    with database.user_write() as cursor:
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_BTC)

    legs = list(iter_movements(database, 1, 2, principal_protocols=frozenset({'lender'})))
    assert [leg.group for leg in legs] == [
        'ignored', 'missing', 'protocol', 'protocol', 'unknown', 'unknown',
        'wrong', 'wrong', 'zero',
    ]
    assert all(
        leg.problem and leg.treatment == 'review' and leg.wrapped_amount is None for leg in legs
    )


def test_multiple_swaps_in_one_group_and_separate_fees(database: DBHandler) -> None:
    _store(
        database,
        _event('tx', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, index=8, at=1500),
        _event('tx', HistoryEventType.TRADE, HistoryEventSubType.SPEND, index=7,
               asset=A_BTC, at=1500),
        _event('tx', HistoryEventType.TRADE, HistoryEventSubType.FEE, index=6, amount='0.1'),
        _event('tx', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, index=5, asset=A_BTC),
        _event('tx', HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, index=4),
        _event('tx', HistoryEventType.TRADE, HistoryEventSubType.SPEND, index=3),
        _event('tx', HistoryEventType.TRADE, index=2),
        _event('tx', HistoryEventType.SPEND, HistoryEventSubType.FEE, amount='0.001'),
    )
    gas, first, receipt, fee, second, final = list(iter_movements(database, 1, 2))
    assert len({gas.ref, first.ref, receipt.ref, fee.ref, second.ref, final.ref}) == 6
    assert gas.treatment == fee.treatment == 'expense'
    assert gas.pair == fee.pair == ''
    assert gas.amount == FVal('0.001') and fee.amount == FVal('0.1')
    assert first.treatment == second.treatment == 'swap_out'
    assert receipt.treatment == final.treatment == 'swap_in'
    assert first.pair == receipt.pair == first.ref
    assert second.pair == final.pair == second.ref
    assert first.source == final.destination == WALLET
    assert receipt.destination == second.source == WALLET._replace(asset=A_BTC.identifier)
    assert all(not leg.problem for leg in (gas, first, receipt, fee, second, final))


@pytest.mark.parametrize(('event_type', 'delay_ms'), [
    (HistoryEventType.TRADE, 45 * 86400 * 1000),
    (HistoryEventType.MULTI_TRADE, 1),
])
def test_trade_legs_must_have_the_same_native_timestamp(
        database: DBHandler,
        event_type: HistoryEventType,
        delay_ms: int,
) -> None:
    _, spend, receive = _store(
        database,
        _event('grant', subtype=HistoryEventSubType.GRANT),
        _event('trade', event_type, HistoryEventSubType.SPEND, tx_ref=(tx := make_evm_tx_hash())),
        _event('trade', event_type, HistoryEventSubType.RECEIVE, index=1, asset=A_EUR,
               tx_ref=tx, at=1000 + delay_ms),
    )
    report = _eth_report(database)
    assert {
        issue['ref'] for issue in report['issues']
        if issue['blocking'] and 'timestamp' in issue['message']
    } == {f'trade:0:{spend}', f'trade:1:{receive}'}
    assert [row['treatment'] for row in report['journal']] == ['income', 'review', 'review']


def test_incomplete_or_ignored_legs_cannot_form_a_trade(database: DBHandler) -> None:
    _store(
        database,
        _event('a', HistoryEventType.TRADE, HistoryEventSubType.SPEND),
        _event('a', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, index=1, asset=A_BTC),
        _event('a', HistoryEventType.TRADE, HistoryEventSubType.SPEND, index=2, asset=A_BTC),
        _event('a', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, index=3, asset=A_EUR),
        _event('b', HistoryEventType.TRADE, HistoryEventSubType.SPEND),
        _event('c', HistoryEventType.TRADE, HistoryEventSubType.RECEIVE),
        _event('d', HistoryEventType.MULTI_TRADE, HistoryEventSubType.SPEND),
        _event('d', HistoryEventType.MULTI_TRADE, HistoryEventSubType.RECEIVE, index=1),
        _event('d', HistoryEventType.MULTI_TRADE, HistoryEventSubType.RECEIVE, index=2),
        _event('d', HistoryEventType.MULTI_TRADE, HistoryEventSubType.RECEIVE, index=3),
        _event('e', amount='-2'),
    )
    with database.user_write() as cursor:
        database.add_to_ignored_assets(write_cursor=cursor, asset=A_BTC)

    legs = list(iter_movements(database, 0, 2))
    assert [leg.group for leg in legs] == ['a', 'a', 'b', 'c', 'd', 'd', 'd', 'd', 'e']
    assert all(leg.problem and leg.pair == '' for leg in legs)
    assert legs[-1].amount == FVal(2)
    assert 'negative amount' in legs[-1].problem


def test_bridge_and_implied_fee(database: DBHandler) -> None:
    source, target = _store(
        database,
        _event('out', HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE),
        _event('in', HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE,
               location=LOCATION_ARBITRUM_ONE, at=2000, amount='0.99'),
    )
    _link(database, HistoryEventLinkType.BRIDGE_MATCH, source, target)
    transfer, fee, arrival = list(iter_movements(database, 1, 3))
    assert transfer.ref == f'out:0:{source}'
    assert transfer.matched_ref == f'in:0:{target}'
    assert transfer.source == fee.source == WALLET
    assert transfer.destination == arrival.source
    assert arrival.source is not None
    assert arrival.source.location == ASSET_MOVEMENT_TRANSIT_LOCATION
    assert arrival.destination == WALLET._replace(location=LOCATION_ARBITRUM_ONE)
    assert arrival.matched_ref == transfer.ref and arrival.ref == transfer.matched_ref
    assert arrival.timestamp == 2 and transfer.timestamp == fee.timestamp == 1
    assert arrival.amount == transfer.amount and arrival.treatment == 'transfer'
    assert transfer.treatment == 'transfer' and transfer.amount == FVal('0.99')
    assert fee.ref == f'{transfer.ref}:fee'
    assert fee.treatment == 'expense' and fee.amount == FVal('0.01')
    assert not transfer.problem and not fee.problem and not arrival.problem
    assert list(iter_movements(database, 1, 2)) == [replace(transfer, boundary_transfer=True), fee]
    assert list(iter_movements(database, 2, 3)) == [replace(arrival, boundary_transfer=True)]


@pytest.mark.parametrize('confirmed', [False, True])
def test_bridge_different_native_assets(database: DBHandler, confirmed: bool) -> None:
    """A cross-asset difference needs explicit fee evidence from the bridge match."""
    send = _event('out', HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE)
    if confirmed:
        send.extra_data = {'matched_bridge': {'fee_amount': '0.01'}}
    source, target = _store(
        database,
        send,
        _event('in', HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE,
               location=LOCATION_ARBITRUM_ONE, asset=A_WETH, amount='0.99'),
    )
    _link(database, HistoryEventLinkType.BRIDGE_MATCH, source, target)
    first, second = list(iter_movements(database, 1, 2))
    if confirmed:
        assert first.treatment == 'transfer' and first.matched_ref == f'in:0:{target}'
        assert first.destination == WALLET._replace(
            asset=A_WETH.identifier, location=LOCATION_ARBITRUM_ONE,
        )
        assert second.category == 'fee' and second.amount == FVal('0.01')
    else:
        assert first.treatment == second.treatment == 'review'
        assert first.problem == second.problem
        assert 'amounts differ' in first.problem


def test_ambiguous_exchange_matches_cannot_consume_a_partial_set(database: DBHandler) -> None:
    deposit, first, second = _store(
        database,
        AssetMovement(
            group_identifier='deposit', location=LOCATION_KRAKEN,
            timestamp=TimestampMS(1500), asset=A_ETH, amount=FVal(2),
            event_subtype=HistoryEventSubType.RECEIVE,
        ),
        _event('first', HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.SPEND),
        _event('second', HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.SPEND),
    )
    for source in (first, second):
        _link(database, HistoryEventLinkType.ASSET_MOVEMENT_MATCH, deposit, source)
    with database.user_write() as cursor:
        database.add_to_ignored_action_ids(write_cursor=cursor, identifiers=['second'])

    sent, arrived = list(iter_movements(database, 1, 2))
    assert sent.treatment == arrived.treatment == 'review'
    assert sent.problem and arrived.problem
    assert sent.destination is arrived.source is None


@pytest.mark.parametrize('delay', [0, 100])
def test_transfer_cannot_fund_spending_before_receipt(database: DBHandler, delay: int) -> None:
    """Keep millisecond and group order, including a bridge fee at departure."""
    _, source, target, _ = _store(
        database,
        _event('grant', subtype=HistoryEventSubType.GRANT, at=1000),
        _event('a-send', HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE, at=1100),
        _event('c-arrival', HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE,
               location=LOCATION_ARBITRUM_ONE, at=1100 + 2 * delay, amount='0.99'),
        _event('b-early', HistoryEventType.SPEND, HistoryEventSubType.PAYMENT,
               location=LOCATION_ARBITRUM_ONE, at=1100 + delay, amount='0.99'),
    )
    _link(database, HistoryEventLinkType.BRIDGE_MATCH, source, target)
    report = _eth_report(database)
    assert [(row['group'], row['amount']) for row in report['journal']] == [
        ('grant', '1'), ('a-send', '0.99'), ('a-send', '0.01'),
        ('b-early', '0.99'), ('c-arrival', '0.99'),
    ]
    assert report['journal'][2]['category'] == 'fee'
    issue, = report['issues']
    assert 'Negative ETH position' in issue['message']
    assert issue['ref'] == report['journal'][3]['ref'] and issue['blocking']


def test_reversed_match_is_blocking(database: DBHandler) -> None:
    source, target = _store(
        database,
        _event('send', HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE, at=1100),
        _event('arrival', HistoryEventType.WITHDRAWAL, HistoryEventSubType.BRIDGE,
               location=LOCATION_ARBITRUM_ONE, at=1000),
    )
    _link(database, HistoryEventLinkType.BRIDGE_MATCH, source, target)
    arrival, sent = list(iter_movements(database, 1, 2))
    assert 'before' in arrival.problem
    assert arrival.group == 'arrival' and sent.group == 'send'
    assert arrival.source == sent.destination


@pytest.mark.parametrize('received_at', [3000, 3500])
def test_exchange_deposit_trade_and_withdrawal(database: DBHandler, received_at: int) -> None:
    deposit, send, withdrawal, receipt, *_ = _store(
        database,
        AssetMovement(
            group_identifier='deposit', location=LOCATION_KRAKEN, location_label='Desk',
            timestamp=TimestampMS(1500), asset=A_ETH, amount=ONE,
            event_subtype=HistoryEventSubType.RECEIVE,
        ),
        _event('send', HistoryEventType.EXCHANGE_TRANSFER, HistoryEventSubType.SPEND),
        AssetMovement(
            group_identifier='withdrawal', location=LOCATION_KRAKEN,
            timestamp=TimestampMS(3000), asset=A_BTC, amount=ONE,
            event_subtype=HistoryEventSubType.SPEND,
        ),
        AssetMovement(
            group_identifier='withdrawal-receipt', location=LOCATION_COINBASE,
            timestamp=TimestampMS(received_at), asset=A_BTC, amount=ONE,
            event_subtype=HistoryEventSubType.RECEIVE,
        ),
        AssetMovement(
            group_identifier='withdrawal', location=LOCATION_KRAKEN,
            timestamp=TimestampMS(3000), asset=A_BTC, amount=FVal('0.01'),
            event_subtype=HistoryEventSubType.FEE,
        ),
        SwapEvent(
            group_identifier='trade', location=LOCATION_KRAKEN,
            timestamp=TimestampMS(2000), asset=A_ETH, amount=ONE,
            event_subtype=HistoryEventSubType.SPEND,
        ),
        SwapEvent(
            group_identifier='trade', location=LOCATION_KRAKEN,
            timestamp=TimestampMS(2000), asset=A_BTC, amount=FVal('1.01'),
            event_subtype=HistoryEventSubType.RECEIVE,
        ),
        HistoryEvent(
            group_identifier='staking', location=LOCATION_KRAKEN,
            sequence_index=0, timestamp=TimestampMS(1900), asset=A_ETH, amount=ONE,
            event_type=HistoryEventType.STAKING, event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
        ),
    )
    for left, right in ((deposit, send), (withdrawal, receipt), (receipt, withdrawal)):
        _link(database, HistoryEventLinkType.ASSET_MOVEMENT_MATCH, left, right)

    sent, arrived, spent, bought, withdrawn, fee, received = list(iter_movements(database, 1, 4))
    assert sent.source == WALLET
    assert sent.destination == arrived.source and withdrawn.destination == received.source
    assert sent.destination != withdrawn.destination
    assert withdrawn.ref == received.matched_ref and withdrawn.matched_ref == received.ref
    assert arrived.destination == spent.source == Bucket(LOCATION_KRAKEN, 'Desk', None, 'ETH')
    assert bought.destination == withdrawn.source == fee.source == Bucket(
        LOCATION_KRAKEN, 'Desk', None, 'BTC',
    )
    assert received.destination == Bucket(LOCATION_COINBASE, None, None, 'BTC')
    assert sent.treatment == withdrawn.treatment == 'transfer'
    assert spent.pair == bought.pair == spent.ref
    assert fee.amount == FVal('0.01') and fee.treatment == 'expense'
    assert all(not leg.problem for leg in (sent, arrived, spent, bought, withdrawn, fee, received))


def test_unreadable_history_prevents_partial_close(database: DBHandler) -> None:
    _store(database, _event('valid'), _event('invalid'))
    with database.user_write() as cursor:
        cursor.execute("UPDATE history_events SET amount='bad' WHERE group_identifier='invalid'")

    with pytest.raises(InputError, match='Could not read every history event'):
        list(iter_movements(database, 0, 2))


def test_annual_replay_uses_the_entire_period(database: DBHandler) -> None:
    """A history page would hide the first receipt and silently change the inventory."""
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_events(write_cursor=cursor, history=[
            HistoryEvent(
                group_identifier=f'grant-{i}',
                location=LOCATION_KRAKEN,
                sequence_index=0,
                timestamp=TimestampMS(i),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.GRANT,
                asset=A_EUR,
                amount=ONE,
            ) for i in range(FREE_HISTORY_EVENTS_LIMIT + 1)
        ])

    report = calculate(database=database, inputs={'year': 1970}, previous=None)
    assert report['issues'] == []
    assert len(report['journal']) == FREE_HISTORY_EVENTS_LIMIT + 1
    assert report['journal'][0]['group'] == 'grant-0'
    assert report['total_pnl'] == report['positions'][0]['amount'] == str(
        FREE_HISTORY_EVENTS_LIMIT + 1,
    )


def test_validator_principal_and_rewards(database: DBHandler) -> None:
    add_eth2_validators(database, validator_indices=[1], withdrawal_address=TEST_ADDR2)
    add_eth2_validators(
        database, validator_indices=[2], withdrawal_address=TEST_ADDR2, add_account=False,
        validator_type=ValidatorType.ACCUMULATING,
    )
    add_eth2_validators(
        database, validator_indices=[3], withdrawal_address=TEST_ADDR2, add_account=False,
        ownership_proportion=FVal('0.5'),
    )

    def withdrawal(at: int, index: int, amount: str, is_exit: bool = False) -> EthWithdrawalEvent:
        return EthWithdrawalEvent(
            group_identifier=f'withdrawal-{at}',
            validator_index=index,
            timestamp=TimestampMS(at),
            amount=FVal(amount),
            withdrawal_address=TEST_ADDR2,
            is_exit=is_exit,
        )

    _store(
        database,
        EthDepositEvent(
            tx_ref=make_evm_tx_hash(),
            validator_index=1,
            sequence_index=0,
            timestamp=TimestampMS(1000),
            amount=FVal(32),
            depositor=TEST_ADDR1,
        ),
        withdrawal(1100, 1, '0.1'),
        withdrawal(1200, 1, '32.25', is_exit=True),
        withdrawal(1300, 2, '0.2'),
        withdrawal(1400, 3, '0.2'),
        withdrawal(1500, 4, '0.2'),
        withdrawal(1600, 1, '31', is_exit=True),
        withdrawal(1700, 1, '32'),
        _event('generic', HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET, at=1800),
    )
    deposit, reward, principal, excess, *uncertain = list(iter_movements(database, 1, 2))
    assert deposit.source == WALLET
    assert deposit.destination == principal.source == validator_eth2_bucket(1)
    assert deposit.treatment == principal.treatment == 'transfer'
    assert deposit.amount == principal.amount == FVal(32)
    assert reward.destination == principal.destination == excess.destination == WALLET._replace(
        location_label=TEST_ADDR2,
    )
    assert reward.treatment == excess.treatment == 'income'
    assert reward.source is excess.source is None
    assert reward.amount == FVal('0.1') and excess.amount == FVal('0.25')
    assert excess.ref == f'{principal.ref}:reward'
    assert len(uncertain) == 6 and all(leg.treatment == 'review' for leg in uncertain)
    assert 'principal' in uncertain[0].category
    assert 'ownership' in uncertain[1].category
    assert 'unknown validator' in uncertain[2].category
    assert 'shortfall' in uncertain[3].category
    assert 'exit flag' in uncertain[4].category
