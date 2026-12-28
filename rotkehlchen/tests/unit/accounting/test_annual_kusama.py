from contextvars import Context
from dataclasses import replace
from itertools import permutations
from typing import TYPE_CHECKING, Any, Final

import pytest

from rotkehlchen.accounting.annual.engine import calculate
from rotkehlchen.accounting.annual.kusama import (
    check_kusama_duplicates,
    kusama_movements,
    preview_kusama,
)
from rotkehlchen.accounting.annual.types import Movement
from rotkehlchen.chain.substrate.ss58 import ss58_encode
from rotkehlchen.concurrency import CancellationToken, TaskCancelledError, run_cancellable
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_KSM
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_KUSAMA
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = ANNUAL_CLOSE_MARKS

_START: Final = 1704067200
_END: Final = 1735689600
_DATE: Final = '2024-01-01 00:00:00'
_RAW: Final = 'ab' * 32
_ADDRESS: Final = ss58_encode(bytes.fromhex(_RAW), 2)
_OTHER: Final = ss58_encode(b'\x01' * 32, 2)
_WALLET: Final = Bucket(LOCATION_KUSAMA, _ADDRESS, None, 'KSM')
_STAKING: Final = 'Event Index,Era,Date,Block,Extrinsic Index,Value,Action,Stash,Status,Memo\r\n'
_EXTRINSICS: Final = 'Extrinsic ID,Date,Block,Extrinsic Hash,Result,Action,Fee,Earned\n'
_TRANSFERS: Final = 'Extrinsic ID,Extrinsic Hash,Date,From,To,Amount,Fee\n'
_HASH: Final = '0x' + 'aa' * 32
_HASH2: Final = '0x' + 'bb' * 32
_HASH3: Final = '0x' + 'cc' * 32
_MARKER: Final = 'fictional-memo-should-stay-local'


def _reward(
        event: str = '7-2',
        *,
        date: str = _DATE,
        stash: str = _ADDRESS,
        amount: str = '1',
        action: str = 'Staking(Rewarded)',
        index: str = '7-1',
        block: str = '7',
        status: str = 'Claimed',
) -> str:
    return (
        f'{event},5,{date},{block},{index},{amount},{action},{stash},{status},'
        f'"{_MARKER}, note"\r\n'
    )


def _entry(
        *,
        reference: str = '7-1?event=7-2',
        kind: str = 'reward',
        amount: str = '1',
        network: str = 'relay',
        timestamp: int = _START,
        index: str = '9-1',
) -> dict[str, Any]:
    return {
        'network': network, 'kind': kind, 'address': _ADDRESS, 'reference': reference,
        'timestamp': timestamp, 'amount': amount,
        **({'extrinsic_index': index} if kind != 'reward' else {}),
    }


def test_staking_overlaps_networks_and_utc_boundaries() -> None:
    files = [
        {'kind': 'relay', 'csv': '\ufeff' + _STAKING + (
            _reward('7-10', amount='0.000000000001') +
            _reward('8-3', date='2024-12-31 23:59:59', block='8', index='8-1') +
            _reward(stash='0x' + _RAW.upper(), amount='1.000 KSM') +
            _reward(date='2023-12-31 23:59:59') +
            _reward(date='2025-01-01 00:00:00') +
            _reward(date='Unclaimed', event='-') +
            _reward(date='', status='Unclaimed') +
            _reward(action='Staking(Bonded)')
        )},
        {'kind': 'asset_hub', 'csv': _STAKING + _reward(stash=_RAW, action='sTaKing(REWARD)')},
        {'kind': 'relay', 'csv': _STAKING + _reward(action='staking(REWARDED)')},
    ]
    preview = preview_kusama(files, _START, _END)
    assert preview == preview_kusama(files[::-1], _START, _END)
    assert preview == {
        'kusama': [
            _entry(network='asset_hub'), _entry(),
            _entry(reference='7-1?event=7-10', amount='0.000000000001'),
            _entry(reference='8-1?event=8-3', timestamp=_END - 1),
        ],
        'skipped': 3, 'unclaimed': 2, 'duplicates': 1,
    }
    assert _MARKER not in str(preview)
    legs = kusama_movements(preview['kusama'][::-1], _START, _END)
    assert [leg.ref for leg in legs] == [
        f'kusama:{row["network"]}:reward:{row["reference"]}' for row in preview['kusama']
    ]
    assert legs[1] == Movement(
        ref='kusama:relay:reward:7-1?event=7-2',
        group='ksm7-1?event=7-2',
        timestamp=_START,
        amount=ONE,
        source=None,
        destination=_WALLET,
        category='staking reward',
        treatment='income',
    )
    assert legs[2].amount == FVal('0.000000000001')
    assert all(leg.manual_price is None for leg in legs)


