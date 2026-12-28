import json
import logging
from hashlib import sha256
from http import HTTPStatus
from io import BytesIO
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch
from zipfile import ZipFile

import pytest
import requests
from eth_utils import to_checksum_address

from rotkehlchen.accounting.annual import engine
from rotkehlchen.chain.substrate.ss58 import ss58_encode
from rotkehlchen.chain.substrate.utils import KUSAMA_SS58_FORMAT
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.misc import InputError
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.types import Timestamp, deserialize_evm_tx_hash

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.db.dbhandler import DBHandler

pytestmark = [
    *ANNUAL_CLOSE_MARKS,
    pytest.mark.parametrize('db_settings', [{'annual_close_enabled': True}]),
]

_START: Final = 1704067200
_END: Final = 1735689600
_TX: Final = '0x' + 'ab' * 32
_ACCOUNT: Final = to_checksum_address('0x' + '1a' * 20)
_KSM_ADDRESS: Final = ss58_encode(bytes([42]) * 32, KUSAMA_SS58_FORMAT)
_PRIVATE: Final = 'fictional-private-column'
_PAYMENT: Final[dict[str, Any]] = {
    'location': 'ethereum', 'tx_hash': _TX, 'ref': 'test:1', 'asset': 'ETH',
    'amount': '1.25', 'address': _ACCOUNT, 'timestamp': _START,
}
_KUSAMA: Final[dict[str, Any]] = {
    'network': 'relay', 'kind': 'reward', 'address': _KSM_ADDRESS,
    'reference': '1234-1?event=1234-2', 'timestamp': _END - 1, 'amount': '1.25',
}
_KUSAMA_SEND: Final = _KUSAMA | {'kind': 'send', 'reference': _TX, 'extrinsic_index': '120-3'}
_STAKING_HEADER: Final = (
    'Event Index,Era,Date,Block,Extrinsic Index,Value,Action,Stash,Memo\n'
)
_EXTRINSICS_HEADER: Final = 'Extrinsic ID,Date,Block,Extrinsic Hash,Result,Action,Fee,Earned\n'
_TRANSFERS_HEADER: Final = 'Extrinsic ID,Extrinsic Hash,Date,From,To,Amount,Fee\n'


def _tables(database: DBHandler) -> set[str]:
    with database.conn.read_ctx() as cursor:
        return {row[0] for row in cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table'",
        )}


def _assert_reviewed_inputs(
        database: DBHandler,
        draft: dict[str, Any],
        inputs: dict[str, Any],
        tables: set[str],
        *private_values: str,
) -> None:
    assert _tables(database) == tables
    assert draft['inputs'] == inputs
    with database.conn.read_ctx() as cursor:
        saved, report = cursor.execute(
            'SELECT inputs_json, report_json FROM annual_close_revisions WHERE identifier=?',
            (draft['identifier'],),
        ).fetchone()
    assert json.loads(saved) == inputs
    for raw in (
            _PRIVATE, 'payments_csv', 'payment_column', 'kusama_files', 'kusama_address',
            'senders', *private_values,
    ):
        assert raw not in saved and raw not in report


def test_annual_close_payment_preview(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Only the chosen receipt in an ambiguous transaction gets the invoiced treatment."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    history = DBHistoryEvents(database)
    candidates = []
    with database.user_write() as cursor:
        for index, amount in enumerate(('0.5', '1.25')):
            event = make_evm_event(
                Timestamp(_START), HistoryEventType.RECEIVE, amount, HistoryEventSubType.PAYMENT,
                tx_ref=deserialize_evm_tx_hash(_TX), sequence_index=index, location_label=_ACCOUNT,
            )
            assert (event_id := history.add_history_event(write_cursor=cursor, event=event))
            candidates.append({
                'source_digest': sha256(json.dumps((
                    (), 'payment received', 'income', event.notes_or_auto() or '',
                )).encode()).hexdigest(),
                'ref': f'{event.group_identifier}:{index}:{event_id}', 'asset': 'ETH',
                'amount': amount, 'address': _ACCOUNT, 'timestamp': _START,
            })

    tables = _tables(database)
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    preview_url = api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource')
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.api.server')
    raw = (
        f'External ID,Internal note\nethereum:{_TX},{_PRIVATE}\n'
        f'https://etherscan.io/tx/{_TX.upper()};gnosis:{_TX},multiple IDs\n'
        f'local-invoice-1,offline\nethereum:0x{_PRIVATE},malformed\n'
    )
    with database.conn.read_ctx() as cursor:
        before_preview = cursor.execute('SELECT total_changes()').fetchone()[0]
    response = requests.post(
        preview_url, json={'year': 2024, 'payments_csv': raw, 'principal_protocols': ['pool']},
    )
    assert response.headers['Cache-Control'] == 'no-store'
    preview = assert_proper_sync_response_with_result(response)
    assert preview == {
        'payments': [
            {'location': 'ethereum', 'tx_hash': _TX, 'occurrences': 2, 'candidates': candidates},
            {'location': 'gnosis', 'tx_hash': _TX, 'occurrences': 1, 'candidates': []},
        ],
        'skipped': 1, 'invalid': 1,
    }
    assert _PRIVATE not in caplog.text and _TX not in caplog.text and _ACCOUNT not in caplog.text
    assert assert_proper_sync_response_with_result(requests.post(
        preview_url, json={
            'year': 2024, 'payments_csv': raw.replace('External ID', 'Reference'),
            'payment_column': 'Reference',
        },
    )) == preview
    assert assert_proper_sync_response_with_result(requests.post(
        preview_url, json={
            'year': 2024,
            'payments_csv': f'Note, External ID ,Note\n{_PRIVATE},ethereum:{_TX},other\n',
        },
    ))['payments'] == [{
        'location': 'ethereum', 'tx_hash': _TX, 'occurrences': 1, 'candidates': candidates,
    }]
    assert assert_proper_sync_response_with_result(requests.get(url)) == []
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT total_changes()').fetchone()[0] == before_preview

    payment = preview['payments'][0]
    chosen = {
        'location': payment['location'], 'tx_hash': payment['tx_hash'], **payment['candidates'][1],
    }
    inputs: dict[str, Any] = {
        'year': 2024, 'principal_protocols': ['pool'], 'payments': [chosen],
        'prices': [
            {'asset': 'ETH', 'timestamp': ts, 'price': '8', 'reason': 'Test quote'}
            for ts in (_START, _END)
        ],
    }
    for field, value in (
            ('ref', 'stale'), ('location', 'gnosis'), ('tx_hash', '0x' + 'cd' * 32),
            ('asset', 'BTC'), ('amount', '999'), ('address', ''), ('timestamp', _START + 1),
    ):
        assert_error_response(
            requests.put(url, json=inputs | {'payments': [chosen | {field: value}]}),
            contained_in_msg='no longer matches',
        )
    assert_error_response(
        requests.put(url, json=inputs | {
            'overrides_csv': f'ref,treatment,reason\n{chosen["ref"]},income,manual\n',
        }),
        contained_in_msg='conflicts with an override or settlement',
    )
    assert assert_proper_sync_response_with_result(requests.get(url)) == []
    draft = assert_proper_response_with_result(
        requests.put(url, json=inputs | {'async_query': True}),
        rotkehlchen_api_server=rotkehlchen_api_server,
        async_query=True,
    )
    _assert_reviewed_inputs(database, draft, inputs, tables)
    first, selected = draft['report']['journal']
    assert first['treatment'] == 'income' and first['pnl'] == '4'
    assert selected['ref'] == chosen['ref'] and selected['treatment'] == 'invoiced'
    assert selected['can_override'] is False
    assert selected['pnl'] == '0' and draft['total_pnl'] == '4'

    # Change only the transaction hash. The group, reference, amounts and accounts stay fixed.
    selection = {'identifier': draft['identifier']}
    with database.user_write() as cursor:
        cursor.execute(
            'UPDATE chain_events_info SET tx_ref=? WHERE identifier=?',
            (bytes.fromhex('cd' * 32), event_id),
        )
    assert_error_response(
        requests.post(url, json=selection),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='History has changed',
    )
    assert_error_response(requests.put(url, json=inputs), contained_in_msg='no longer matches')
    assert assert_proper_sync_response_with_result(requests.get(url, params=selection)) == draft
    with database.user_write() as cursor:
        cursor.execute(
            'UPDATE chain_events_info SET tx_ref=? WHERE identifier=?',
            (bytes.fromhex(_TX[2:]), event_id),
        )
    assert assert_proper_sync_response_with_result(requests.post(
        url, json=selection,
    )) == draft | {'approved': True}


def test_annual_close_payment_identity(rotkehlchen_api_server: APIServer) -> None:
    """The native group and account label are opaque, including leading and trailing spaces."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    event = make_evm_event(
        Timestamp(_START), HistoryEventType.RECEIVE, amount='1.25',
        tx_ref=deserialize_evm_tx_hash(_TX),
    )
    event.group_identifier = '  fictional group  '
    event.location_label = '  fictional account  '
    with database.user_write() as cursor:
        event_id = DBHistoryEvents(database).add_history_event(write_cursor=cursor, event=event)
    assert event_id is not None
    preview = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource'),
        json={'year': 2024, 'payments_csv': f'External ID\nethereum:{_TX}\n'},
    ))
    candidate, = preview['payments'][0]['candidates']
    assert candidate['ref'] == f'  fictional group  :0:{event_id}'
    assert candidate['address'] == '  fictional account  '
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    payment = {'location': 'ethereum', 'tx_hash': _TX, **candidate}
    for field in ('address', 'ref'):
        assert_error_response(requests.put(url, json={
            'year': 2024, 'payments': [payment | {field: payment[field].strip()}],
        }), contained_in_msg='no longer matches')
    draft = assert_proper_sync_response_with_result(requests.put(url, json={
        'year': 2024, 'payments': [payment],
        'prices': [
            {'asset': 'ETH', 'timestamp': ts, 'price': '8', 'reason': 'Test quote'}
            for ts in (_START, _END)
        ],
    }))
    assert draft['inputs']['payments'] == [payment]
    assert draft['report']['journal'][0]['treatment'] == 'invoiced'
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': draft['identifier']},
    )) == draft | {'approved': True}


def test_annual_close_kusama_preview(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Reconcile both staking networks and a shared sender fee, then submit a reviewed subset."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    tables = _tables(database)
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    preview_url = api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource')
    reward = (
        f'1234-2,9,2024-01-01 00:00:00,1234,1234-1,2 KSM,Staking(Rewarded),{_KSM_ADDRESS},'
        f'{_PRIVATE}\n'
    )
    other = ss58_encode(bytes([21]) * 32, KUSAMA_SS58_FORMAT)
    grant_hash, receipt_hash = '0x' + 'cd' * 32, '0x' + 'ef' * 32
    files = [
        {'kind': 'relay', 'csv': (
            _STAKING_HEADER + reward * 2 +
            reward.replace('2024-01-01', '2025-01-01') +
            reward.replace('Staking(Rewarded)', 'Unclaimed')
        )},
        {'kind': 'asset_hub', 'csv': (
            _STAKING_HEADER + reward.replace('00:00:00', '00:00:01').replace('2 KSM', '1.25')
        )},
        {'kind': 'extrinsics', 'csv': (
            f'{_EXTRINSICS_HEADER}'
            f'1235-1,2024-01-01 00:00:02,1235,{_TX},Success,transfer,0.10,--\n'
            f'1236-1,2024-01-01 00:00:03,1236,{grant_hash},Success,grant,0,0.5\n'
        )},
        {'kind': 'transfers', 'csv': (
            f'{_TRANSFERS_HEADER}'
            f'1235-1,{_TX},2024-01-01 00:00:02,{_KSM_ADDRESS},{other},1,0.1\n'
            f'1237-1,{receipt_hash},2024-01-01 00:00:04,{other},{_KSM_ADDRESS},0.2,0.1\n'
        )},
    ]
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.api.server')
    preview = assert_proper_sync_response_with_result(requests.post(
        preview_url,
        json={'year': 2024, 'kusama_files': files, 'kusama_address': '0x' + '2a' * 32},
    ))
    assert preview == {
        'kusama': [
            _KUSAMA | {'timestamp': _START, 'amount': '2'},
            _KUSAMA | {'timestamp': _START + 1, 'network': 'asset_hub'},
            *(
                _KUSAMA | {
                    'kind': kind, 'timestamp': _START + offset, 'reference': ref, 'amount': amount,
                    'extrinsic_index': index,
                } for kind, offset, ref, amount, index in (
                    ('send', 2, _TX, '1', '1235-1'), ('fee', 2, _TX, '0.1', '1235-1'),
                    ('grant', 3, grant_hash, '0.5', '1236-1'),
                    ('receipt', 4, receipt_hash, '0.2', '1237-1'),
                )
            ),
        ],
        'senders': [{'reference': receipt_hash, 'address': other}],
        'skipped': 1, 'unclaimed': 1, 'duplicates': 1,
    }
    assert all(value not in caplog.text for value in (_PRIVATE, _KSM_ADDRESS, other))
    assert 'senders' not in assert_proper_sync_response_with_result(requests.post(
        preview_url, json={'year': 2024, 'kusama_files': files[:2]},
    ))
    assert assert_proper_sync_response_with_result(requests.get(url)) == []
    assert _tables(database) == tables
    inputs: dict[str, Any] = {
        'year': 2024, 'kusama': preview['kusama'][:4],
        'overrides': [{
            'ref': f'kusama:relay:send:{_TX}', 'treatment': 'payment', 'reason': 'Test purchase',
        }],
        'prices': [
            {'asset': 'KSM', 'timestamp': ts, 'price': '8', 'reason': 'Test quote'}
            for ts in (_START, _START + 1, _START + 2, _END)
        ],
    }
    draft = assert_proper_sync_response_with_result(requests.put(url, json=inputs))
    _assert_reviewed_inputs(database, draft, inputs, tables)
    assert [row['treatment'] for row in draft['report']['journal']] == [
        'income', 'income', 'payment', 'expense',
    ]
    assert draft['report']['pools'][0]['amount'] == '2.15'
    assert draft['total_pnl'] == '25.2'
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': draft['identifier']},
    )) == draft | {'approved': True}
    child = assert_proper_sync_response_with_result(requests.put(
        url, json=(opening := {'year': 2025, 'parent_id': draft['identifier']}),
    ))
    assert child['inputs'] == opening
    assert [row['treatment'] for row in child['report']['journal']] == ['opening']
    assert child['total_pnl'] == '0'
    correction = (
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,'
        f'reason,after_ref\n{_START},kusama,{_KSM_ADDRESS},,KSM,2,in,8,manual,neutral,Correction,'
    )
    for anchor in ('', draft['report']['journal'][1]['ref']):
        assert_error_response(
            requests.put(url, json=inputs | {'adjustments_csv': correction + anchor}),
            contained_in_msg='overlaps annual history or an adjustment',
        )
    corrected = assert_proper_sync_response_with_result(requests.put(url, json=inputs | {
        'adjustments_csv': correction + (ref := draft['report']['journal'][0]['ref']),
    }))
    assert corrected['report']['journal'][0]['ref'] == ref
    assert corrected['report']['journal'][1]['matched_ref'] == ref
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 0


def test_annual_close_kusama_order(rotkehlchen_api_server: APIServer) -> None:
    """Same-second movements follow numeric chain order even when hashes sort oppositely."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    tables = _tables(database)
    incoming = '0x' + 'ff' * 32
    other = ss58_encode(bytes([21]) * 32, KUSAMA_SS58_FORMAT)
    date = '2024-01-01 00:00:00'
    preview = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource'),
        json={'year': 2024, 'kusama_address': _KSM_ADDRESS, 'kusama_files': [
            {'kind': 'transfers', 'csv': (
                f'{_TRANSFERS_HEADER}'
                f'100-10,{_TX},{date},{_KSM_ADDRESS},{other},1,0.1\n'
                f'100-2,{incoming},{date},{other},{_KSM_ADDRESS},2,0\n'
            )},
            {'kind': 'relay', 'csv': (
                f'{_STAKING_HEADER}'
                f'100-11,9,{date},100,100-3,0.2,Staking(Rewarded),{_KSM_ADDRESS},second\n'
                f'100-4,9,{date},100,100-3,0.1,Staking(Rewarded),{_KSM_ADDRESS},first\n'
                f'99-17,9,{date},99,99-10,0.1,Staking(Rewarded),{_KSM_ADDRESS},earlier\n'
            )},
        ]},
    ))
    assert preview['senders'] == [{'reference': incoming, 'address': other}]
    rows = preview['kusama']
    assert other not in json.dumps(rows)
    assert [(row['kind'], row['reference'], row.get('extrinsic_index')) for row in rows] == [
        ('reward', '99-10?event=99-17', None),
        ('receipt', incoming, '100-2'),
        ('reward', '100-3?event=100-4', None),
        ('reward', '100-3?event=100-11', None),
        ('send', _TX, '100-10'),
        ('fee', _TX, '100-10'),
    ]
    assert all('extrinsic_index' not in row for row in rows if row['kind'] == 'reward')
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    inputs = {
        'year': 2024, 'kusama': rows[::-1],
        'overrides': [
            {'ref': f'kusama:relay:{kind}:{tx}', 'treatment': 'neutral', 'reason': 'Test'}
            for kind, tx in (('receipt', incoming), ('send', _TX))
        ],
        'prices': [
            {'asset': 'KSM', 'timestamp': ts, 'price': '10', 'reason': 'Test quote'}
            for ts in (_START, _END)
        ],
    }
    for invalid in (
            {'senders': preview['senders']},
            {'kusama': [rows[1] | {'sender': other}]},
    ):
        response = requests.put(url, json=inputs | invalid)
        assert_error_response(response, contained_in_msg='Unknown')
        assert other not in response.text
    draft = assert_proper_sync_response_with_result(requests.put(url, json=inputs))
    _assert_reviewed_inputs(database, draft, inputs, tables, other)
    assert [row['ref'] for row in draft['report']['journal']] == [
        f'kusama:relay:{row["kind"]}:{row["reference"]}' for row in rows
    ]
    assert draft['report']['issues'] == []
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': draft['identifier']},
    )) == draft | {'approved': True}
    response = requests.get(api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', identifier=draft['identifier'],
    ))
    assert response.status_code == HTTPStatus.OK
    with ZipFile(BytesIO(response.content)) as archive:
        assert 'kusama.csv' in archive.namelist()
        assert all(other.encode() not in archive.read(name) for name in archive.namelist())