def test_activity_reconciles_source_fees_and_keeps_non_rewards_for_review() -> None:
    extrinsic = f'9-1,{_DATE},9,{_HASH},Success,transfer,0.0100,0\n'
    transfer = f'9-1,{_HASH.upper()},{_DATE},0x{_RAW},{_OTHER},2.5000,0.01\n'
    files = [
        {'kind': 'transfers', 'csv': _TRANSFERS + transfer * 2 +
            f'9-2,{_HASH2},{_DATE},{_OTHER},{_ADDRESS},10,0.8\n'},
        {'kind': 'extrinsics', 'csv': _EXTRINSICS + extrinsic * 2 +
            f'9-2,{_DATE},9,{_HASH2},Success,transfer,0.8,0\n'
            f'9-3,{_DATE},9,{_HASH3},Success,claim,0.02,3.55\n'},
    ]
    preview = preview_kusama(files, _START, _END, _RAW)
    assert preview == preview_kusama(files[::-1], _START, _END, _ADDRESS)
    assert preview == {
        'kusama': [
            _entry(kind='send', reference=_HASH, amount='2.5'),
            _entry(kind='fee', reference=_HASH, amount='0.01'),
            _entry(kind='receipt', reference=_HASH2, amount='10', index='9-2'),
            _entry(kind='grant', reference=_HASH3, amount='3.55', index='9-3'),
            _entry(kind='fee', reference=_HASH3, amount='0.02', index='9-3'),
        ],
        'senders': [{'reference': _HASH2, 'address': _OTHER}],
        'skipped': 0, 'unclaimed': 0, 'duplicates': 2,
    }
    legs = kusama_movements(preview['kusama'][::-1], _START, _END)
    assert [(leg.category, leg.treatment, leg.source, leg.destination) for leg in legs] == [
        ('send', 'review', _WALLET, None),
        ('fee', 'expense', _WALLET, None),
        ('receipt', 'review', None, _WALLET),
        ('grant', 'review', None, _WALLET),
        ('fee', 'expense', _WALLET, None),
    ]
    assert len({leg.ref for leg in legs}) == 5
    assert legs[0].group == legs[1].group == f'ksm{_HASH}'
    assert legs[1].ref == f'kusama:relay:fee:{_HASH}'
    assert all(leg.manual_price is None and not leg.problem for leg in legs)


def test_receipt_senders_follow_preview_order_and_stay_out_of_journal(database: DBHandler) -> None:
    sender = ss58_encode(bytes.fromhex(raw_sender := 'cd' * 32), 2)
    files = [
        {'kind': 'transfers', 'csv': _TRANSFERS.rstrip() + ',Memo\n' +
            f'9-10,{_HASH},{_DATE},{_OTHER},{_ADDRESS},2,0,{_MARKER}\n'
            f'9-2,{_HASH2.upper()},{_DATE},0x{raw_sender},{_RAW},1,0,{_MARKER}\n'
            f'9-2,{_HASH2},{_DATE},{sender},{_ADDRESS},1,0,{_MARKER}\n'
            f'9-3,{_HASH3},{_DATE},{"ef" * 32},{_ADDRESS},4,0.1,{_MARKER}\n'},
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'9-3,{_DATE},9,{_HASH3},Failed,transfer,0.1,0\n'},
    ]
    preview = preview_kusama(files, _START, _END, _ADDRESS)
    assert preview == preview_kusama(files[::-1], _START, _END, _RAW)
    assert preview == {
        'kusama': [
            _entry(kind='receipt', reference=_HASH2, index='9-2'),
            _entry(kind='receipt', reference=_HASH, index='9-10', amount='2'),
        ],
        'senders': [
            {'reference': _HASH2, 'address': sender},
            {'reference': _HASH, 'address': _OTHER},
        ],
        'skipped': 1, 'unclaimed': 0, 'duplicates': 1,
    }

    report = calculate(database, {
        'year': 2024,
        'kusama': preview['kusama'],
        'prices': [
            {'asset': 'KSM', 'timestamp': ts, 'price': '5', 'reason': 'Synthetic quote'}
            for ts in (_START, _END)
        ],
    }, None)
    assert [row['ref'] for row in report['journal']] == [
        f'kusama:relay:receipt:{_HASH2}', f'kusama:relay:receipt:{_HASH}',
    ]
    assert all(value not in str(report) for value in (sender, _OTHER, raw_sender, _MARKER))


@pytest.mark.parametrize('metadata', [
    {'sender': _OTHER}, {'sender_address': _OTHER},
    {'senders': [{'reference': _HASH, 'address': _OTHER}]},
])
def test_confirmed_receipts_reject_preview_metadata(metadata: dict[str, Any]) -> None:
    with pytest.raises(InputError, match='Invalid or out-of-period Kusama entry') as error:
        kusama_movements([_entry(kind='receipt', reference=_HASH) | metadata], _START, _END)
    assert _OTHER not in str(error.value)


def test_failed_extrinsics_self_transfers_and_unrelated_activity() -> None:
    result = preview_kusama([
        {'kind': 'transfers', 'csv': _TRANSFERS +
            f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},100,0.2\n'
            f'9-2,{_HASH2},{_DATE},{_ADDRESS},{_RAW},20,0.3\n'
            f'9-3,{_HASH3},{_DATE},{_OTHER},{_OTHER},10,0.4\n'
            f'1-1,{"dd" * 32},2023-12-31 23:59:59,{_OTHER},{_ADDRESS},1,0\n'},
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'9-1,{_DATE},9,{_HASH},Failed,transfer,0.2,100\n'
            f'1-1,2023-11-15 01:02:03,1,{_HASH3},Success,remove,12,100\n'},
        {'kind': 'relay', 'csv': _STAKING + _reward()},
    ], _START, _END)
    assert result['kusama'] == [
        _entry(),
        _entry(kind='fee', reference=_HASH, amount='0.2'),
        _entry(kind='fee', reference=_HASH2, amount='0.3', index='9-2'),
    ]
    assert result['skipped'] == 3
    assert 'senders' not in result


def test_activity_requires_unambiguous_account() -> None:
    activity = {'kind': 'extrinsics', 'csv': _EXTRINSICS +
                f'9-1,{_DATE},9,{_HASH},Success,claim,-,1\n'}
    stakes = {'kind': 'asset_hub', 'csv': _STAKING + _reward() + _reward('7-4', stash=_OTHER)}
    for files in ([activity], [activity, stakes]):
        with pytest.raises(InputError, match='Specify one Kusama address'):
            preview_kusama(files, _START, _END)

    assert preview_kusama([activity, stakes], _START, _END, _ADDRESS) == {
        'kusama': [_entry(network='asset_hub'), _entry(kind='grant', reference=_HASH)],
        'skipped': 1, 'unclaimed': 0, 'duplicates': 0,
    }


def test_numeric_block_extrinsic_and_event_order_survives_confirmation() -> None:
    files = [
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'7-10,{_DATE},7,{_HASH},Success,claim,0,4\n'
            f'7-3,{_DATE},7,{_HASH2},Success,payout,0.2,0\n'},
        {'kind': 'transfers', 'csv': _TRANSFERS +
            f'7-2,{_HASH3},{_DATE},{_ADDRESS},{_OTHER},2,0.1\n'},
        {'kind': 'relay', 'csv': _STAKING +
            _reward('10-2', index='10-1', block='10') +
            _reward('7-10', index='7-3') + _reward('7-2', index='7-3') +
            _reward('2-2', index='2-1', block='2')},
    ]
    expected = [
        _entry(reference='2-1?event=2-2'),
        _entry(kind='send', reference=_HASH3, index='7-2', amount='2'),
        _entry(kind='fee', reference=_HASH3, index='7-2', amount='0.1'),
        _entry(reference='7-3?event=7-2'),
        _entry(reference='7-3?event=7-10'),
        _entry(kind='fee', reference=_HASH2, index='7-3', amount='0.2'),
        _entry(kind='grant', reference=_HASH, index='7-10', amount='4'),
        _entry(reference='10-1?event=10-2'),
    ]
    for selected in (files, files[::-1]):
        assert preview_kusama(selected, _START, _END)['kusama'] == expected

    assert [leg.ref for leg in kusama_movements(expected[::-1], _START, _END)] == [
        f'kusama:relay:{row["kind"]}:{row["reference"]}' for row in expected
    ]


@pytest.mark.parametrize(('kind', 'data'), [
    ('relay', _STAKING + _reward('7-4', index='7-2')),
    ('transfers', _TRANSFERS + f'7-2,{_HASH},{_DATE},{_OTHER},{_ADDRESS},1,0'),
    ('extrinsics', _EXTRINSICS + f'7-2,{_DATE},7,{_HASH},Success,noop,0,0'),
])
def test_preview_rejects_reordered_extrinsics_even_if_activity_is_empty(
        kind: str,
        data: str,
) -> None:
    files = [
        {'kind': 'relay', 'csv': _STAKING + _reward(date='2024-01-01 00:00:01')},
        {'kind': kind, 'csv': data},
    ]
    for selected in (files, files[::-1]):
        with pytest.raises(InputError, match=r'Conflicting Kusama.*block') as error:
            preview_kusama(selected, _START, _END)
        assert _HASH not in str(error.value)


@pytest.mark.parametrize('entries', [
    [_entry(timestamp=_START + 1), _entry(reference='7-2?event=7-4')],
    [_entry(timestamp=_START + 1), _entry(kind='send', reference=_HASH, index='7-2')],
    [_entry(network='asset_hub', timestamp=_START + 1),
     _entry(network='asset_hub', reference='7-2?event=7-4')],
    [_entry(kind='receipt', reference=_HASH, timestamp=_START + 1),
     _entry(kind='send', reference=_HASH2, index='9-2')],
])
def test_confirmed_block_cannot_have_multiple_timestamps(entries: list[dict[str, Any]]) -> None:
    for selected in (entries, entries[::-1]):
        with pytest.raises(InputError, match=r'Conflicting Kusama.*block'):
            kusama_movements(selected, _START, _END)


@pytest.mark.parametrize('network', ['relay', 'asset_hub'])
def test_block_time_cannot_decrease_after_block_zero(network: str) -> None:
    rows = [
        _reward('0-0', index='0-0', block='0', date='2024-01-01 00:00:01'),
        _reward(),
    ]
    entries = [
        _entry(network=network, reference='0-0?event=0-0', timestamp=_START + 1),
        _entry(network=network),
    ]
    for selected in (rows, rows[::-1]):
        with pytest.raises(InputError, match='Conflicting Kusama block timestamps'):
            preview_kusama([{'kind': network, 'csv': _STAKING + ''.join(selected)}], _START, _END)
    for confirmed in (entries, entries[::-1]):
        with pytest.raises(InputError, match='Conflicting Kusama block timestamps'):
            kusama_movements(confirmed, _START, _END)


@pytest.mark.parametrize(('kind', 'data'), [
    ('extrinsics', _EXTRINSICS + f'10-1,{_DATE},10,{_HASH},Success,noop,0,0'),
    ('transfers', _TRANSFERS + f'10-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,0'),
])
def test_preview_rejects_reversed_block_times_across_sources(kind: str, data: str) -> None:
    files = [
        {'kind': 'relay', 'csv': _STAKING +
            _reward('2-2', index='2-1', block='2', date='2024-01-01 00:00:01')},
        {'kind': 'asset_hub', 'csv': _STAKING + _reward()},
        {'kind': kind, 'csv': data},
    ]
    for selected in permutations(files):
        with pytest.raises(InputError, match='Conflicting Kusama block timestamps') as error:
            preview_kusama(list(selected), _START, _END)
        assert _HASH not in str(error.value)


def test_confirmed_block_times_cannot_reverse_between_two_valid_endpoints() -> None:
    entries = [
        _entry(kind='receipt', reference=_HASH, index='1-1'),
        _entry(kind='fee', reference=_HASH2, index='2-1', timestamp=_START + 2),
        _entry(reference='10-1?event=10-2', timestamp=_START + 1),
        _entry(kind='send', reference=_HASH3, index='11-1', timestamp=_START + 3),
    ]
    for selected in permutations(entries):
        with pytest.raises(InputError, match='Conflicting Kusama block timestamps'):
            kusama_movements(list(selected), _START, _END)