def test_annual_close_preview_csv_errors(rotkehlchen_api_server: APIServer) -> None:
    """Malformed CSVs and activity without a resolvable account leave no revision behind."""
    url = api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource')
    for data, message in (
            ({'payments_csv': f'{_PRIVATE}\n1'}, 'payments CSV'),
            ({'payments_csv': f'External ID,External ID\n{_PRIVATE},1'}, 'payments CSV'),
            ({'payments_csv': f'ID, ID \n{_PRIVATE},1', 'payment_column': 'ID'}, 'payments CSV'),
            ({'payments_csv': f'External ID\n"{_PRIVATE}'}, 'payments CSV'),
            ({'kusama_files': [{'kind': 'relay', 'csv': f'{_PRIVATE}\n1'}]}, 'Kusama'),
            ({'kusama_files': [{'kind': 'extrinsics', 'csv': (
                f'{_EXTRINSICS_HEADER}1-1,2024-01-01 00:00:00,1,{_TX},Success,{_PRIVATE},1,--'
            )}]}, 'address'),
    ):
        response = requests.post(url, json={'year': 2024, **data})
        assert_error_response(response, contained_in_msg=message)
        assert _PRIVATE not in response.text
    assert assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'annualcloseresource'),
    )) == []


def test_annual_close_kusama_conflicts(rotkehlchen_api_server: APIServer) -> None:
    """Reject inconsistent source evidence and impossible selections on confirmation."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    preview_url = api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource')
    date = '2024-01-01 00:00:00'
    transfer = (
        f'120-3,{_TX},{date},{_KSM_ADDRESS},'
        f'{ss58_encode(bytes([21]) * 32, KUSAMA_SS58_FORMAT)},1,0.1'
    )
    for files in (
            [{'kind': 'relay', 'csv': (
                f'{_STAKING_HEADER}'
                f'121-2,9,{date},120,120-3,2,Staking(Rewarded),{_KSM_ADDRESS},{_PRIVATE}\n'
            )}],
            [{'kind': 'transfers', 'csv': (
                f'{_TRANSFERS_HEADER.rstrip()},Token\n{transfer},{_PRIVATE}\n'
            )}],
            [
                {'kind': 'transfers', 'csv': f'{_TRANSFERS_HEADER}{transfer}\n'},
                {'kind': 'extrinsics', 'csv': (
                    f'{_EXTRINSICS_HEADER}120-4,{date},120,{_TX},Success,{_PRIVATE},0.1,--\n'
                )},
            ],
    ):
        response = requests.post(preview_url, json={
            'year': 2024, 'kusama_files': files, 'kusama_address': _KSM_ADDRESS,
        })
        assert_error_response(response, contained_in_msg='Kusama')
        assert _PRIVATE not in response.text and _TX not in response.text

    reward = _KUSAMA | {'reference': '120-3?event=120-4'}
    fee = _KUSAMA_SEND | {'kind': 'fee'}
    for rows, message in (
            ([reward, _KUSAMA_SEND], 'Conflicting Kusama activity'),
            ([reward, fee | {'timestamp': _START}], 'Conflicting Kusama extrinsic'),
            ([fee, _KUSAMA_SEND | {'kind': 'receipt'}], 'Conflicting Kusama activity'),
    ):
        response = requests.put(url, json={'year': 2024, 'kusama': rows})
        assert_error_response(response, contained_in_msg=message)
        assert _TX not in response.text and _KSM_ADDRESS not in response.text
    assert assert_proper_sync_response_with_result(requests.get(url)) == []


def test_annual_close_preview_validation(rotkehlchen_api_server: APIServer) -> None:
    """Only synchronous POST requests with one complete source reach the preview hook."""
    url = api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource')
    payments = {'payments_csv': f'External ID\n{_PRIVATE}\n'}
    kusama = {'kusama_files': [{'kind': 'relay', 'csv': _PRIVATE}]}
    invalid: tuple[tuple[dict[str, Any], str], ...] = (
        ({}, 'exactly one'),
        ({**payments, **kusama}, 'exactly one'),
        ({**payments, 'year': 1969}, 'year'),
        ({**payments, 'year': 2100}, 'year'),
        ({**payments, 'year': '2024'}, 'year'),
        ({**payments, 'async_query': False}, 'Unknown'),
        ({**kusama, 'async_query': True}, 'Unknown'),
        ({**payments, 'kusama_address': _KSM_ADDRESS}, 'requires kusama_files'),
        ({**kusama, 'payment_column': _PRIVATE}, 'requires payments_csv'),
        ({**payments, 'payment_column': '  '}, 'payment_column'),
        ({**kusama, 'kusama_address': '  '}, 'kusama_address'),
        ({**payments, 'principal_protocols': ['pool', 'pool']}, 'Duplicate protocol'),
        ({**payments, 'principal_protocols': [' ']}, 'principal_protocols'),
        ({**payments, 'principal_protocols': [123]}, 'principal_protocols'),
        ({**payments, _PRIVATE: True}, 'Unknown'),
        ({'payments_csv': '\ud800'}, 'valid Unicode'),
        ({'payments_csv': '  '}, 'payments_csv'),
        ({'payments_csv': [1]}, 'payments_csv'),
        ({'kusama_files': []}, 'kusama_files'),
        ({'kusama_files': _PRIVATE}, 'kusama_files'),
        ({'kusama_files': [{'kind': 'relay'}]}, 'csv'),
        ({'kusama_files': [{'csv': _PRIVATE}]}, 'kind'),
        ({'kusama_files': [{'csv': '', 'kind': 'relay'}]}, 'csv'),
        ({'kusama_files': [{'csv': '\udfff', 'kind': 'relay'}]}, 'valid Unicode'),
        ({'kusama_files': [{'csv': _PRIVATE, 'kind': _PRIVATE}]}, 'kind'),
        ({'kusama_files': [{'csv': _PRIVATE, 'kind': 'relay', _PRIVATE: 1}]}, 'Unknown'),
    )
    with patch.object(rotkehlchen_api_server.rest_api, 'preview_annual_close') as preview:
        assert_error_response(requests.post(url, json=payments), contained_in_msg='year')
        for data, message in invalid:
            response = requests.post(url, json={'year': 2024, **data})
            assert_error_response(response, contained_in_msg=message)
            assert _PRIVATE not in response.text
        preview.assert_not_called()


def test_annual_close_import_validation(rotkehlchen_api_server: APIServer) -> None:
    """Reject uploads, edited records, conflicting decisions and duplicate IDs before replay."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    invalid: list[tuple[dict[str, Any], str]] = [
        ({field: _PRIVATE}, 'Unknown')
        for field in ('payments_csv', 'payment_column', 'kusama_files', 'kusama_address')
    ]
    for field, row in (('payments', _PAYMENT), ('kusama', _KUSAMA)):
        invalid.extend([
            ({field: row}, field),
            ({field: [row, row]}, 'Duplicate'),
            ({field: [row | {_PRIVATE: _PRIVATE}]}, 'Unknown'),
            *(
                ({field: [{k: v for k, v in row.items() if k != key}]}, key)
                for key in row
            ),
            *(
                ({field: [row | {'timestamp': value}]}, 'timestamp')
                for value in (_START - 1, _END, str(_START), _START + 0.1, True, None)
            ),
            *(
                ({field: [row | {'amount': value}]}, 'amount')
                for value in (0, 1, 0.25, False, None, '', '-1', '0', 'NaN', 'inf', '1e3')
            ),
        ])
    invalid.extend([
        *(
            ({'payments': [_PAYMENT | {field: ' '}]}, field)
            for field in ('location', 'tx_hash', 'ref', 'asset')
        ),
        ({'payments': [_PAYMENT | {'address': 42}]}, 'address'),
        ({'payments': [_PAYMENT | {'location': _PRIVATE}]}, 'location'),
        ({'payments': [_PAYMENT | {'tx_hash': _PRIVATE}]}, 'tx_hash'),
        ({'payments': [_PAYMENT | {'location': 'bitcoin'}]}, 'tx_hash'),
        ({'payments': [_PAYMENT | {'location': 'solana'}]}, 'tx_hash'),
        ({'payments': [_PAYMENT, _PAYMENT | {'ref': 'other'}]}, 'Duplicate'),
        ({'payments': [_PAYMENT, _PAYMENT | {'tx_hash': '0x' + 'cd' * 32}]}, 'Duplicate'),
        ({'payments': [_PAYMENT], 'overrides': [{
            'ref': _PAYMENT['ref'], 'treatment': 'income', 'reason': _PRIVATE,
        }]}, 'override or settlement'),
        ({'payments': [_PAYMENT], 'settlements': [{
            'ref': _PAYMENT['ref'], 'invoice': 'test', 'date': '2024-01-02', 'currency': 'EUR',
            'amount': '10', 'booked_eur': '10', 'fee_booked': False,
        }]}, 'override or settlement'),
        *(
            ({'kusama': [_KUSAMA | {field: value}]}, field)
            for field, value in (
                ('network', _PRIVATE), ('kind', _PRIVATE), ('address', ' '), ('address', _PRIVATE),
                ('reference', ''), ('reference', _PRIVATE),
            )
        ),
        ({'kusama': [_KUSAMA, _KUSAMA | {'amount': '999'}]}, 'Duplicate'),
        ({'kusama': [_KUSAMA, _KUSAMA | {'reference': '1234-3?event=1234-2'}]}, 'Duplicate'),
        ({'kusama': [_KUSAMA | {'reference': '1234-1?event=1234-02'}]}, 'reference'),
        ({'kusama': [_KUSAMA | {'reference': '1234-01?event=1234-2'}]}, 'reference'),
        ({'kusama': [_KUSAMA | {'network': 'asset_hub', 'kind': 'send'}]}, 'network'),
        *(
            ({'kusama': [_KUSAMA | {'kind': kind, 'reference': _TX}]}, 'extrinsic_index')
            for kind in ('fee', 'grant', 'receipt', 'send')
        ),
        *(
            ({'kusama': [_KUSAMA_SEND | {'extrinsic_index': value}]}, 'extrinsic_index')
            for value in (None, '', 120, ' 120-3', '120-3 ', '120', '0120-3', '120-03', '120-٣',
                          '120-3\n', '120-3?event=120-4', '120--3', '-1-3')
        ),
        *(
            ({'kusama': [_KUSAMA | {'extrinsic_index': value}]}, 'extrinsic_index')
            for value in (None, '', '1234-1', '1234-5')
        ),
        ({'kusama': [_KUSAMA | {'reference': '1234-1?event=1235-2'}]}, 'reference'),
        ({'kusama': [_KUSAMA_SEND | {'reference': '120-3'}]}, 'reference'),
        ({'kusama': [
            _KUSAMA_SEND, _KUSAMA_SEND | {'kind': 'fee', 'timestamp': _START},
        ]}, 'Conflicting Kusama extrinsic'),
        ({'kusama': [
            _KUSAMA_SEND, _KUSAMA_SEND | {'kind': 'fee', 'extrinsic_index': '120-4'},
        ]}, 'Conflicting Kusama extrinsic'),
        ({'kusama': [
            _KUSAMA_SEND, _KUSAMA_SEND | {'kind': 'fee', 'reference': '0x' + 'cd' * 32},
        ]}, 'Conflicting Kusama extrinsic'),
    ])
    with patch.object(engine, 'calculate') as calculate:
        for data, message in invalid:
            response = requests.put(url, json={'year': 2024, **data})
            assert_error_response(response, contained_in_msg=message)
            assert _PRIVATE not in response.text
        calculate.assert_not_called()
    assert assert_proper_sync_response_with_result(requests.get(url)) == []