def test_block_times_allow_ties_and_independent_networks_in_any_order() -> None:
    files = [
        {'kind': 'relay', 'csv': _STAKING +
            _reward('2-2', index='2-1', block='2', date='2024-01-01 00:00:01')},
        {'kind': 'asset_hub', 'csv': _STAKING + _reward()},
        {'kind': 'transfers', 'csv': _TRANSFERS +
            f'10-1,{_HASH},2024-01-01 00:00:01,{_ADDRESS},{_OTHER},1,0\n'
            f'11-1,{_HASH2},2024-01-01 00:00:02,{_ADDRESS},{_OTHER},1,0\n'},
    ]
    expected = [
        _entry(network='asset_hub'),
        _entry(reference='2-1?event=2-2', timestamp=_START + 1),
        _entry(kind='send', reference=_HASH, index='10-1', timestamp=_START + 1),
        _entry(kind='send', reference=_HASH2, index='11-1', timestamp=_START + 2),
    ]
    for selected in permutations(files):
        assert preview_kusama(list(selected), _START, _END)['kusama'] == expected
    for confirmed in permutations(expected):
        assert [leg.ref for leg in kusama_movements(list(confirmed), _START, _END)] == [
            f'kusama:{row["network"]}:{row["kind"]}:{row["reference"]}' for row in expected
        ]


def test_block_timestamp_is_local_to_each_network() -> None:
    result = preview_kusama([
        {'kind': 'asset_hub', 'csv': _STAKING + _reward(date='2024-01-01 00:00:01')},
        {'kind': 'relay', 'csv': _STAKING + _reward()},
    ], _START, _END)
    assert result['kusama'] == [_entry(), _entry(network='asset_hub', timestamp=_START + 1)]
    assert [leg.timestamp for leg in kusama_movements(result['kusama'], _START, _END)] == [
        _START, _START + 1,
    ]


def test_unrelated_transfer_excludes_extrinsic_earnings_and_fee() -> None:
    files = [
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'9-1,{_DATE},9,{_HASH},Success,transfer,1,2\n'},
        {'kind': 'transfers', 'csv': _TRANSFERS +
            f'9-1,{_HASH},{_DATE},{_OTHER},{"cd" * 32},2,1\n'},
    ]
    for selected in (files, files[::-1]):
        assert preview_kusama(selected, _START, _END, _ADDRESS) == {
            'kusama': [], 'skipped': 1, 'duplicates': 0, 'unclaimed': 0,
        }


def test_relay_earned_reconciles_exact_total_of_distinct_rewards_only() -> None:
    files = [
        {'kind': 'relay', 'csv': _STAKING + _reward('7-3', amount='2') + _reward() +
            _reward('07-02', index='07-01', block='007')},
        {'kind': 'asset_hub', 'csv': _STAKING + _reward(amount='4')},
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'07-01,{_DATE},7,{_HASH},Success,payout,0.1,3\n'
            f'7-1,{_DATE},07,{_HASH},Success,payout,0.1,3\n'},
    ]
    for selected in (files, files[::-1]):
        preview = preview_kusama(selected, _START, _END)
        assert preview == {
            'kusama': [
                _entry(network='asset_hub', amount='4'), _entry(),
                _entry(reference='7-1?event=7-3', amount='2'),
                _entry(kind='fee', reference=_HASH, index='7-1', amount='0.1'),
            ],
            'skipped': 0, 'duplicates': 2, 'unclaimed': 0,
        }
        assert [leg.treatment for leg in kusama_movements(preview['kusama'], _START, _END)] == [
            'income', 'income', 'income', 'expense',
        ]


@pytest.mark.parametrize(('date', 'result', 'earned', 'second'), [
    (_DATE, 'Success', '1', '2'), (_DATE, 'Success', '4', '2'), (_DATE, 'Failed', '0', '2'),
    (_DATE, 'Success', '1', '1e-100'), ('2024-01-01 00:00:01', 'Success', '0', '2'),
])
def test_relay_payout_conflicts_even_without_fee(
        date: str,
        result: str,
        earned: str,
        second: str,
) -> None:
    files = [
        {'kind': 'relay', 'csv': _STAKING + _reward() + _reward('7-3', amount=second)},
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'7-1,{date},7,{_HASH},{result},payout,0,{earned}\n'},
    ]
    for selected in (files, files[::-1]):
        with pytest.raises(InputError, match='Conflicting') as error:
            preview_kusama(selected, _START, _END)
        assert _HASH not in str(error.value)


def test_matching_earned_only_payout_adds_no_grant_and_ignores_asset_hub() -> None:
    extrinsics = {'kind': 'extrinsics', 'csv': _EXTRINSICS +
                  f'7-1,{_DATE},7,{_HASH},Success,payout,0,3\n'}
    stakes = _STAKING + _reward() + _reward('7-3', amount='2')
    for network in ('relay', 'asset_hub'):
        expected = [_entry(network=network), _entry(
            network=network, reference='7-1?event=7-3', amount='2',
        )]
        if network == 'asset_hub':
            expected.append(_entry(kind='grant', reference=_HASH, index='7-1', amount='3'))
        assert preview_kusama(
            [extrinsics, {'kind': network, 'csv': stakes}], _START, _END,
        ) == {'kusama': expected, 'skipped': 0, 'unclaimed': 0, 'duplicates': 0}
        assert [leg.amount for leg in kusama_movements(expected, _START, _END)] == [
            FVal(row['amount']) for row in expected
        ]