@pytest.mark.parametrize(('method', 'path', 'status'), [
    ('POST', '/api/1/annual-close/preview/', HTTPStatus.NOT_FOUND),
    ('PUT', '/api/1/annual-close/preview', HTTPStatus.METHOD_NOT_ALLOWED),
    ('DELETE', '/api/1/annual-close', HTTPStatus.METHOD_NOT_ALLOWED),
    ('POST', f'/api/1/annual-close/{_PRIVATE}/unexpected', HTTPStatus.NOT_FOUND),
    ('POST', '/api/1//annual-close/preview', HTTPStatus.PERMANENT_REDIRECT),
    ('POST', '/api//1/annual-close/preview', HTTPStatus.PERMANENT_REDIRECT),
    ('POST', '/api/1/%2Fannual-close/preview', HTTPStatus.PERMANENT_REDIRECT),
    ('POST', '/api/1/ANNUAL-CLOSE/preview', HTTPStatus.NOT_FOUND),
    ('PUT', '/API/1/Annual-Close', HTTPStatus.NOT_FOUND),
    ('POST', f'/api/1///Annual-Close/{_PRIVATE}', HTTPStatus.NOT_FOUND),
    ('POST', '/api/1/annual_close/preview', HTTPStatus.NOT_FOUND),
    ('POST', '/api/1/annualClose/preview', HTTPStatus.NOT_FOUND),
    ('POST', '/api/1%5Cannual-close%5Cpreview', HTTPStatus.NOT_FOUND),
])
def test_annual_close_private_routing_errors(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
        method: str,
        path: str,
        status: HTTPStatus,
) -> None:
    """Redirects and routing errors have no view class to identify a private upload."""
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.api.server')
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    response = requests.request(
        method,
        url.removesuffix('/api/1/annual-close') + path,
        params={'column': f'query-{_PRIVATE}'},
        json={'year': 2024, 'payments_csv': f'External ID\nbody-{_PRIVATE}\n'},
        allow_redirects=False,
    )
    messages = '\n'.join(
        record.getMessage() for record in caplog.records
        if record.name.startswith('rotkehlchen.')
    )
    assert response.status_code == status
    assert _PRIVATE not in messages and f'body-{_PRIVATE}' not in response.text
    assert 'json_data=redacted' in messages and 'query_string=redacted' in messages
    assert 'result=redacted' in messages
    assert response.headers['Cache-Control'] == 'no-store'
    if status == HTTPStatus.PERMANENT_REDIRECT:
        assert response.headers['Location'].partition('?')[0] == f'{url}/preview'
        return
    assert _PRIVATE not in response.text
    if status == HTTPStatus.METHOD_NOT_ALLOWED:
        assert 'POST' in response.headers['Allow']
    assert_error_response(
        response,
        status_code=status,
        contained_in_msg='not found' if status == HTTPStatus.NOT_FOUND else 'not allowed',
    )