@pytest.mark.parametrize(('kind', 'data', 'message'), [
    (_MARKER, _STAKING, 'file type'),
    ('relay', _STAKING.replace('Stash', _MARKER), 'Missing columns'),
    ('relay', _STAKING.replace('Memo', 'Stash') + _reward(), 'Duplicate columns'),
    ('relay', _STAKING + _MARKER, 'field count'),
    ('relay', _STAKING + '"' + _MARKER, 'Invalid Kusama CSV'),
    ('relay', _STAKING + _reward(date=_MARKER), 'UTC date'),
    ('relay', _STAKING + _reward(date='2024-02-30 00:00:00'), 'UTC date'),
    ('relay', _STAKING + _reward(date='2024-1-01 01:02:03'), 'UTC date'),
    ('relay', _STAKING + _reward(date='2024-01-01T01:02:03Z'), 'UTC date'),
    ('asset_hub', _STAKING + _reward(stash=ss58_encode(bytes.fromhex(_RAW), 0)), 'SS58'),
    ('relay', _STAKING + _reward(stash='0x' + _RAW[:-1]), 'SS58'),
    ('relay', _STAKING + _reward(stash=_MARKER), 'SS58'),
    ('relay', _STAKING + _reward(event='42'), 'staking index'),
    ('relay', _STAKING + _reward(index='\uff17-1'), 'staking index'),
    ('relay', _STAKING + _reward(index=_MARKER), 'staking index'),
    ('relay', _STAKING + _reward(event='8-2'), 'block'),
    ('relay', _STAKING + _reward(index='8-1'), 'block'),
    ('asset_hub', _STAKING + _reward(block=_MARKER), 'block'),
    ('relay', _STAKING + _reward(amount='0'), 'positive KSM'),
    ('relay', _STAKING + _reward(amount='-1'), 'non-negative decimal'),
    ('relay', _STAKING + _reward(amount='1 DOT'), 'non-negative decimal'),
    ('relay', _STAKING + _reward(amount='NaN'), 'non-negative decimal'),
    ('relay', _STAKING + _reward(amount='3' * 90), 'significant digits'),
    ('extrinsics', _EXTRINSICS + f'9-1,{_DATE},9,{_HASH},{_MARKER},pay,1,1', 'result'),
    ('extrinsics', _EXTRINSICS + f'9-1,{_DATE},9,{_MARKER},Success,pay,1,1', 'hash'),
    ('extrinsics', _EXTRINSICS + f'9-1,{_DATE},9,{_HASH},Fail,pay,-2,1', 'decimal'),
    ('extrinsics', _EXTRINSICS + f'9-1,{_DATE},7,{_HASH},Success,pay,1,1', 'block'),
    ('extrinsics', _EXTRINSICS + f'1,{_DATE},9,{_HASH},Success,pay,1,1', 'index'),
    ('transfers', _TRANSFERS + f'9-1,{_HASH},{_DATE},{_ADDRESS},{_MARKER},1,1', 'SS58'),
    ('transfers', _TRANSFERS + f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1e9999,1', 'decimal'),
    ('transfers', _TRANSFERS + f'9-1-2,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,1', 'index'),
    ('transfers', _TRANSFERS.rstrip() + ',Block\n' +
        f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,1,7', 'block'),
    ('transfers', _TRANSFERS.rstrip() + ',Event Index\n' +
        f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,1,7-3', 'block'),
])
def test_invalid_csv_values_are_never_in_errors(kind: str, data: str, message: str) -> None:
    with pytest.raises(InputError, match=message) as error:
        preview_kusama([{'kind': kind, 'csv': data}], _START, _END, _ADDRESS)
    assert all(value not in str(error.value) for value in (_MARKER, _HASH, _ADDRESS, _RAW))


@pytest.mark.parametrize(('kind', 'header', 'row'), [
    ('relay', _STAKING, _reward()),
    ('asset_hub', _STAKING, _reward()),
    ('extrinsics', _EXTRINSICS, f'9-1,{_DATE},9,{_HASH},Success,pay,1,1'),
    ('transfers', _TRANSFERS, f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,1'),
])
def test_optional_token_must_identify_ksm(kind: str, header: str, row: str) -> None:
    data = f'{header.rstrip()},Token\n{row.rstrip()},'
    assert preview_kusama([{'kind': kind, 'csv': data + 'KSM'}], _START, _END, _ADDRESS)['kusama']
    with pytest.raises(InputError, match='token') as error:
        preview_kusama([{'kind': kind, 'csv': data + 'DOT'}], _START, _END, _ADDRESS)
    assert 'DOT' not in str(error.value)


@pytest.mark.parametrize(('kind', 'data', 'message'), [
    ('relay', _STAKING + _reward(status='Failed'), 'status'),
    ('asset_hub', _STAKING + _reward(status='pending'), 'status'),
    ('relay', _STAKING.rstrip() + ',Result\n' + _reward().rstrip() + ',FALSE', 'status'),
    ('relay', _STAKING.rstrip() + ',Asset Symbol\n' + _reward().rstrip() + ',USDT', 'token'),
    ('extrinsics', _EXTRINSICS.rstrip() + ',Status\n' +
        f'9-1,{_DATE},9,{_HASH},Success,claim,0,1,Failure', 'status'),
    ('extrinsics', _EXTRINSICS.rstrip() + ',Currency\n' +
        f'9-1,{_DATE},9,{_HASH},Success,claim,0,1,DOT', 'token'),
])
def test_kusama_reward_and_extrinsic_evidence_must_agree(
        kind: str,
        data: str,
        message: str,
) -> None:
    with pytest.raises(InputError, match=message) as error:
        preview_kusama([{'kind': kind, 'csv': data}], _START, _END, _ADDRESS)
    assert all(value not in str(error.value) for value in (_MARKER, _HASH, _ADDRESS, 'USDT'))


@pytest.mark.parametrize(('columns', 'values'), [
    ('Asset', 'USDT'), ('Token,Asset', 'KSM,DOT'), ('symbol', 'DOT'),
    ('Token Symbol', 'USDT'), ('Fee Asset', 'DOT'), ('Result', 'Failed'),
    ('Status', '0'), ('result,STATUS', 'Successful,Failed'), ('Is Success', 'False'),
    ('Success', 'no'), ('Transfer Status', 'Pending'), ('Result', _MARKER),
])
def test_transfer_cannot_override_contradictory_evidence(columns: str, values: str) -> None:
    data = (
        f'{_TRANSFERS.rstrip()},{columns}\n'
        f'9-1,{_HASH},{_DATE},{_OTHER},{_ADDRESS},1,0,{values}'
    )
    with pytest.raises(InputError, match='Kusama') as error:
        preview_kusama([{'kind': 'transfers', 'csv': data}], _START, _END, _ADDRESS)
    assert all(value not in str(error.value) for value in (_MARKER, _HASH, _ADDRESS, 'USDT'))


def test_successful_subscan_variants_and_consistent_failed_extrinsic_fee() -> None:
    preview = preview_kusama([
        {'kind': 'relay', 'csv': _STAKING.rstrip() + ',Result,Symbol\n' +
            _reward(status='cLaiMed').rstrip() + ',Success,ksm\n' +
            _reward('7-3', status='Unclaimed', date='').rstrip() + ',--,--\n'},
        {'kind': 'transfers', 'csv': _TRANSFERS.rstrip() + ',Result,Asset,Status,Token ID\n' +
            f'9-1,{_HASH},{_DATE},{_OTHER},{_ADDRESS},1,0,TRUE, KSM ,Successful,0\n'},
        {'kind': 'extrinsics', 'csv': _EXTRINSICS.rstrip() + ',Success,Fee Token\n' +
            f'9-2,{_DATE},9,{_HASH2},Failed,transfer,0.2,1,0,KSM\n'},
    ], _START, _END)
    assert preview == {
        'kusama': [
            _entry(), _entry(kind='receipt', reference=_HASH),
            _entry(kind='fee', reference=_HASH2, index='9-2', amount='0.2'),
        ],
        'senders': [{'reference': _HASH, 'address': _OTHER}],
        'skipped': 0, 'unclaimed': 1, 'duplicates': 0,
    }


@pytest.mark.parametrize('column', ['status', 'Result', 'Reward Status'])
def test_unclaimed_reward_needs_no_date_or_index(column: str) -> None:
    data = _STAKING.replace('Status', column) + _reward('-', date='', index='', status='UNCLAIMED')
    assert preview_kusama([{'kind': 'relay', 'csv': data}], _START, _END) == {
        'kusama': [], 'skipped': 0, 'unclaimed': 1, 'duplicates': 0,
    }


@pytest.mark.parametrize('other', [
    _reward(amount='1.00001'), _reward(stash=_OTHER), _reward(date='2024-10-10 11:30:57'),
    _reward(index='7-4'),
])
def test_conflicting_staking_event(other: str) -> None:
    with pytest.raises(InputError, match='Conflicting Kusama staking event'):
        preview_kusama([
            {'kind': 'relay', 'csv': _STAKING + _reward()},
            {'kind': 'relay', 'csv': _STAKING + other},
        ], _START, _END)


@pytest.mark.parametrize(('kind', 'data'), [
    ('extrinsics', _EXTRINSICS + f'9-1,{_DATE},9,{_HASH},Failed,transfer,0.2,0'),
    ('extrinsics', _EXTRINSICS + f'9-1,{_DATE},9,{_HASH},Success,transfer,0.2,1'),
    ('transfers', _TRANSFERS + f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,0.21'),
    ('transfers', _TRANSFERS + f'9-1,{_HASH2},{_DATE},{_ADDRESS},{_OTHER},1,0.2'),
    ('transfers', _TRANSFERS + f'09-01,{_HASH2},{_DATE},{_ADDRESS},{_OTHER},1,0.2'),
    ('transfers', _TRANSFERS + f'9-2,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,0.2'),
    ('transfers', _TRANSFERS + f'9-1,{_HASH},2024-02-01 00:00:00,{_ADDRESS},{_OTHER},1,0.2'),
])
def test_conflicting_extrinsic_overlap(kind: str, data: str) -> None:
    files = [
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'9-1,{_DATE},9,{_HASH},Success,transfer,0.2,0'},
        {'kind': kind, 'csv': data},
    ]
    for selected in (files, files[::-1]):
        with pytest.raises(InputError, match='Conflicting') as error:
            preview_kusama(selected, _START, _END, _ADDRESS)
        assert _HASH not in str(error.value)


def test_batch_transfers_cannot_silently_overwrite_each_other() -> None:
    with pytest.raises(InputError, match='Conflicting Kusama rows'):
        preview_kusama([{
            'kind': 'transfers', 'csv': _TRANSFERS +
            f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,0.2\n'
            f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},2,0.2\n',
        }], _START, _END, _ADDRESS)


def test_equal_transfer_amounts_with_distinct_event_indices_are_ambiguous() -> None:
    data = (
        _TRANSFERS.rstrip() + ',Block,Event Index\n' +
        f'09-01,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,0.2,09,09-02\n'
        f'9-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},1,0.2,9,'
    )
    assert preview_kusama(
        [{'kind': 'transfers', 'csv': data + '9-2'}], _START, _END, _ADDRESS,
    ) == {
        'kusama': [
            _entry(kind='send', reference=_HASH),
            _entry(kind='fee', reference=_HASH, amount='0.2'),
        ],
        'skipped': 0, 'unclaimed': 0, 'duplicates': 1,
    }
    with pytest.raises(InputError, match='Conflicting Kusama rows'):
        preview_kusama([{'kind': 'transfers', 'csv': data + '9-3'}], _START, _END, _ADDRESS)


@pytest.mark.parametrize(('index', 'event'), [('7-1', '7-3'), ('7-3', '7-2')])
def test_transfer_cannot_reuse_a_reward_extrinsic_or_event(index: str, event: str) -> None:
    files = [
        {'kind': 'relay', 'csv': _STAKING + _reward()},
        {'kind': 'transfers', 'csv': _TRANSFERS.rstrip() + ',Event Index\n' +
            f'{index},{_HASH},{_DATE},{_OTHER},{_ADDRESS},1,0.2,{event}'},
    ]
    for selected in (files, files[::-1]):
        with pytest.raises(InputError, match='Conflicting Kusama'):
            preview_kusama(selected, _START, _END)


@pytest.mark.parametrize('changes', [
    {'network': 'main'}, {'kind': _MARKER}, {'kind': 'send'}, {'address': _RAW},
    {'address': _MARKER}, {'address': ss58_encode(bytes.fromhex(_RAW), 0)},
    {'reference': _HASH}, {'reference': '1-1?event=2'}, {'reference': '1-1?event=2-1&x=3'},
    {'reference': '7-1?event=8-2'}, {'reference': '07-1?event=7-2'},
    {'reference': '7-1?event=7-02'}, {'extrinsic_index': '7-1'},
    {'extrinsic_index': None}, {'extrinsic_index': ''},
    {'timestamp': _START - 1}, {'timestamp': _END}, {'timestamp': str(_START)},
    {'timestamp': float(_START)}, {'timestamp': True}, {'amount': 1}, {'amount': None},
    {'amount': '1 KSM'}, {'amount': '1e2'}, {'amount': '-1'}, {'amount': '0'},
    {'amount': 'Infinity'}, {'amount': '9' * 88}, {'csv': _MARKER}, {'kind': []},
])
def test_revalidate_confirmed_entries(changes: dict[str, Any]) -> None:
    with pytest.raises(InputError) as error:
        kusama_movements([_entry() | changes], _START, _END)
    assert all(value not in str(error.value) for value in (_MARKER, _HASH, _ADDRESS, _RAW))


@pytest.mark.parametrize('changes', [
    {}, {'extrinsic_index': '9'}, {'extrinsic_index': '09-1'}, {'extrinsic_index': '9-01'},
    {'extrinsic_index': '9-1-2'}, {'extrinsic_index': _MARKER}, {'extrinsic_index': None},
    {'extrinsic_index': ''}, {'extrinsic_index': 1}, {'extrinsic_index': '9-\uff11'},
])
def test_confirmed_activity_requires_canonical_index(changes: dict[str, Any]) -> None:
    with pytest.raises(InputError, match='Invalid') as error:
        kusama_movements([_entry() | {'kind': 'fee', 'reference': _HASH} | changes], _START, _END)
    assert _MARKER not in str(error.value)


def test_confirmed_entries_cannot_duplicate_or_change_extrinsic_identity() -> None:
    fee = _entry(kind='fee', reference=_HASH)
    send = _entry(kind='send', reference=_HASH)
    for invalid in (
        [_entry(), _entry()], [_entry(), _entry(reference='7-4?event=7-2')],
        [fee, fee], [fee, send | {'address': _OTHER}], [send, fee | {'timestamp': _START + 1}],
        [send, _entry(kind='receipt', reference=_HASH)], [fee | {'reference': '0x1234'}],
        [_entry(kind='receipt', reference=_HASH), fee],
        [send, fee | {'extrinsic_index': '9-2'}], [send, fee | {'reference': _HASH2}],
        [_entry(), _entry(kind='grant', reference=_HASH, index='7-1')],
        [_entry(), _entry(kind='receipt', reference=_HASH, index='7-1')],
        [_entry(), _entry(kind='send', reference=_HASH, index='7-1')],
        [_entry(), _entry(kind='fee', reference=_HASH, index='7-1') | {'address': _OTHER}],
        [_entry(), _entry(kind='fee', reference=_HASH, index='7-1', timestamp=_START + 1)],
        [_entry(), _entry(reference='7-1?event=7-3', timestamp=_START + 1)],
    ):
        for selected in (invalid, invalid[::-1]):
            with pytest.raises(InputError, match=r'Duplicate|Conflicting|Invalid'):
                kusama_movements(selected, _START, _END)

    assert kusama_movements([], _START, _END) == []


def test_unlabelled_native_reward_matches_padded_event(database: DBHandler) -> None:
    with database.user_write() as cursor:
        assert DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=HistoryEvent(
                group_identifier='ksm7-1?event=7-03', location=LOCATION_KUSAMA,
                sequence_index=0, timestamp=TimestampMS(_START * 1000), asset=A_KSM, amount=ONE,
                event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.REWARD,
            ),
        ) is not None

    with pytest.raises(InputError, match='Kusama reference already exists'):
        calculate(database, {
            'year': 2024,
            'kusama': [_entry(reference='7-1?event=7-3')],
            'prices': [
                {'asset': 'KSM', 'timestamp': ts, 'price': '130', 'reason': 'Synthetic quote'}
                for ts in (_START, _END)
            ],
        }, None)


@pytest.mark.parametrize('group', [
    'ksm7-1?event=7-2', 'KSM07-01?EVENT=007-002', 'ksm7-001?event=7-2',
    'ksm7-1?event=0007-2', 'ksm7-1?event=7-00002', 'ksm7-10?event=7-02',
])
def test_kusama_group_matches_whole_numeric_reference(group: str) -> None:
    incoming, = kusama_movements([_entry()], _START, _END)
    native = replace(
        incoming, ref='native:0:1', group=group, destination=_WALLET._replace(location_label=None),
    )
    with pytest.raises(InputError, match='Kusama reference already exists'):
        check_kusama_duplicates([incoming], [native])
    check_kusama_duplicates([incoming], [
        replace(native, group='ksm7-01?event=7-20'),
        replace(native, group='ksm7-01?event=7-02-extra'),
        replace(native, group='other7-01?event=7-02'),
    ])


def test_kusama_group_matches_only_the_complete_transaction_hash() -> None:
    receipt, = kusama_movements([_entry(kind='receipt', reference=_HASH)], _START, _END)
    native = replace(receipt, ref='native:0:1', destination=_WALLET._replace(location_label=None))
    for group in (f'ksm{_HASH}', f'KSM{_HASH[2:].upper()}'):
        with pytest.raises(InputError, match='Kusama reference already exists'):
            check_kusama_duplicates([receipt], [replace(native, group=group)])
    check_kusama_duplicates([receipt], [
        replace(native, group=f'ksm{_HASH2}'),
        replace(native, group=f'ksm{_HASH[3:]}'),
        replace(native, group=f'eth{_HASH[2:]}'),
    ])


def test_overlap_with_history_and_adjustments_uses_each_native_side() -> None:
    incoming, = kusama_movements([_entry()], _START, _END)
    outgoing, = kusama_movements([_entry(kind='fee', reference=_HASH)], _START, _END)
    history = replace(incoming, group='unrelated', ref='native:0:1')
    adjustment = replace(outgoing, group='', ref='adjustment:test')
    for old in (
        replace(history, group=incoming.group, amount=FVal(5)), history,
        replace(history, destination=_WALLET._replace(location_label='0x' + _RAW)),
        replace(history, source=_WALLET._replace(location_label=_OTHER)),
    ):
        with pytest.raises(InputError, match='annual history'):
            check_kusama_duplicates([incoming], [old])
    with pytest.raises(InputError, match='adjustment'):
        check_kusama_duplicates([outgoing], [adjustment])
    check_kusama_duplicates([incoming], [
        adjustment,
        replace(history, amount=FVal('1.0001')),
        replace(history, timestamp=_START + 1),
        replace(history, destination=_WALLET._replace(asset='ETH')),
        replace(history, destination=_WALLET._replace(location_label=_OTHER)),
    ])
    check_kusama_duplicates([outgoing], [history])


def test_only_corrections_anchored_to_the_matching_kusama_leg_can_overlap() -> None:
    incoming, = kusama_movements([_entry()], _START, _END)
    outgoing, = kusama_movements([_entry(kind='fee', reference=_HASH)], _START, _END)
    imported = [incoming, outgoing]
    correction = Movement(
        'adjustment:in', _START, ONE, None, _WALLET, 'correction', 'neutral',
        matched_ref=incoming.ref,
    )
    check_kusama_duplicates(imported, [
        correction,
        replace(correction, ref='adjustment:out', source=_WALLET, destination=None,
                matched_ref=outgoing.ref),
    ])
    for duplicate in (
        replace(correction, ref='native:0:1', group='native'),
        replace(correction, matched_ref=''),
        replace(correction, matched_ref='unknown'),
        replace(correction, matched_ref=outgoing.ref),
        replace(correction, source=_WALLET),
    ):
        with pytest.raises(InputError, match='overlaps annual history'):
            check_kusama_duplicates(imported, [duplicate])


@pytest.mark.parametrize('change', [
    {'amount': FVal(2)}, {'timestamp': _START + 1},
    {'destination': _WALLET._replace(location_label=_OTHER)},
])
def test_adjustment_cannot_anchor_to_a_different_reward(change: dict[str, Any]) -> None:
    first, second = kusama_movements([
        _entry(), _entry(reference='7-1?event=7-3'),
    ], _START, _END)
    other = replace(second, **change)
    adjustment = replace(other, ref='adjustment:test', group='', matched_ref=first.ref)
    with pytest.raises(InputError, match='overlaps annual history'):
        check_kusama_duplicates([first, other], [adjustment])
    check_kusama_duplicates([first, other], [replace(adjustment, matched_ref=other.ref)])


@pytest.mark.parametrize('stage', ['preview', 'replay', 'duplicates'])
def test_kusama_processing_honors_cancellation(stage: str) -> None:
    token = CancellationToken()
    legs = kusama_movements([_entry()], _START, _END)

    def cancel_during_processing() -> None:
        token.cancel('stop')
        if stage == 'preview':
            preview_kusama([{'kind': 'relay', 'csv': _STAKING + _reward()}], _START, _END)
        elif stage == 'replay':
            kusama_movements([_entry()], _START, _END)
        else:
            check_kusama_duplicates(legs, legs)

    with pytest.raises(TaskCancelledError, match='stop'):
        Context().run(run_cancellable, token, cancel_during_processing)


@pytest.mark.parametrize('reverse', [True, False])
def test_conflicting_transfer_success(reverse: bool) -> None:
    files = [
        {'kind': 'extrinsics', 'csv': _EXTRINSICS +
            f'7-1,{_DATE},7,{_HASH},Failed,transfer,0.1,0'},
        {'kind': 'transfers', 'csv': _TRANSFERS.rstrip() + ',Status\n' +
            f'7-1,{_HASH},{_DATE},{_ADDRESS},{_OTHER},5,0.1,Success'},
    ]
    with pytest.raises(InputError, match='Conflicting Kusama transfer'):
        preview_kusama(files[::-1] if reverse else files, _START, _END, _ADDRESS)


def test_extrinsic_signer_must_match_selected_account() -> None:
    result = preview_kusama([{
        'kind': 'extrinsics',
        'csv': _EXTRINSICS.rstrip() + ',From\n' +
        f'9-1,{_DATE},9,{_HASH},Success,transfer,0.2,0,{_OTHER}\n'
        f'9-2,{_DATE},9,{_HASH2},Success,transfer,0.3,0,{_ADDRESS}\n',
    }], _START, _END, _ADDRESS)
    assert result['skipped'] == 1
    assert [row['amount'] for row in result['kusama']] == ['0.3']