def test_annual_close_redaction_scope(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """The annual guard leaves ordinary request and response diagnostics intact."""
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.api.server')
    response = requests.get(
        api_url_for(rotkehlchen_api_server, 'pingresource'),
        params={'column': 'public-query-annual-close'},
        json={'probe': 'public-body'},
    )
    assert assert_proper_sync_response_with_result(response) is True
    assert 'no-store' not in response.headers.get('Cache-Control', '')
    messages = '\n'.join(
        record.getMessage() for record in caplog.records
        if record.name == 'rotkehlchen.api.server'
    )
    assert 'public-query-annual-close' in messages and 'public-body' in messages
    assert 'result={"result": true, "message": ""}' in messages


def test_annual_close_preview_private_errors(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """No uploaded text should escape via validation, origin errors or parser exceptions."""
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.api.server')
    url = api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource')
    inputs = {'year': 2024, 'payments_csv': f'External ID\n{_PRIVATE}\n'}
    for response, status, message in (
            (requests.post(url, json=inputs | {_PRIVATE: 1}), HTTPStatus.BAD_REQUEST, 'Unknown'),
            (requests.post(url, json=inputs, params={'column': _PRIVATE}, headers={
                'Origin': 'https://unrelated.invalid',
            }), HTTPStatus.FORBIDDEN, 'Cross-origin'),
            (requests.post(url, data=f'{{"{_PRIVATE}":', headers={
                'Content-Type': 'application/json',
            }), HTTPStatus.BAD_REQUEST, 'Invalid JSON body'),
    ):
        assert_error_response(response, status_code=status, contained_in_msg=message)
        assert _PRIVATE not in response.text
        assert response.headers['Cache-Control'] == 'no-store'

    for error, status, message in (
            (InputError(_PRIVATE), HTTPStatus.BAD_REQUEST, 'payments CSV'),
            (RuntimeError(_PRIVATE), HTTPStatus.INTERNAL_SERVER_ERROR, 'failed unexpectedly'),
    ):
        with patch('rotkehlchen.accounting.annual.imports.preview', side_effect=error):
            response = requests.post(url, json=inputs)
        assert_error_response(response, status_code=status, contained_in_msg=message)
        assert _PRIVATE not in response.text
        assert response.headers['Cache-Control'] == 'no-store'

    assert 'json_data=redacted' in caplog.text
    assert 'result=redacted' in caplog.text
    assert 'RuntimeError' in caplog.text
    assert all(
        _PRIVATE not in record.getMessage()
        for record in caplog.records if record.name.startswith('rotkehlchen.')
    )
