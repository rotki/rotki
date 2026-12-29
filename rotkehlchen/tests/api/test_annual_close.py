import csv
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http import HTTPStatus
from io import BytesIO, StringIO
from threading import Event
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch
from zipfile import ZipFile

import pytest
import requests
from flask import Request
from marshmallow import ValidationError
from webargs.flaskparser import parser

from rotkehlchen.accounting.annual import engine, service
from rotkehlchen.api import rest
from rotkehlchen.api.v1.schemas import AnnualCloseCalculateSchema
from rotkehlchen.concurrency import TaskCancelledError
from rotkehlchen.constants.assets import A_WETH
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import TRACE
from rotkehlchen.tests.fixtures.rotkehlchen import patch_no_op_unlock
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_async_response,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
    assert_simple_ok_response,
    wait_for_async_task,
    wait_for_async_tasks,
)
from rotkehlchen.tests.utils.cost_basis_report import make_evm_event
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from collections.abc import Generator

    from rotkehlchen.api.result import ApiResult, FailResult
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor


_CLOSE_PRICE: Final[dict[str, str | int]] = {
    'asset': 'ETH', 'timestamp': 1735689600, 'price': '8.00', 'reason': 'Closing price',
}
_ADJUSTMENTS_HEADER: Final = (
    'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason\n'
)
_OPENING: Final[dict[str, Any]] = {
    'positions_csv': 'location,address,asset,amount,eur cost basis\nkraken,sample,Example,2,10\n',
    'costs_csv': 'asset,avg cost,original avg cost,amount,depreciated\nExample,10,10,2,false\n',
    'mappings': [{'asset': 'Example', 'pool': 'ETH'}],
}
_RULE: Final = {
    'category': 'receive', 'contains': 'License', 'treatment': 'invoiced', 'reason': 'Sale',
}
_SETTLEMENT: Final[dict[str, str | bool]] = {
    'ref': 'test:1', 'invoice': 'INV-1', 'date': '2024-02-29', 'currency': 'EUR',
    'amount': '10.00', 'booked_eur': '10.00', 'fee_booked': False,
}


@pytest.fixture(name='db_settings')
def fixture_db_settings() -> dict[str, bool]:
    return {'annual_close_enabled': True}


def _set_annual_close(server: APIServer, enabled: bool) -> None:
    settings_url = api_url_for(server, 'settingsresource')
    result = assert_proper_sync_response_with_result(requests.put(
        settings_url, json={'settings': {'annual_close_enabled': enabled}},
    ))
    assert result['annual_close_enabled'] is enabled
    settings = assert_proper_sync_response_with_result(requests.get(settings_url))
    assert settings['annual_close_enabled'] is enabled


def _calculate(server: APIServer, **inputs: Any) -> dict[str, Any]:
    return assert_proper_response_with_result(
        requests.put(api_url_for(server, 'annualcloseresource'), json=inputs),
        rotkehlchen_api_server=server,
        async_query=inputs.get('async_query', False),
    )


def _replace_report(server: APIServer, draft: dict[str, Any], **changes: Any) -> None:
    """Simulate damage to a snapshot while leaving the summary and original draft intact."""
    with server.rest_api.rotkehlchen.data.db.user_write() as cursor:
        stored = json.loads(cursor.execute(
            'SELECT report_json FROM annual_close_revisions WHERE identifier=?',
            (draft['identifier'],),
        ).fetchone()[0])
        report = draft['report'] | changes
        report['_snapshot_checksum'] = stored['_snapshot_checksum']
        cursor.execute(
            'UPDATE annual_close_revisions SET report_json=? WHERE identifier=?',
            (json.dumps(report, separators=(',', ':')), draft['identifier']),
        )


def test_annual_close_frozen_revision_and_export(rotkehlchen_api_server: APIServer) -> None:
    """Recalculating after history deletion leaves the approved journal and prices intact."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    assert assert_proper_sync_response_with_result(requests.get(url)) == []
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.user_write() as cursor:
        event_id = (history := DBHistoryEvents(database)).add_history_event(
            write_cursor=cursor,
            event=make_evm_event(
                (timestamp := Timestamp(1704067200)), HistoryEventType.RECEIVE, amount='2',
                event_subtype=HistoryEventSubType.REWARD, notes='Synthetic reward',
            ),
        )
    assert event_id is not None
    inputs = {
        'year': 2024,
        'policy': 'lower_of_cost',
        'same_pool_swap': 'market',
        'threshold': '0.0500',
        'notes': 'Reconciled in EUR \U0001f4b6',
        'prices': [
            {'asset': 'ETH', 'timestamp': timestamp, 'price': '10.00', 'reason': 'Receipt'},
            _CLOSE_PRICE,
        ],
    }
    initial = _calculate(rotkehlchen_api_server, **inputs)
    assert isinstance(ref := initial['report']['journal'][0]['ref'], str)
    inputs['overrides'] = [{'ref': ref, 'treatment': 'grant', 'reason': 'Grant agreement'}]
    detail = _calculate(rotkehlchen_api_server, **inputs, async_query=True)
    assert detail['inputs'] == inputs
    assert detail['identifier'] > initial['identifier']
    assert detail['report']['event_pnl'] == '20'
    assert detail['report']['loss'] == '4'
    assert detail['report']['pools'][0]['price'] == '8'
    assert detail['report']['journal'][0]['category'] == 'grant'
    assert detail['report']['journal'][0]['timestamp'] == timestamp
    assert detail['report']['journal'][0]['price'] == '10'
    assert isinstance(detail['created_at'], int)
    assert (summaries := assert_proper_sync_response_with_result(requests.get(url)))[0] == {
        'identifier': (identifier := detail['identifier']),
        'year': 2024,
        'parent_id': None,
        'approved': False,
        'created_at': detail['created_at'],
        'policy': 'lower_of_cost',
        'issue_count': 0,
        'total_pnl': '16',
    }
    assert len(summaries) == 2
    assert detail == summaries[0] | {'inputs': inputs, 'report': detail['report']}
    assert assert_proper_sync_response_with_result(requests.post(
        url, json=(selection := {'identifier': identifier}),
    )) == (approved := detail | {'approved': True})
    assert history.delete_history_events_by_identifier([event_id], force_delete=True) is None
    empty = _calculate(rotkehlchen_api_server, year=2024)
    assert empty['identifier'] > identifier
    assert empty['policy'] == 'cost'
    assert empty['inputs'] == {'year': 2024}
    assert empty['report']['journal'] == []
    assert empty['total_pnl'] == '0'
    with patch.object(engine, 'calculate', side_effect=AssertionError('Unexpected recalculation')):
        assert assert_proper_sync_response_with_result(
            requests.get(url, params=selection),
        ) == approved
        response = requests.get(api_url_for(
            rotkehlchen_api_server, 'annualcloseexportresource', identifier=identifier,
        ))
    assert response.status_code == HTTPStatus.OK
    assert response.headers['Content-Type'] == 'application/zip'
    assert f'rotki_annual_close_2024_{identifier}.zip' in response.headers['Content-Disposition']
    with ZipFile(BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['approved'] is True
        assert manifest['identifier'] == identifier
        assert manifest['prices'] == inputs['prices']
        assert manifest['notes'] == inputs['notes']
        row, = csv.DictReader(StringIO(archive.read('main.csv').decode()))
        assert (row['ref'], row['notes'], row['price']) == (ref, 'Synthetic reward', '10')
        assert 'amount_ETH' not in row

    wide = requests.get(api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', identifier=identifier,
    ), params={'wide': 'true'})
    with ZipFile(BytesIO(wide.content)) as archive:
        row, = csv.DictReader(StringIO(archive.read('main.csv').decode()))
        assert row['amount_ETH'] == row['balance'] and row['cost_ETH'] == row['cost']


def test_annual_close_browser_gets(rotkehlchen_api_server: APIServer) -> None:
    """Unrelated sites must not be able to request a ledger or generate its archive."""
    identifier = _calculate(rotkehlchen_api_server, year=2024)['identifier']
    for url in (
        api_url_for(rotkehlchen_api_server, 'annualcloseresource', identifier=identifier),
        api_url_for(rotkehlchen_api_server, 'annualcloseexportresource', identifier=identifier),
    ):
        for request in (requests.get, requests.head):
            assert request(url, headers={
                'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'no-cors',
            }).status_code == HTTPStatus.FORBIDDEN
            assert request(url).status_code == HTTPStatus.OK


def test_annual_close_explicit_parent(rotkehlchen_api_server: APIServer) -> None:
    """Only the highest approved ID can seed or finalize another year's close."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    parent = _calculate(
        rotkehlchen_api_server,
        year=2024,
        policy='lower_of_cost',
        same_pool_swap='carry',
        prices=[_CLOSE_PRICE],
        **_OPENING,
    )
    assert parent['report']['pools'][0]['carry'] == '16'
    for parent_id in (parent['identifier'], parent['identifier'] + 100):
        assert_error_response(
            requests.put(url, json={'year': 2025, 'parent_id': parent_id}),
            contained_in_msg='approved close for the previous year',
        )

    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': parent['identifier']},
    )) == parent | {'approved': True}
    replacement = _calculate(rotkehlchen_api_server, year=2024)
    assert_error_response(
        requests.put(url, json={'year': 2026, 'parent_id': parent['identifier']}),
        contained_in_msg='approved close for the previous year',
    )
    assert _calculate(rotkehlchen_api_server, year=2025)['report']['pools'] == []
    with patch.object(engine, 'calculate', wraps=engine.calculate) as calculate:
        child = _calculate(rotkehlchen_api_server, year=2025, parent_id=parent['identifier'])
    assert calculate.call_args.kwargs['previous'] == parent['report']
    assert child['parent_id'] == parent['identifier']
    assert child['report']['pools'][0]['cost'] == '16'
    assert child['report']['positions'] == parent['report']['positions']

    def replace_parent_during_calculation(**kwargs: Any) -> dict[str, Any]:
        assert service.approve_revision(
            database=kwargs['database'], identifier=replacement['identifier'],
        ) == replacement | {'approved': True}
        return child['report']

    with patch.object(engine, 'calculate', side_effect=replace_parent_during_calculation):
        assert_error_response(
            requests.put(url, json={'year': 2025, 'parent_id': parent['identifier']}),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='parent is stale',
        )
    assert assert_proper_sync_response_with_result(requests.get(url))[0]['identifier'] == (
        child['identifier']
    )
    for response in (
            requests.put(url, json={'year': 2025, 'parent_id': parent['identifier']}),
            requests.post(url, json={'identifier': child['identifier']}),
    ):
        assert_error_response(
            response, status_code=HTTPStatus.CONFLICT, contained_in_msg='parent is stale',
        )
    assert _calculate(
        rotkehlchen_api_server, year=2025, parent_id=replacement['identifier'],
    )['report']['pools'] == []
    assert assert_proper_sync_response_with_result(requests.get(
        url, params={'identifier': child['identifier']},
    )) == child
    assert assert_proper_sync_response_with_result(requests.get(
        url, params={'identifier': parent['identifier']},
    )) == parent | {'approved': True}


def test_annual_close_adjusted_opening_validation(rotkehlchen_api_server: APIServer) -> None:
    """Only a complete, explicitly justified replacement can accompany an approved parent."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    parent = _calculate(rotkehlchen_api_server, year=2024)
    link = {'year': 2025, 'parent_id': parent['identifier']}
    reason = {'opening_change_reason': 'Fictional inventory recount'}
    inputs = link | _OPENING | reason
    assert_error_response(requests.put(url, json=inputs), contained_in_msg='approved close')
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': parent['identifier']},
    )) == parent | {'approved': True}
    for data, message in (
            (link | _OPENING, 'opening_change_reason'),
            (link | reason, 'opening_change_reason'),
            ({'year': 2025, **reason}, 'opening_change_reason'),
            ({'year': 2025, **reason, **_OPENING}, 'opening_change_reason'),
            (inputs | {'positions_csv': ' ', 'costs_csv': ''}, 'opening_change_reason'),
            (inputs | {'year': 2026}, 'approved close'),
            (inputs | {'parent_id': parent['identifier'] + 100}, 'approved close'),
            (inputs | {'allow_opening_rounding': 1}, 'allow_opening_rounding'),
            *(
                (inputs | {'opening_change_reason': value}, 'opening_change_reason')
                for value in (None, True, 123, ['test'], '', ' \n\t', 'x' * 2001)
            ),
            *(
                ({k: v for k, v in inputs.items() if k != field}, 'together')
                for field in ('positions_csv', 'costs_csv')
            ),
            *((inputs | {field: ' \t'}, 'together') for field in ('positions_csv', 'costs_csv')),
    ):
        response = requests.put(url, json=data)
        assert_error_response(response, contained_in_msg=message)
        assert response.headers['Cache-Control'] == 'no-store'
        assert reason['opening_change_reason'] not in response.text
    assert len(assert_proper_sync_response_with_result(requests.get(url))) == 1


def test_annual_close_adjusted_opening(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Compare opening inventory before replay and keep the original close immutable."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    parent = _calculate(
        rotkehlchen_api_server, year=2024, policy='lower_of_cost', prices=[_CLOSE_PRICE],
        positions_csv=(
            'location,address,protocol,asset,amount,eur cost basis,receipt_asset,receipt_amount\n'
            'kraken,sample,vault,ETH,2,10,BTC,10\nkraken,sample,,EUR,17,1,,\n'
        ),
        costs_csv=(
            'asset,avg cost,original avg cost,amount,depreciated\n'
            'ETH,10,10,2,false\nEUR,1,1,17,false\n'
        ),
    )
    parent_id = parent['identifier']
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': parent_id},
    )) == parent | {'approved': True}
    baseline = _calculate(rotkehlchen_api_server, year=2025, parent_id=parent_id)
    assert 'opening_changes' not in parent['report']
    assert 'opening_changes' not in baseline['report']
    assert baseline['report']['positions'] == parent['report']['positions']
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.api.server')
    caplog.set_level(TRACE, logger='rotkehlchen.db.drivers.sqlite')
    inputs = {
        'year': 2025, 'parent_id': parent_id, 'compare_to': baseline['identifier'],
        'opening_change_reason': (reason := 'Fictional private opening correction'),
        'positions_csv': (
            'location,address,protocol,asset,amount,eur cost basis,memo\n'
            'kraken,sample,vault,ETH,3,9,fictional-private-column\nkraken,sample,,BTC,1,4,\n'
        ),
        'costs_csv': (
            'asset,avg cost,original avg cost,amount,depreciated\n'
            'ETH,9,9,3,false\nBTC,4,4,1,false\n'
        ),
        'adjustments_csv': (
            _ADJUSTMENTS_HEADER + '1735689601,kraken,sample,,BTC,1,in,4,manual,neutral,Test'
        ),
    }
    response = requests.put(url, json=inputs)
    assert_error_response(response, contained_in_msg='Unexpected columns')
    assert 'fictional-private-column' not in response.text
    assert len(assert_proper_sync_response_with_result(requests.get(url))) == 2
    inputs['positions_csv'] = (
        'location,address,protocol,asset,amount,eur cost basis\n'
        'kraken,sample,vault,ETH,3,9\nkraken,sample,,BTC,1,4\n'
    )
    draft = _calculate(rotkehlchen_api_server, async_query=True, **inputs)
    assert draft['inputs'] == inputs and draft['parent_id'] == parent_id
    assert draft['total_pnl'] == draft['report']['event_pnl'] == '0'
    opening = draft['report']['opening_changes']
    assert opening['revision_id'] == parent_id
    assert opening['changed_pools'] == opening['changed_positions'] == 3
    assert opening['carry'] == '-2'  # 31 EUR opening less 33 EUR approved carry.
    assert opening['changes'] == [
        {'kind': 'asset', 'name': 'BTC', 'change': 'added', 'amount': '1',
         'carry': '4', 'outstanding': '0'},
        {'kind': 'asset', 'name': 'ETH', 'change': 'updated', 'amount': '1',
         'carry': '11', 'outstanding': '-4'},
        {'kind': 'asset', 'name': 'EUR', 'change': 'removed', 'amount': '-17',
         'carry': '-17', 'outstanding': '0'},
    ]
    added, updated, removed = opening['positions']
    assert added['after_amount'] == '1' and 'before_amount' not in added
    assert updated == {
        'location': 'kraken', 'address': 'sample', 'protocol': 'vault', 'pool': 'ETH',
        'asset': 'ETH', 'before_amount': '2', 'before_receipt_asset': 'BTC',
        'before_receipt_amount': '10', 'after_amount': '3', 'after_receipt_asset': '',
        'after_receipt_amount': '',
    }
    assert removed['before_amount'] == '17' and 'after_amount' not in removed
    comparison = draft['report']['comparison']
    assert comparison['revision_id'] == baseline['identifier']
    assert comparison['positions'] == [added | {'after_amount': '2'}, updated, removed]
    selection = {'identifier': draft['identifier']}
    response = requests.post(url, json=selection)
    assert response.headers['Cache-Control'] == 'no-store'
    assert assert_proper_sync_response_with_result(response) == draft | {'approved': True}
    for detail in (parent, draft):
        response = requests.get(url, params={'identifier': detail['identifier']})
        assert response.headers['Cache-Control'] == 'no-store'
        assert assert_proper_sync_response_with_result(response) == detail | {'approved': True}
    response = requests.get(api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', **selection,
    ))
    assert response.status_code == HTTPStatus.OK
    assert response.headers['Cache-Control'] == 'no-store'
    with ZipFile(BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['opening'] == 'adjusted_parent'
        assert manifest['opening_change_reason'] == reason
        assert manifest['opening_changes'] == {
            'revision_id': parent_id, 'changed_pools': 3, 'changed_positions': 3, 'carry': '-2',
        }
        changes = csv.DictReader(StringIO(archive.read('opening_changes.csv').decode()))
        assert list(changes) == opening['changes']
        positions = csv.DictReader(StringIO(archive.read('opening_position_changes.csv').decode()))
        assert list(positions)[1] == updated
        assert all(b'fictional-private-column' not in archive.read(f) for f in archive.namelist())
    assert reason not in caplog.text and 'fictional-private-column' not in caplog.text
    assert 'result=redacted' in caplog.text and 'json_data=redacted' in caplog.text
    child = _calculate(rotkehlchen_api_server, year=2026, parent_id=draft['identifier'])
    assert child['inputs'] == {'year': 2026, 'parent_id': draft['identifier']}
    assert 'opening_changes' not in child['report']
    assert child['report']['positions'] == draft['report']['positions']
    assert all('receipt_asset' not in row for row in child['report']['positions'])
    assert {row['asset']: row['carry'] for row in child['report']['pools']} == {
        'BTC': '8', 'ETH': '27',
    }


def test_annual_close_adjusted_opening_rounding(rotkehlchen_api_server: APIServer) -> None:
    """Changing custody alone still needs reconciliation and a current approved parent."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    parent = _calculate(rotkehlchen_api_server, year=2024, **_OPENING)
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': parent['identifier']},
    )) == parent | {'approved': True}
    inputs = {
        **_OPENING, 'year': 2025, 'parent_id': parent['identifier'],
        'opening_change_reason': 'x' * 2000,
        'positions_csv': _OPENING['positions_csv'].replace('sample', 'other'),
        'costs_csv': _OPENING['costs_csv'].replace('2,false', '2.000001,false'),
    }
    strict = _calculate(rotkehlchen_api_server, **inputs)
    assert_error_response(
        requests.post(url, json={'identifier': strict['identifier']}),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='blocking issues',
    )
    inputs['allow_opening_rounding'] = True
    draft = _calculate(rotkehlchen_api_server, **inputs)
    assert draft['inputs'] == inputs
    assert any(
        'rounding' in issue['message'] and not issue['blocking']
        for issue in draft['report']['issues']
    )
    changes = draft['report']['opening_changes']
    assert changes['carry'] == '0' and changes['changed_pools'] == 1
    assert changes['changed_positions'] == 2
    assert changes['changes'] == [{
        'kind': 'asset', 'name': 'ETH', 'change': 'updated',
        'amount': '0', 'carry': '0', 'outstanding': '0',
    }]
    assert {row['address'] for row in changes['positions']} == {'sample', 'other'}
    replacement = _calculate(rotkehlchen_api_server, year=2024)
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': replacement['identifier']},
    )) == replacement | {'approved': True}
    for response in (
            requests.put(url, json=inputs),
            requests.post(url, json={'identifier': draft['identifier']}),
    ):
        assert_error_response(
            response, status_code=HTTPStatus.CONFLICT, contained_in_msg='parent is stale',
        )


def test_annual_close_stale_ancestor(rotkehlchen_api_server: APIServer) -> None:
    """Replacing a close affects every linked later year, up to an independent opening."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')

    def approved(**inputs: Any) -> dict[str, Any]:
        draft = _calculate(rotkehlchen_api_server, **inputs)
        return assert_proper_sync_response_with_result(requests.post(
            url, json={'identifier': draft['identifier']},
        ))

    first = approved(year=2023, **_OPENING)
    second = approved(year=2024, parent_id=first['identifier'])
    next_inputs = {'year': 2025, 'parent_id': second['identifier']}
    pending = _calculate(rotkehlchen_api_server, **next_inputs)
    replacement = approved(year=2023)
    for response in (
            requests.put(url, json=next_inputs),
            requests.post(url, json={'identifier': pending['identifier']}),
    ):
        assert_error_response(
            response, status_code=HTTPStatus.CONFLICT, contained_in_msg='2023',
        )
    assert assert_proper_sync_response_with_result(requests.get(
        url, params={'identifier': second['identifier']},
    )) == second
    revised = approved(year=2024, parent_id=replacement['identifier'])
    assert approved(year=2025, parent_id=revised['identifier'])['report']['pools'] == []
    independent = approved(year=2026, **_OPENING)
    approved(year=2023)
    assert approved(year=2027, parent_id=independent['identifier'])['report']['positions'] == (
        independent['report']['positions']
    )


def test_annual_close_broken_ancestor_link(rotkehlchen_api_server: APIServer) -> None:
    """Damage to an older link must not silently turn its opening into an independent one."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    parent_ids: list[int] = []
    for year in range(2022, 2025):
        draft = _calculate(
            rotkehlchen_api_server,
            year=year,
            **({'parent_id': parent_ids[-1]} if parent_ids else {}),
        )
        parent_ids.append(draft['identifier'])
        assert assert_proper_sync_response_with_result(requests.post(
            url, json={'identifier': draft['identifier']},
        ))['approved']

    inputs = {'year': 2025, 'parent_id': parent_ids[-1]}
    pending = _calculate(rotkehlchen_api_server, **inputs)
    with rotkehlchen_api_server.rest_api.rotkehlchen.data.db.user_write() as cursor:
        cursor.execute(
            'UPDATE annual_close_revisions SET parent_id=NULL WHERE identifier=?',
            (parent_ids[1],),
        )
    for response in (
            requests.put(url, json=inputs),
            requests.post(url, json={'identifier': pending['identifier']}),
    ):
        assert_error_response(
            response, status_code=HTTPStatus.CONFLICT, contained_in_msg='saved summary',
        )


def test_annual_close_stale_history(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    draft = _calculate(rotkehlchen_api_server, year=2024, principal_protocols=['test-pool'])
    assert draft['report']['history_digest']
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=make_evm_event(
                Timestamp(1704067200), HistoryEventType.RECEIVE, notes='Late receipt',
            ),
        )
    with patch.object(engine, 'history_digest', wraps=engine.history_digest) as digest:
        assert_error_response(
            requests.post(url, json=(selection := {'identifier': draft['identifier']})),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='History has changed',
        )
    digest.assert_called_once_with(
        database=database, year=2024, principal_protocols=frozenset({'test-pool'}),
        include_payments=False, version=engine.HISTORY_VERSION,
    )
    assert assert_proper_sync_response_with_result(requests.get(url, params=selection)) == draft


def test_annual_close_approval_guards(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    blocked = _calculate(rotkehlchen_api_server, year=2024, **{
        **_OPENING, 'costs_csv': _OPENING['costs_csv'].replace('2,false', '3,false'),
    })
    assert blocked['issue_count'] == len(blocked['report']['issues']) > 0
    assert any(issue['blocking'] for issue in blocked['report']['issues'])
    assert_error_response(
        requests.post(url, json=(selection := {'identifier': blocked['identifier']})),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='blocking issues',
    )
    assert assert_proper_sync_response_with_result(requests.get(url, params=selection)) == blocked
    with patch.object(engine, 'calculate', return_value=blocked['report'] | {'error': 'failed'}):
        assert_error_response(
            requests.put(url, json={'year': 2024}),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='calculation failed',
        )
    assert_error_async_response(
        wait_for_async_task(rotkehlchen_api_server, assert_ok_async_response(requests.put(
            url,
            json={'year': 2024, 'async_query': True, 'costs_csv': 'bad', 'positions_csv': 'bad'},
        ))),
        contained_in_msg='Missing columns',
    )
    assert len(assert_proper_sync_response_with_result(requests.get(url))) == 1


def test_annual_close_concurrent_approval(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    report = _calculate(rotkehlchen_api_server, year=2024)['report']
    report['issues'] = [{'ref': 'test', 'message': 'Advisory only', 'blocking': False}]
    with patch.object(engine, 'calculate', return_value=report):
        draft = _calculate(rotkehlchen_api_server, year=2024)

    selection = {'identifier': draft['identifier']}
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(requests.post, url, json=selection) for _ in range(2)]
        success, conflict = sorted(
            (future.result(timeout=10) for future in futures),
            key=lambda response: response.status_code,
        )
    assert assert_proper_sync_response_with_result(success) == draft | {'approved': True}
    assert_error_response(
        conflict,
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='already approved',
    )


@contextmanager
def _pause_revision_write() -> Generator[Event]:
    verified, resume = Event(), Event()
    revision_write = service._revision_write

    @contextmanager
    def pause_before_write(database: DBHandler, access: object) -> Generator[DBCursor]:
        verified.set()
        assert resume.wait(timeout=10)
        with revision_write(database, access) as cursor:
            yield cursor

    with patch.object(service, '_revision_write', pause_before_write):
        try:
            yield verified
        finally:
            resume.set()


@pytest.mark.parametrize('reenable', [False, True])
def test_annual_close_disable_during_approval(
        rotkehlchen_api_server: APIServer,
        reenable: bool,
) -> None:
    """Disable after checking the frozen draft but before opening the approval transaction."""
    server = rotkehlchen_api_server
    url = api_url_for(server, 'annualcloseresource')
    draft = _calculate(server, year=2024)
    selection = {'identifier': draft['identifier']}
    with ThreadPoolExecutor(max_workers=1) as executor:
        with _pause_revision_write() as verified:
            approval = executor.submit(requests.post, url, json=selection)
            assert verified.wait(timeout=10)
            _set_annual_close(server, False)
            if reenable:
                _set_annual_close(server, True)
        assert_error_response(
            approval.result(timeout=10), status_code=HTTPStatus.NOT_FOUND,
            contained_in_msg='Annual close is disabled',
        )

    if not reenable:
        _set_annual_close(server, True)
    assert assert_proper_sync_response_with_result(requests.get(url, params=selection)) == draft
    assert assert_proper_sync_response_with_result(requests.post(
        url, json=selection,
    )) == draft | {'approved': True}


@pytest.mark.parametrize('approve', [False, True])
def test_annual_close_wal_disable(rotkehlchen_api_server: APIServer, approve: bool) -> None:
    """A WAL reader can see the previous opt-in while the disable is still uncommitted."""
    server = rotkehlchen_api_server
    database = server.rest_api.rotkehlchen.data.db
    url = api_url_for(server, 'annualcloseresource')
    draft = _calculate(server, year=2024)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with _pause_revision_write() as verified:
            with database.user_write() as cursor:
                database.set_settings(cursor, ModifiableDBSettings(annual_close_enabled=False))
                assert database.get_setting(cursor, 'annual_close_enabled') is False
                operation = executor.submit(
                    requests.post if approve else requests.put,
                    url,
                    json={'identifier': draft['identifier']} if approve else {'year': 2024},
                )
                assert verified.wait(timeout=10)
            _set_annual_close(server, True)
        assert_error_response(
            operation.result(timeout=10), status_code=HTTPStatus.NOT_FOUND,
            contained_in_msg='Annual close is disabled',
        )

    summaries = assert_proper_sync_response_with_result(requests.get(url))
    assert len(summaries) == 1 and summaries[0]['approved'] is False


def test_annual_close_superseded_draft(rotkehlchen_api_server: APIServer) -> None:
    """A later approval supersedes older drafts without rewriting any revision."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    old, new = [_calculate(rotkehlchen_api_server, year=2024) for _ in range(2)]
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': new['identifier']},
    )) == new | {'approved': True}
    for draft, message in ((old, 'newer revision'), (new, 'already approved')):
        assert_error_response(
            requests.post(url, json={'identifier': draft['identifier']}),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg=message,
        )
    assert assert_proper_sync_response_with_result(requests.get(
        url, params={'identifier': old['identifier']},
    )) == old


def test_compare_annual_revisions(rotkehlchen_api_server: APIServer) -> None:
    first = _calculate(rotkehlchen_api_server, year=2024, **_OPENING)
    valuation = _calculate(
        rotkehlchen_api_server,
        year=2024,
        policy='annual_reset',
        prices=[_CLOSE_PRICE],
        compare_to=(identifier := first['identifier']),
        **_OPENING,
    )
    comparison = valuation['report']['comparison']
    assert comparison['first_change'] is None
    assert comparison['total_pnl'] == '-4'
    assert comparison['revision_id'] == identifier
    assert comparison['changed_pools'] == 1
    assert comparison['changed_categories'] == 0
    assert comparison['changes'] == [{
        'kind': 'asset', 'name': 'ETH', 'change': 'updated', 'amount': '0', 'cost': '0',
        'loss': '4', 'reversal': '0', 'carry': '-4', 'outstanding': '4', 'event_pnl': '0',
        'opening_amount': '0', 'opening_cost': '0', 'acquired_amount': '0', 'acquired_cost': '0',
        'disposed_amount': '0', 'disposed_cost': '0',
        'before_price': '', 'before_price_source': '',
        'after_price': '8', 'after_price_source': 'Manual: Closing price',
    }]
    changed = _calculate(
        rotkehlchen_api_server,
        year=2024,
        compare_to=identifier,
        adjustments_csv=(
            _ADJUSTMENTS_HEADER + '1704067201,kraken,sample,,ETH,1,in,9,gift,income,Gift'
        ),
        **_OPENING,
    )
    assert (delta := changed['report']['comparison'])['total_pnl'] == '9'
    assert delta['first_change'] == changed['report']['journal'][1]['ref']
    assert delta['changed_categories'] == 1
    response = requests.get(api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', identifier=changed['identifier'],
    ))
    with ZipFile(BytesIO(response.content)) as archive:
        rows = list(csv.DictReader(StringIO(archive.read('changes.csv').decode())))
        assert rows[0]['acquired_amount'] == '1' and rows[0]['acquired_cost'] == '9'
        assert [(row['name'], row['change'], row['pnl']) for row in rows] == [
            ('ETH', 'updated', ''), ('gift', 'added', '9'),
        ]
        assert json.loads(archive.read('manifest.json'))['comparison']['total_pnl'] == '9'

    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    assert_error_response(
        requests.put(url, json={'year': 2025, 'compare_to': identifier}),
        status_code=HTTPStatus.BAD_REQUEST,
        contained_in_msg='existing revision of the same year',
    )
    assert assert_proper_sync_response_with_result(
        requests.get(url, params={'identifier': identifier}),
    ) == first
    _replace_report(rotkehlchen_api_server, changed, comparison=delta | {'total_pnl': '900'})
    assert_error_response(
        requests.post(url, json={'identifier': changed['identifier']}),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='changed since calculation',
    )
    assert_error_response(
        requests.put(url, json={'year': 2024, 'compare_to': changed['identifier']}),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='changed since calculation',
    )
    _replace_report(rotkehlchen_api_server, changed)
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': changed['identifier']},
    )) == changed | {'approved': True}


def test_annual_close_snapshot_integrity(rotkehlchen_api_server: APIServer) -> None:
    """A changed receipt or a fabricated prior loss can still satisfy all carrying equations."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    draft = _calculate(
        rotkehlchen_api_server,
        year=2024,
        positions_csv=(
            'location,address,protocol,asset,amount,eur cost basis,receipt_asset,receipt_amount\n'
            'kraken,sample,vault,ETH,2,10,BTC,10\n'
        ),
        costs_csv='asset,avg cost,original avg cost,amount,depreciated\nETH,10,10,2,false\n',
        prices=[_CLOSE_PRICE],
    )
    selection = {'identifier': (identifier := draft['identifier'])}
    report = draft['report']
    assert draft['issue_count'] == 0
    assert '_snapshot_checksum' not in report
    assert (position := report['positions'][0])['receipt_amount'] == '10'
    assert (pool := report['pools'][0])['carry'] == '20'
    with patch.object(service, 'ts_now', return_value=draft['created_at']):
        duplicate = _calculate(rotkehlchen_api_server, **draft['inputs'])
    assert duplicate['report'] == report
    with database.conn.read_ctx() as cursor:
        inputs_json, report_json = cursor.execute(
            'SELECT inputs_json, report_json FROM annual_close_revisions WHERE identifier=?',
            (identifier,),
        ).fetchone()
        other_report = cursor.execute(
            'SELECT report_json FROM annual_close_revisions WHERE identifier=?',
            (duplicate['identifier'],),
        ).fetchone()[0]

    def store(inputs: str, saved_report: str) -> None:
        with database.user_write() as cursor:
            cursor.execute(
                'UPDATE annual_close_revisions SET inputs_json=?, report_json=? '
                'WHERE identifier=?',
                (inputs, saved_report, identifier),
            )

    stored = json.loads(report_json)
    assert stored.keys() - report.keys() == {'_snapshot_checksum'}
    changes = (
        (inputs_json, json.dumps(stored | {
            'positions': [position | {'receipt_amount': '999'}],
        }, separators=(',', ':')), 'receipt quantities'),
        (inputs_json, json.dumps(stored | {
            'pools': [pool | {
                'outstanding': '400', 'original_avg_cost': '210', 'depreciated': True,
            }],
        }, separators=(',', ':')), 'exceeds the opening loss'),
        (inputs_json.replace('Closing price', 'Edited price'), report_json, 'inputs changed'),
        (inputs_json, json.dumps(report, separators=(',', ':')), 'changed since calculation'),
        (inputs_json, other_report, 'changed since calculation'),
        (inputs_json, report_json.replace('{"', '{ "', 1), 'changed since calculation'),
    )
    for approved in (False, True):
        if approved:
            assert assert_proper_sync_response_with_result(requests.post(
                url, json=selection,
            )) == draft | {'approved': True}
        for inputs, saved_report, message in changes:
            store(inputs, saved_report)
            assert_error_response(
                requests.put(url, json={'year': 2025, 'parent_id': identifier}) if approved else
                requests.post(url, json=selection),
                status_code=HTTPStatus.CONFLICT,
                contained_in_msg=message,
            )
        store(inputs_json, report_json)
    child = _calculate(rotkehlchen_api_server, year=2025, parent_id=identifier)
    assert child['report']['positions'] == [position]
    store(inputs_json, other_report)
    assert_error_response(
        requests.post(url, json={'identifier': child['identifier']}),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='changed since calculation',
    )
    store(inputs_json, report_json)
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': child['identifier']},
    )) == child | {'approved': True}


def test_annual_close_receipt_units_override() -> None:
    """Receipt unit changes require a decision for a specific event."""
    schema = AnnualCloseCalculateSchema()
    payload = {
        'year': 2024,
        'overrides': [{'ref': 'test:1', 'treatment': 'receipt_units', 'reason': 'Credit shares'}],
        'overrides_csv': 'ref,treatment,reason\ntest:2,receipt_units,Return shares\n',
        'rules': [_RULE],
    }
    assert schema.load(payload) == payload | {'async_query': False}

    with pytest.raises(ValidationError, match='Must be one of'):
        schema.load({'year': 2024, 'rules': [_RULE | {'treatment': 'receipt_units'}]})
    with pytest.raises(ValidationError, match='Unknown field'):
        schema.load({'year': 2024, 'settlements': [_SETTLEMENT | {'treatment': 'receipt_units'}]})


def test_annual_close_receipt_movements(rotkehlchen_api_server: APIServer) -> None:
    """Reconcile a deposit and partial redemption with multiple journal refs in one second."""
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    history = DBHistoryEvents(database)
    with database.user_write() as cursor:
        for event in (
                grant := make_evm_event(
                    (start := Timestamp(1704067200)), HistoryEventType.RECEIVE,
                    amount='2', event_subtype=HistoryEventSubType.GRANT,
                ),
                make_evm_event(
                    start, HistoryEventType.DEPOSIT, '2', HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
                    tx_ref=grant.tx_ref, sequence_index=1, counterparty='vault',
                ),
                make_evm_event(
                    start, HistoryEventType.RECEIVE, '10', HistoryEventSubType.RECEIVE_WRAPPED,
                    asset=A_WETH, tx_ref=grant.tx_ref, sequence_index=2, counterparty='vault',
                ),
                burn := make_evm_event(
                    (later := Timestamp(start + 1)), HistoryEventType.SPEND,
                    '4', HistoryEventSubType.RETURN_WRAPPED, asset=A_WETH, counterparty='vault',
                ),
                make_evm_event(
                    later, HistoryEventType.WITHDRAWAL, '1', HistoryEventSubType.REDEEM_WRAPPED,
                    tx_ref=burn.tx_ref, sequence_index=1, counterparty='vault',
                ),
        ):
            assert history.add_history_event(write_cursor=cursor, event=event) is not None

    draft = _calculate(
        rotkehlchen_api_server,
        year=2024,
        principal_protocols=['vault'],
        prices=[_CLOSE_PRICE | {'timestamp': ts} for ts in (start, later, 1735689600)],
    )
    assert draft['report']['issues'] == []
    assert [row['receipt_amount'] for row in draft['report']['positions'] if row['protocol']] == [
        '6',
    ]
    assert assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'annualcloseresource'),
        json={'identifier': draft['identifier']},
    )) == draft | {'approved': True}


def test_annual_close_journal_chronology(rotkehlchen_api_server: APIServer) -> None:
    """Journal refs must be unique and timestamps nondecreasing within the UTC year."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    draft = _calculate(
        rotkehlchen_api_server,
        year=2024,
        adjustments_csv=(
            f'{_ADJUSTMENTS_HEADER}'
            '1704067201,kraken,sample,,ETH,1,in,13,receipt,neutral,Deposit\n'
            '1704067202,kraken,sample,,ETH,1,out,12,fee,expense,Payment\n'
        ),
        **_OPENING,
    )
    first, second, last = draft['report']['journal']
    for index, field, value, message in (
            (1, 'ref', first['ref'], 'journal reference'),
            (2, 'ref', '  ', 'journal reference'),
            (0, 'timestamp', 1704067199, 'timestamp'),
            (2, 'timestamp', 1735689600, 'timestamp'),
            (2, 'timestamp', 1704067200, 'timestamp'),
            (2, 'timestamp', str(last['timestamp']), 'timestamp'),
    ):
        journal = [first.copy(), second.copy(), last.copy()]
        journal[index][field] = value
        _replace_report(rotkehlchen_api_server, draft, journal=journal)
        assert_error_response(
            requests.post(url, json={'identifier': draft['identifier']}),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg=message,
        )


def test_annual_close_surrogates(rotkehlchen_api_server: APIServer) -> None:
    """Reject lone UTF-16 surrogates before the engine or any CSV or manifest processing."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    with patch.object(engine, 'calculate') as calculate:
        for inputs in (
                {'notes': 'memo\ud800'},
                {'prices': [_CLOSE_PRICE | {'reason': '\udc00price'}]},
                {'adjustments_csv': _ADJUSTMENTS_HEADER + '\udfff'},
        ):
            assert_error_response(
                requests.put(url, json={'year': 2024, **inputs}),
                status_code=HTTPStatus.BAD_REQUEST,
                contained_in_msg='valid Unicode',
            )
        calculate.assert_not_called()
    assert assert_proper_sync_response_with_result(requests.get(url)) == []


def test_annual_close_reset_policy(rotkehlchen_api_server: APIServer) -> None:
    """A partial recovery clears the prior write-down under the annual reset policy."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    parent = _calculate(
        rotkehlchen_api_server,
        year=2024,
        policy='annual_reset',
        prices=[_CLOSE_PRICE],
        **_OPENING,
    )
    assert parent['policy'] == 'annual_reset'
    assert parent['report']['pools'][0]['outstanding'] == '4'
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': parent['identifier']},
    )) == parent | {'approved': True}
    draft = _calculate(
        rotkehlchen_api_server,
        year=2025,
        policy='annual_reset',
        parent_id=parent['identifier'],
        prices=[_CLOSE_PRICE | {'timestamp': 1767225600, 'price': '9'}],
    )
    assert (pool := draft['report']['pools'][0])['carry'] == '18'
    assert pool['avg_cost'] == pool['original_avg_cost'] == '9'
    assert pool['reversal'] == '2'
    assert pool['outstanding'] == '0'
    # These amounts reconcile under lower_of_cost, but would retain a prior-year loss.
    _replace_report(
        rotkehlchen_api_server, draft,
        pools=[pool | {'original_avg_cost': '10', 'outstanding': '2', 'depreciated': True}],
    )
    assert_error_response(
        requests.post(url, json={'identifier': draft['identifier']}),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='pool totals',
    )
    _replace_report(rotkehlchen_api_server, draft)
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': draft['identifier']},
    )) == draft | {'approved': True}


def test_annual_close_tampered_inventory(rotkehlchen_api_server: APIServer) -> None:
    """A changed position, intermediate journal balance or pool must prevent approval."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    draft = _calculate(
        rotkehlchen_api_server,
        year=2024,
        policy='lower_of_cost',
        prices=[_CLOSE_PRICE],
        adjustments_csv=(
            f'{_ADJUSTMENTS_HEADER}'
            '1704067201,kraken,sample,,ETH,1,in,13,receipt,neutral,Deposit\n'
            '1704067202,kraken,sample,,ETH,1,out,12,fee,expense,Payment\n'
        ),
        **_OPENING,
    )
    assert draft['issue_count'] == 0
    selection = {'identifier': draft['identifier']}
    report = draft['report']
    assert report['pools'][0]['outstanding'] == '6'

    for key, index, field, value in (
            ('positions', 0, 'amount', '3'), ('positions', 0, 'amount', '-2'),
            ('positions', 0, 'pool', 'BTC'), ('positions', 0, 'address', 'other'),
            ('pools', 0, 'amount', '3'), ('pools', 0, 'cost', '23'),
            ('pools', 0, 'avg_cost', '9'), ('pools', 0, 'original_avg_cost', '10'),
            ('pools', 0, 'carry', '15'), ('pools', 0, 'outstanding', '5'),
            ('pools', 0, 'outstanding', '-1'), ('pools', 0, 'depreciated', False),
            ('pools', 0, 'price', 'NaN'), ('pools', 0, 'price', '7'),
            ('journal', 0, 'balance', '3'),
            ('journal', 1, 'cost', '34'), ('journal', 1, 'amount', '0'),
            ('journal', 1, 'price', '-13'), ('journal', 2, 'balance', '3'),
            ('journal', 2, 'cost', '23'), ('journal', 2, 'basis', '10'),
    ):
        rows = [row.copy() for row in report[key]]
        rows[index][field] = value
        _replace_report(rotkehlchen_api_server, draft, **{key: rows})
        assert_error_response(
            requests.post(url, json=selection),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='report',
        )

    corruptions: tuple[dict[str, Any], ...] = (
            {'positions': report['positions'] * 2}, {'pools': report['pools'] * 2},
            {'pool_custody': True}, {'positions': []},
    )
    for changes in corruptions:
        _replace_report(rotkehlchen_api_server, draft, **changes)
        assert_error_response(
            requests.post(url, json=selection),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='report',
        )

    _replace_report(rotkehlchen_api_server, draft)
    assert assert_proper_sync_response_with_result(requests.post(
        url, json=selection,
    )) == draft | {'approved': True}

    # A damaged approved parent must not be used to seed a different year.
    _replace_report(rotkehlchen_api_server, draft, positions=[])
    assert_error_response(
        requests.put(url, json={'year': 2025, 'parent_id': draft['identifier']}),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='report',
    )
    assert len(assert_proper_sync_response_with_result(requests.get(url))) == 1


@pytest.mark.parametrize('pool_custody', [False, True])
def test_annual_close_fractional_rollover(
        rotkehlchen_api_server: APIServer,
        pool_custody: bool,
) -> None:
    """Exact EUR totals survive repeated thirds and a reversal, with either custody policy."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    draft = _calculate(
        rotkehlchen_api_server,
        year=2024,
        pool_custody=pool_custody,
        mappings=[{'asset': 'BTC', 'pool': 'ETH'}],
        adjustments_csv=(
            f'{_ADJUSTMENTS_HEADER}'
            '1704067201,kraken,sample,,ETH,1,in,1,receipt,neutral,First\n'
            '1704067202,kraken,sample,,BTC,2,in,0,receipt,neutral,Second\n'
        ),
        policy='lower_of_cost',
        prices=[_CLOSE_PRICE | {'price': '0.25'}],
    )
    assert len(draft['report']['positions']) == (1 if pool_custody else 2)
    assert FVal(draft['report']['pools'][0]['original_avg_cost']) * 3 != 1
    assert draft['report']['loss'] == '0.25'
    for year in (2025, 2026):
        assert assert_proper_sync_response_with_result(requests.post(
            url, json={'identifier': draft['identifier']},
        )) == draft | {'approved': True}
        draft = _calculate(
            rotkehlchen_api_server,
            year=year,
            parent_id=draft['identifier'],
            pool_custody=pool_custody,
            policy='lower_of_cost',
            prices=[_CLOSE_PRICE | {'timestamp': 1767225600 if year == 2025 else 1798761600}],
        )
        assert draft['report']['reversal'] == ('0.25' if year == 2025 else '0')
        assert draft['report']['pools'][0]['carry'] == '1'
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': draft['identifier']},
    )) == draft | {'approved': True}


def test_annual_close_transfer_and_disposal(rotkehlchen_api_server: APIServer) -> None:
    """Keep the exact opening total when a rounded CSV rate precedes a full disposal."""
    draft = _calculate(
        rotkehlchen_api_server,
        year=2024,
        positions_csv=(
            'location,address,asset,amount,eur cost basis\n'
            'kraken,sample,ETH,3,0.333333333333333333\n'
        ),
        costs_csv=(
            'asset,avg cost,original avg cost,amount,depreciated,carry,outstanding\n'
            'ETH,0.333333333333333333,0.333333333333333333,3,false,1,0\n'
        ),
        adjustments_csv=(
            f'{_ADJUSTMENTS_HEADER.strip()},to_location,to_address\n'
            '1704067201,kraken,sample,,ETH,3,transfer,,move,transfer,Move,kraken,other\n'
            '1704067202,kraken,other,,ETH,3,in,1,receipt,income,Duplicate,,\n'
            '1704067203,kraken,other,,ETH,3,out,2,sale,payment,Sale,,\n'
        ),
        rules=[{
            'category': 'receipt', 'contains': 'Duplicate', 'treatment': 'exclude',
            'reason': 'Already booked',
        }],
    )
    assert draft['issue_count'] == 0
    assert draft['report']['positions'] == []
    assert [row['cost'] for row in draft['report']['journal']] == ['1', '1', '1', '0']
    assert assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'annualcloseresource'),
        json={'identifier': (identifier := draft['identifier'])},
    )) == draft | {'approved': True}

    # A full disposal leaves a zero row in the cost schedule but no inventory to seed.
    linked = _calculate(rotkehlchen_api_server, year=2025, parent_id=identifier)['report']
    response = requests.get(api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', identifier=identifier,
    ))
    assert response.status_code == HTTPStatus.OK
    with ZipFile(BytesIO(response.content)) as archive:
        assert linked == _calculate(
            rotkehlchen_api_server,
            year=2025,
            positions_csv=archive.read('location_sums.csv').decode(),
            costs_csv=archive.read('cost_data.csv').decode(),
        )['report']
    assert linked['opening_costs'] == [{
        'asset': 'ETH', 'amount': '0', 'avg_cost': '0', 'original_avg_cost': '0',
        'depreciated': False,
    }]
    assert linked['journal'] == linked['positions'] == linked['pools'] == []
    assert linked['total_pnl'] == '0'


def test_annual_close_inconsistent_report(rotkehlchen_api_server: APIServer) -> None:
    """Even a damaged stored draft must pass all checks before the one-way approval."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    draft = _calculate(rotkehlchen_api_server, year=2024, **_OPENING)
    selection = {'identifier': draft['identifier']}
    corruptions: tuple[dict[str, Any], ...] = (
            {'event_pnl': 'NaN'}, {'total_pnl': 'Infinity'}, {'loss': 'bad'},
            {'reversal': '-1', 'total_pnl': '-1'}, {'total_pnl': '1'},
            {'event_pnl': '1', 'total_pnl': '1'}, {'settlements': None}, {'history_digest': ''},
            {'issues': [{'ref': 'test', 'message': 'Missing flag'}]}, {'error': 'failed'},
            {'journal': []}, {'journal': [{'category': 'opening', 'pnl': '1'}]},
            {'journal': [{'category': 'opening', 'pnl': 'NaN'}]},
    )
    for changes in corruptions:
        _replace_report(rotkehlchen_api_server, draft, **changes)
        assert_error_response(
            requests.post(url, json=selection),
            status_code=HTTPStatus.CONFLICT,
            contained_in_msg='report',
        )
    export_url = api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', identifier=draft['identifier'],
    )
    for inputs, report, message in (
            ('{}', json.dumps(draft['report']), 'differs from the saved summary'),
            ('{', json.dumps(draft['report']), 'Cannot read the saved annual close inputs'),
            (json.dumps(draft['inputs']), '{', 'Cannot read the saved annual close report'),
    ):
        with database.user_write() as cursor:
            cursor.execute(
                'UPDATE annual_close_revisions SET inputs_json=?, report_json=? '
                'WHERE identifier=?',
                (inputs, report, draft['identifier']),
            )
        for response in (
                requests.get(url, params=selection),
                requests.post(url, json=selection),
                requests.get(export_url),
        ):
            assert_error_response(
                response, status_code=HTTPStatus.CONFLICT, contained_in_msg=message,
            )
    assert assert_proper_sync_response_with_result(requests.get(url))[0]['approved'] is False


@pytest.mark.parametrize('revocation', [
    'disabled', 'error', 'reenabled', 'unloaded', 'closed_db', 'shutdown',
])
def test_annual_close_revoked_task_outcome(
        rotkehlchen_api_server: APIServer,
        revocation: str,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner consumes a disabled outcome even when the result was ready before revocation."""
    server = rotkehlchen_api_server
    rest_api = server.rest_api
    owner = {rest.CLIENT_ID_HEADER: 'annual-owner'}
    private = 'fictional-private-reference'
    inputs: dict[str, Any] = {'year': 2024, 'async_query': True}
    if revocation == 'error':
        inputs['settlements'] = [_SETTLEMENT | {'ref': private}]
    else:
        inputs['adjustments_csv'] = (
            f'{_ADJUSTMENTS_HEADER}1704067201,kraken,sample,,ETH,1,in,8,repair,income,{private}\n'
        )
    task_id = assert_ok_async_response(requests.put(
        api_url_for(server, 'annualcloseresource'), json=inputs, headers=owner,
    ))
    wait_for_async_tasks(server, [task_id], headers=owner)
    ready = rest_api.task_results[task_id]
    if revocation == 'error':
        assert private in ready.message
    else:
        assert ready.result['report']['journal'][0]['notes'] == private

    url = api_url_for(server, 'specific_async_tasks_resource', task_id=task_id)
    with monkeypatch.context() as changes:
        if revocation == 'unloaded':
            changes.setattr(rest_api.rotkehlchen, 'user_is_logged_in', False)
        elif revocation == 'closed_db':
            changes.setattr(rest_api.rotkehlchen.data, 'logged_in', False)
        elif revocation == 'shutdown':
            changes.setattr(rest_api, 'api_tasks_stop_reason', 'Cancelled due to shutdown')
        else:
            _set_annual_close(server, False)
            if revocation == 'reenabled':
                _set_annual_close(server, True)
            elif revocation == 'disabled':
                # Authorization must be independent of the logging flag.
                task = next(t for t in rest_api.rotkehlchen.api_tasks if t.task_id == task_id)
                changes.setattr(task, 'redact_api_payload', False)

        assert_error_response(
            requests.get(url, headers={rest.CLIENT_ID_HEADER: 'another-client'}),
            status_code=HTTPStatus.NOT_FOUND, contained_in_msg='No task', result_exists=True,
        )
        response = requests.get(url, headers=owner)

    assert private not in response.text
    assert response.headers['Cache-Control'] == 'no-store'
    assert assert_proper_sync_response_with_result(response) == {
        'status': 'completed', 'status_code': HTTPStatus.NOT_FOUND,
        'outcome': {
            'result': None, 'message': 'Annual close is disabled', 'cause': FailureCause.NOT_FOUND,
        },
    }
    assert_error_response(
        requests.get(url, headers=owner),
        status_code=HTTPStatus.NOT_FOUND, contained_in_msg='No task', result_exists=True,
    )


def test_annual_close_task_keeps_uninterrupted_access(rotkehlchen_api_server: APIServer) -> None:
    """Unrelated settings and repeating the existing opt-in preserve an unread outcome."""
    server = rotkehlchen_api_server
    task_id = assert_ok_async_response(requests.put(
        api_url_for(server, 'annualcloseresource'),
        json={'year': 2024, 'async_query': True, 'notes': 'fictional memo'},
    ))
    wait_for_async_tasks(server, [task_id])
    assert_proper_sync_response_with_result(requests.put(
        api_url_for(server, 'settingsresource'), json={'settings': {'ui_floating_precision': 3}},
    ))
    _set_annual_close(server, True)
    outcome = wait_for_async_task(server, task_id)
    assert outcome['status_code'] == HTTPStatus.OK
    assert outcome['result']['inputs']['notes'] == 'fictional memo'


@pytest.mark.parametrize('revocation', ['profile', 'final_check'])
def test_annual_close_disable_during_poll(
        rotkehlchen_api_server: APIServer,
        revocation: str,
) -> None:
    """A slow poll claims its result once and loses access if disabled while serializing."""
    server = rotkehlchen_api_server
    rest_api = server.rest_api
    task_id = assert_ok_async_response(requests.put(
        api_url_for(server, 'annualcloseresource'),
        json={'year': 2024, 'async_query': True, 'notes': 'fictional-private-memo'},
    ))
    wait_for_async_tasks(server, [task_id])
    url = api_url_for(server, 'specific_async_tasks_resource', task_id=task_id)
    serializing, resume = Event(), Event()
    check_access = rest_api.check_annual_close_access
    serialize = rest._serialize_task_outcome

    def unlocked_check(access: object) -> FailResult | None:
        assert rest_api.task_lock.acquire(blocking=False)
        rest_api.task_lock.release()
        if revocation == 'final_check' and check.call_count == 2:
            serializing.set()
            assert resume.wait(timeout=10)
        return check_access(access)

    def pause_on_success(result: ApiResult) -> dict[str, Any]:
        if revocation != 'final_check' and result.status == HTTPStatus.OK:
            serializing.set()
            assert resume.wait(timeout=10)
        return serialize(result)

    with (
        patch.object(rest_api, 'check_annual_close_access', side_effect=unlocked_check) as check,
        patch.object(rest, '_serialize_task_outcome', side_effect=pause_on_success),
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        poll = executor.submit(requests.get, url)
        try:
            assert serializing.wait(timeout=10)
            assert check.call_count == (2 if revocation == 'final_check' else 1)
            assert_error_response(
                requests.get(url, timeout=5), status_code=HTTPStatus.NOT_FOUND,
                contained_in_msg='No task', result_exists=True,
            )
            _set_annual_close(server, False)
            if revocation == 'final_check':
                _set_annual_close(server, True)
        finally:
            resume.set()
        response = poll.result(timeout=10)

    assert 'fictional-private-memo' not in response.text
    completed = assert_proper_sync_response_with_result(response)
    assert completed['status_code'] == HTTPStatus.NOT_FOUND
    assert completed['outcome']['message'] == 'Annual close is disabled'


@pytest.mark.parametrize('queued', [True, False])
@pytest.mark.parametrize('reenable', [True, False])
def test_annual_close_disable_before_save(
        rotkehlchen_api_server: APIServer,
        queued: bool,
        reenable: bool,
) -> None:
    """A disable before the worker starts or before it acquires the writer prevents a save."""
    server = rotkehlchen_api_server
    url = api_url_for(server, 'annualcloseresource')
    paused, resume = Event(), Event()
    run = server.rest_api._do_query_async
    calculate = engine.calculate

    def wait() -> None:
        paused.set()
        assert resume.wait(timeout=10)

    def start_worker(*args: Any, **kwargs: Any) -> None:
        if queued:
            wait()
        run(*args, **kwargs)

    def calculate_and_wait(**kwargs: Any) -> dict[str, Any]:
        result = calculate(**kwargs)
        wait()
        return result

    with (
        patch.object(server.rest_api, '_do_query_async', start_worker),
        patch.object(engine, 'calculate', side_effect=calculate_and_wait) as calculation,
    ):
        task_id = assert_ok_async_response(requests.put(url, json={
            'year': 2024, 'async_query': True,
        }))
        try:
            assert paused.wait(timeout=10)
            _set_annual_close(server, False)
            if reenable:
                _set_annual_close(server, True)
        finally:
            resume.set()
        assert_error_async_response(
            wait_for_async_task(server, task_id),
            status_code=HTTPStatus.NOT_FOUND,
            contained_in_msg='Annual close is disabled',
        )
        assert calculation.call_count == (0 if queued else 1)

    if not reenable:
        _set_annual_close(server, True)
    assert assert_proper_sync_response_with_result(requests.get(url)) == []


def test_annual_close_cancel_during_save(rotkehlchen_api_server: APIServer) -> None:
    """Cancellation after reserving a revision ID must roll back the entire draft."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    earlier = _calculate(rotkehlchen_api_server, year=2024)
    reserved, release = Event(), Event()
    checksum = service._checksum_suffix

    def wait_before_save(*args: Any) -> str:
        reserved.set()
        assert release.wait(timeout=10)
        return checksum(*args)

    with patch.object(service, '_checksum_suffix', side_effect=wait_before_save):
        task_id = assert_ok_async_response(requests.put(url, json={
            'year': 2024, 'async_query': True, 'notes': 'Cancelled draft',
        }))
        try:
            assert reserved.wait(timeout=10)
            task = next(
                item for item in rotkehlchen_api_server.rest_api.rotkehlchen.api_tasks
                if item.task_id == task_id
            )
            assert_simple_ok_response(requests.delete(api_url_for(
                rotkehlchen_api_server, 'specific_async_tasks_resource', task_id=task_id,
            )))
        finally:
            release.set()
        task.join(timeout=10)

    assert [row['identifier'] for row in assert_proper_sync_response_with_result(
        requests.get(url),
    )] == [earlier['identifier']]
    assert isinstance(task.exception, TaskCancelledError)
    assert _calculate(rotkehlchen_api_server, year=2024)['identifier'] > earlier['identifier']


def test_annual_close_cancel_past_commit_point(rotkehlchen_api_server: APIServer) -> None:
    """Late cancellation must not discard the result as the transaction exits."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    committing, release = Event(), Event()
    user_write = (database := rotkehlchen_api_server.rest_api.rotkehlchen.data.db).user_write

    @contextmanager
    def pause_at_commit() -> Generator[DBCursor]:
        with user_write() as cursor:
            try:
                yield cursor
            finally:
                committing.set()
                assert release.wait(timeout=10)

    with patch.object(database, 'user_write', pause_at_commit):
        task_id = assert_ok_async_response(requests.put(url, json={
            'year': 2024, 'async_query': True,
        }))
        task_url = api_url_for(
            rotkehlchen_api_server, 'specific_async_tasks_resource', task_id=task_id,
        )
        try:
            assert committing.wait(timeout=10)
            task = next(
                item for item in rotkehlchen_api_server.rest_api.rotkehlchen.api_tasks
                if item.task_id == task_id
            )
            response = requests.delete(task_url)
        finally:
            release.set()
        task.join(timeout=10)

    assert_error_response(
        response, status_code=HTTPStatus.CONFLICT, contained_in_msg='already committing',
    )
    assert task.dead
    assert_error_response(
        requests.delete(task_url),
        status_code=HTTPStatus.CONFLICT,
        contained_in_msg='already committing',
    )
    response = requests.get(task_url)
    assert response.headers['Cache-Control'] == 'no-store'
    completed = assert_proper_sync_response_with_result(response)
    assert completed['status'] == 'completed' and completed['status_code'] == HTTPStatus.OK
    assert completed['outcome']['message'] == ''
    draft = completed['outcome']['result']
    response = requests.get(url, params={'identifier': draft['identifier']})
    assert response.headers['Cache-Control'] == 'no-store'
    assert assert_proper_sync_response_with_result(response) == draft


@pytest.mark.parametrize('async_query', [False, True])
def test_annual_close_private_exception(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
        async_query: bool,
) -> None:
    """Unexpected errors keep a useful location in the log without a private exception value."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    with patch.object(engine, 'calculate', side_effect=RuntimeError(
            memo := 'sensitive accounting information',
    )):
        response = requests.put(url, json={
            'year': 2024, 'async_query': async_query, 'notes': memo,
        })
        if async_query:
            assert_error_async_response(
                wait_for_async_task(rotkehlchen_api_server, assert_ok_async_response(response)),
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                contained_in_msg='Request failed unexpectedly',
            )
        else:
            assert_error_response(
                response, status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                contained_in_msg='Request failed unexpectedly',
            )

    assert memo not in caplog.text
    assert 'RuntimeError' in caplog.text
    assert 'calculate_revision' in caplog.text


def test_annual_close_debug_logging(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """Request bodies, results, errors and completed task outcomes can all contain book data."""
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.api.server')
    caplog.set_level(TRACE, logger='rotkehlchen.db.drivers.sqlite')
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    for async_query in (False, True):
        draft = _calculate(
            rotkehlchen_api_server, year=2024, async_query=async_query,
            notes=(memo := 'synthetic-private-memo'), **_OPENING,
        )
        assert draft['inputs']['notes'] == memo
        assert assert_proper_sync_response_with_result(requests.get(
            url, params=(selection := {'identifier': draft['identifier']}),
        )) == draft
        assert assert_proper_sync_response_with_result(requests.post(
            url, json=selection,
        ))['approved'] is True
    assert_error_async_response(
        wait_for_async_task(rotkehlchen_api_server, assert_ok_async_response(requests.put(
            url, json={
                'year': 2024, 'async_query': True,
                'settlements': [_SETTLEMENT | {'ref': (ref := 'synthetic-private-reference')}],
            },
        ))),
        contained_in_msg=ref,
    )
    assert_proper_sync_response_with_result(requests.get(url))
    assert_error_response(requests.get(
        url, params={'notes': (private_query := 'synthetic-private-query')},
    ), contained_in_msg='notes')
    assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'pingresource'),
    ))
    assert 'json_data=redacted' in caplog.text
    assert 'result=redacted' in caplog.text
    assert 'UPDATE annual_close_revisions SET inputs_json=' in caplog.text
    assert 'annual_close_enabled' not in caplog.text
    assert 'result={"result": true, "message": ""}' in caplog.text
    # pytest attaches capture handlers even to uvicorn.access, disabled in APIServer.start.
    assert all(
        private_query not in record.getMessage()
        for record in caplog.records if record.name.startswith('rotkehlchen.')
    )
    for private in (memo, ref, 'positions_csv', 'costs_csv', '"total_pnl"', '"journal"'):
        assert private not in caplog.text


@pytest.mark.parametrize('source', ['mapping', 'opening', 'async_opening'])
def test_annual_close_sql_trace(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
        source: str,
) -> None:
    """Uncached assets trigger global DB reads during validation and during replay."""
    caplog.set_level(TRACE, logger='rotkehlchen.db.drivers.sqlite')
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    private = f'fictional-private-uncached-{source}'
    if source == 'mapping':
        assert_error_response(requests.put(url, json={
            'year': 2024, 'mappings': [{'asset': 'Example', 'pool': private}],
        }), contained_in_msg='canonical asset')
    else:
        response = requests.put(url, json={
            'year': 2024, 'async_query': source == 'async_opening',
            'positions_csv': _OPENING['positions_csv'].replace('Example', private),
            'costs_csv': _OPENING['costs_csv'].replace('Example', private),
        })
        if source == 'async_opening':
            assert_error_async_response(
                wait_for_async_task(rotkehlchen_api_server, assert_ok_async_response(response)),
                contained_in_msg='Unknown opening asset',
            )
        else:
            assert_error_response(response, contained_in_msg='Unknown opening asset')

    lookup = 'SELECT identifier FROM assets WHERE identifier=?'
    assert private not in caplog.text
    assert f'EXECUTE {lookup} with bindings <redacted>' in caplog.text
    assert f'FINISH EXECUTE {lookup} with bindings <redacted>' in caplog.text
    with pytest.raises(UnknownAsset):
        GlobalDBHandler.asset_id_exists(public := 'fictional-public-uncached-control')
    assert public in caplog.text


def test_annual_close_input_validation(rotkehlchen_api_server: APIServer) -> None:
    """Malformed inputs and stale edits must never reach the engine or create a revision."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    override = {'ref': 'test:1', 'treatment': 'exclude', 'reason': 'Duplicate'}
    invalid_inputs: tuple[dict[str, Any], ...] = (
        {'year': 1969}, {'year': 2100}, {'year': '2024'}, {'year': 2024.5}, {'year': True},
        {'identifier': 1}, {'approved': True}, {'report': {}}, {'async_query': 'false'},
        {'_snapshot_checksum': '0' * 64},
        {'parent_id': True}, {'parent_id': 0}, {'parent_id': 2**63}, {'parent_id': '1'},
        {'positions_csv': 'one'}, {'costs_csv': 'two'}, {'positions_csv': '', 'costs_csv': 'two'},
        {'parent_id': 1, **_OPENING}, {'policy': 'fifo'}, {'notes': 1}, {'adjustments_csv': []},
        {'same_pool_swap': 'fifo'}, {'prices_csv': []}, {'allow_opening_rounding': True},
        {'allow_opening_rounding': True, 'parent_id': 1},
        {'allow_opening_rounding': 1, **_OPENING}, {'allow_opening_rounding': 'true', **_OPENING},
        {'principal_protocols': 'test-pool'}, {'principal_protocols': [1]},
        {'principal_protocols': [' ']}, {'principal_protocols': ['test-pool', 'test-pool']},
        {'threshold': 'NaN'}, {'threshold': '1.001'}, {'threshold': '-0.01'}, {'threshold': 0.05},
        {'mappings': {'X': 'ETH'}}, {'mappings': [{'asset': 'Y', 'pool': 'Unknown-asset'}]},
        {'mappings': [{'asset': ' ', 'pool': 'ETH'}]}, {'mappings': _OPENING['mappings'] * 2},
        {'prices': [_CLOSE_PRICE, _CLOSE_PRICE]}, {'prices': [_CLOSE_PRICE | {'price': 'inf'}]},
        {'prices': [_CLOSE_PRICE | {'price': '-2'}]}, {'prices': [_CLOSE_PRICE | {'price': 8}]},
        {'prices': [_CLOSE_PRICE | {'timestamp': 1704067199}]},
        {'prices': [_CLOSE_PRICE | {'timestamp': 1735689601}]},
        {'prices': [_CLOSE_PRICE | {'timestamp': '1735689600'}]},
        {'prices': [_CLOSE_PRICE | {'reason': '  '}]}, {'prices': [_CLOSE_PRICE | {'extra': 1}]},
        {'overrides': [override, override]}, {'overrides': [override | {'ref': 1}]},
        {'overrides': [override | {'treatment': 'unknown'}]},
        {'overrides': [override | {'reason': ''}]},
        {'rules': [_RULE | {'category': ' '}]}, {'rules': [_RULE | {'contains': ' Invoice '}]},
        {'rules': [_RULE | {'treatment': 'other'}]}, {'rules': [_RULE | {'reason': ''}]},
        {'settlements': [_SETTLEMENT, _SETTLEMENT]},
        *({'settlements': [{**_SETTLEMENT, field: value}]} for field, value in (
            ('ref', 1), ('invoice', ''), ('date', '2023-02-29'), ('date', '20240101'),
            ('currency', ' '), ('amount', -1), ('amount', '-1'), ('booked_eur', 'NaN'),
            ('booked_eur', '-1'), ('fee_booked', 'true'), ('fee_booked', 0),
        )),
    )
    with patch.object(engine, 'calculate') as calculate:
        assert_error_response(requests.put(url, json={}), contained_in_msg='year')
        for invalid in invalid_inputs:
            response = requests.put(url, json={'year': 2024} | invalid)
            assert_error_response(response)
            assert response.json()['message'], invalid
        calculate.assert_not_called()
    assert assert_proper_sync_response_with_result(requests.get(url)) == []


def test_annual_close_csv_rounding(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    inputs = {
        **_OPENING,
        'year': 2024,
        'costs_csv': _OPENING['costs_csv'].replace('2,false', '2.000001,false'),
    }
    strict = _calculate(rotkehlchen_api_server, **inputs)
    assert any(issue['blocking'] for issue in strict['report']['issues'])
    draft = _calculate(rotkehlchen_api_server, **inputs, allow_opening_rounding=True)
    assert draft['inputs'] == inputs | {'allow_opening_rounding': True}
    assert draft['report']['pools'][0]['amount'] == '2'
    assert draft['report']['pools'][0]['cost'] == '20'
    assert any(
        'rounding' in issue['message'] and not issue['blocking']
        for issue in draft['report']['issues']
    )
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': draft['identifier']},
    )) == draft | {'approved': True}


def test_annual_close_rules_and_settlements(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(
            write_cursor=cursor,
            event=make_evm_event(
                (timestamp := Timestamp(1709251200)),
                HistoryEventType.RECEIVE,
                notes='License fee',
            ),
        )
    prices = [
        {'asset': 'ETH', 'timestamp': timestamp, 'price': '12.50', 'reason': 'Payment'},
        _CLOSE_PRICE,
    ]
    initial = _calculate(rotkehlchen_api_server, year=2024, prices=prices)
    settlement = _SETTLEMENT | {
        'ref': initial['report']['journal'][0]['ref'], 'review_reason': 'Checked invoice',
    }
    inputs: dict[str, Any] = {
        'year': 2024, 'rules': [_RULE], 'settlements': [settlement], 'prices': [_CLOSE_PRICE],
        'prices_csv': f'asset,timestamp,price,reason\nETH,{timestamp},12.50,Payment\n',
    }
    detail = _calculate(rotkehlchen_api_server, **inputs)
    assert detail['inputs'] == inputs
    assert detail['report']['journal'][0]['treatment'] == 'invoiced'
    assert detail['report']['settlements'] == [
        settlement | {'settlement_eur': '12.5', 'difference': '2.5'},
    ]
    assert assert_proper_sync_response_with_result(requests.get(
        (url := api_url_for(rotkehlchen_api_server, 'annualcloseresource')),
        params={'identifier': detail['identifier']},
    )) == detail
    assert_error_response(
        requests.put(url, json=inputs | {'prices': prices}),
        contained_in_msg='Duplicate',
    )


def test_annual_close_adjustments(rotkehlchen_api_server: APIServer) -> None:
    """A manual movement affects just this revision and leaves shared history untouched."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    adjustments = (
        f'{_ADJUSTMENTS_HEADER}'
        '1704067201,kraken,sample,,ETH,1.25,in,8,repair,income,Reconciliation\n'
    )
    detail = _calculate(
        rotkehlchen_api_server, year=2024, adjustments_csv=adjustments, prices=[_CLOSE_PRICE],
    )
    assert detail['total_pnl'] == '10'
    assert detail['report']['journal'][0]['notes'] == 'Reconciliation'
    assert assert_proper_sync_response_with_result(requests.get(
        url, params={'identifier': detail['identifier']},
    ))['inputs']['adjustments_csv'] == adjustments
    assert _calculate(rotkehlchen_api_server, year=2024)['report']['journal'] == []
    assert_error_response(
        requests.put(url, json={
            'year': 2024, 'adjustments_csv': adjustments.replace('Reconciliation', ''),
        }),
        contained_in_msg='reason',
    )


def test_annual_close_identifiers(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    for response in (
            requests.get(url, params={'identifier': 1}),
            requests.post(url, json={'identifier': 1}),
            requests.get(api_url_for(
                rotkehlchen_api_server, 'annualcloseexportresource', identifier=1,
            )),
    ):
        assert_error_response(
            response, status_code=HTTPStatus.NOT_FOUND, contained_in_msg='not found',
        )

    draft = _calculate(rotkehlchen_api_server, year=1970, threshold='0')
    assert _calculate(rotkehlchen_api_server, year=2099, threshold='1')['year'] == 2099
    for identifier in (0, 1.5, True, 2**63, 'abc'):
        assert_error_response(requests.get(url, params={'identifier': identifier}))
        assert_error_response(requests.post(url, json={'identifier': identifier}))
    assert_error_response(requests.post(url, json={'identifier': str(draft['identifier'])}))
    assert_error_response(requests.post(
        url, json={'identifier': draft['identifier'], 'notes': 'edit'},
    ))
    assert_error_response(requests.get(api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', identifier=2**63,
    )))
    assert assert_proper_sync_response_with_result(requests.get(
        url, params={'identifier': draft['identifier']},
    )) == draft


@pytest.mark.parametrize('db_settings', [None])
@pytest.mark.parametrize('start_with_logged_in_user', [False, True])
def test_annual_close_access_before_validation(
        rotkehlchen_api_server: APIServer,
        start_with_logged_in_user: bool,
) -> None:
    """A disabled close must not parse, look up an asset or enqueue work before refusing."""
    url = api_url_for(rotkehlchen_api_server, 'annualcloseresource')
    rest_api = rotkehlchen_api_server.rest_api
    with (
        patch.object(
            rest_api, 'check_annual_close_access', wraps=rest_api.check_annual_close_access,
        ) as access,
        patch.object(Request, 'get_json', autospec=True, side_effect=Request.get_json) as decode,
        patch.object(parser, 'parse', wraps=parser.parse) as parse,
        patch.object(
            GlobalDBHandler, 'asset_id_exists', wraps=GlobalDBHandler.asset_id_exists,
        ) as lookup,
        patch.object(rest_api, '_query_async') as enqueue,
    ):
        responses = (
            requests.get(url, params={'identifier': 'bad'}),
            requests.put(url, json={
                'year': 2024, 'async_query': True,
                'mappings': [{'asset': 'Example', 'pool': 'fictional-disabled-lookup'}],
            }),
            requests.put(url, data='{"year":', headers={'Content-Type': 'application/json'}),
            requests.post(url, json={'identifier': False}),
            requests.delete(url, json={'identifier': False}),
            requests.post(
                api_url_for(rotkehlchen_api_server, 'annualclosepreviewresource'),
                json={'year': 'bad', 'payments_csv': 'fictional-disabled-csv'},
            ),
            requests.get(api_url_for(
                rotkehlchen_api_server, 'annualcloseexportresource', identifier=2**63,
            )),
        )
    for response in responses:
        assert_error_response(
            response,
            status_code=(
                HTTPStatus.NOT_FOUND if start_with_logged_in_user else HTTPStatus.UNAUTHORIZED
            ),
            contained_in_msg='disabled' if start_with_logged_in_user else 'No user',
        )
        assert response.headers['Cache-Control'] == 'no-store'
    decode.assert_not_called()
    parse.assert_not_called()
    lookup.assert_not_called()
    enqueue.assert_not_called()
    assert access.call_count == (len(responses) if start_with_logged_in_user else 0)


@pytest.mark.parametrize('start_with_logged_in_user', [False, True])
@pytest.mark.parametrize('db_settings', [None])
def test_annual_close_access(
        rotkehlchen_api_server: APIServer,
        start_with_logged_in_user: bool,
) -> None:
    _assert_annual_close_denied(rotkehlchen_api_server, logged_in=start_with_logged_in_user)


def _assert_annual_close_denied(
        server: APIServer,
        identifier: int = 1,
        logged_in: bool = True,
) -> None:
    url = api_url_for(server, 'annualcloseresource')
    for response in (
            requests.get(url),
            requests.get(url, params={'identifier': identifier}),
            requests.put(url, json={'year': 2024}),
            requests.put(url, json={'year': 2024, 'async_query': True}),
            requests.post(
                api_url_for(server, 'annualclosepreviewresource'),
                json={'year': 2024, 'payments_csv': 'External ID\nfictional-id\n'},
            ),
            requests.post(url, json={'identifier': identifier}),
            requests.get(api_url_for(server, 'annualcloseexportresource', identifier=identifier)),
    ):
        assert_error_response(
            response,
            status_code=HTTPStatus.NOT_FOUND if logged_in else HTTPStatus.UNAUTHORIZED,
            contained_in_msg='Annual close is disabled' if logged_in else 'No user',
        )
        assert response.headers['Cache-Control'] == 'no-store'


@pytest.mark.parametrize('db_settings', [None])
def test_annual_close_profile_opt_in(rotkehlchen_api_server: APIServer) -> None:
    """Access follows the profile setting, independently of draft and approved revisions."""
    server = rotkehlchen_api_server
    url = api_url_for(server, 'annualcloseresource')
    initial = assert_proper_sync_response_with_result(requests.get(
        api_url_for(server, 'settingsresource'),
    ))
    assert initial['annual_close_enabled'] is False
    _assert_annual_close_denied(server)
    _set_annual_close(server, True)
    assert assert_proper_sync_response_with_result(requests.get(url)) == []
    approved = assert_proper_sync_response_with_result(requests.post(
        url, json={'identifier': _calculate(server, year=2023)['identifier']},
    ))
    draft = _calculate(server, year=2024, parent_id=approved['identifier'], async_query=True)
    _set_annual_close(server, False)
    _assert_annual_close_denied(server, identifier=draft['identifier'])
    _set_annual_close(server, True)
    summaries = assert_proper_sync_response_with_result(requests.get(url))
    assert [row['identifier'] for row in summaries] == [
        draft['identifier'], approved['identifier'],
    ]
    for saved in (approved, draft):
        assert assert_proper_sync_response_with_result(requests.get(
            url, params={'identifier': saved['identifier']},
        )) == saved


def test_annual_close_profile_isolation(
        rotkehlchen_api_server: APIServer,
        username: str,
        db_password: str,
) -> None:
    """An opted-in profile grants no access to the next user of this backend."""
    server = rotkehlchen_api_server
    draft = _calculate(server, year=2024)
    current_user = api_url_for(server, 'usersbynameresource', name=username)
    assert_simple_ok_response(requests.patch(current_user, json={'action': 'logout'}))
    with ExitStack() as stack:
        patch_no_op_unlock(server.rest_api.rotkehlchen, stack, should_mock_settings=False)
        other = assert_proper_sync_response_with_result(requests.put(
            api_url_for(server, 'usersresource'),
            json={
                'name': 'other-profile', 'password': db_password,
                'initial_settings': {'submit_usage_analytics': False},
            },
        ))
        assert other['settings']['annual_close_enabled'] is False
        _assert_annual_close_denied(server)
        _set_annual_close(server, True)
        url = api_url_for(server, 'annualcloseresource')
        assert assert_proper_sync_response_with_result(requests.get(url)) == []
        _set_annual_close(server, False)
        assert_simple_ok_response(requests.patch(
            api_url_for(server, 'usersbynameresource', name='other-profile'),
            json={'action': 'logout'},
        ))
        original = assert_proper_sync_response_with_result(requests.post(
            current_user, json={'password': db_password, 'sync_approval': 'unknown'},
        ))
    assert original['settings']['annual_close_enabled'] is True
    assert assert_proper_sync_response_with_result(requests.get(
        url, params={'identifier': draft['identifier']},
    )) == draft


@pytest.mark.parametrize('reenable', [False, True])
def test_export_requires_continuous_access(
        rotkehlchen_api_server: APIServer,
        reenable: bool,
) -> None:
    from rotkehlchen.accounting.annual import export

    draft = _calculate(rotkehlchen_api_server, year=2024, notes='private export')
    url = api_url_for(
        rotkehlchen_api_server, 'annualcloseexportresource', identifier=draft['identifier'],
    )
    original = export.export_report

    entered, resume = Event(), Event()

    def pause(detail: dict[str, Any], *, wide: bool) -> bytes:
        entered.set()
        assert resume.wait(timeout=10)
        return original(detail, wide=wide)

    with (
        patch.object(export, 'export_report', side_effect=pause),
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        download = executor.submit(requests.get, url)
        try:
            assert entered.wait(timeout=10)
            _set_annual_close(rotkehlchen_api_server, False)
            if reenable:
                _set_annual_close(rotkehlchen_api_server, True)
        finally:
            resume.set()
        assert_error_response(
            download.result(timeout=10), status_code=HTTPStatus.NOT_FOUND,
            contained_in_msg='disabled',
        )


@pytest.mark.parametrize('async_query', [False, True])
def test_annual_spend_privacy(
        rotkehlchen_api_server: APIServer,
        caplog: pytest.LogCaptureFixture,
        async_query: bool,
) -> None:
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.accounting.cost_basis.base')
    result = _calculate(
        rotkehlchen_api_server,
        year=2024,
        async_query=async_query,
        positions_csv='location,address,asset,amount,eur cost basis\nkraken,desk,ETH,7,9876.54321',
        costs_csv=(
            'asset,avg cost,original avg cost,amount,depreciated\n'
            'ETH,9876.54321,9876.54321,7,false'
        ),
        adjustments_csv=(
            _ADJUSTMENTS_HEADER +
            '1704067201,kraken,desk,,ETH,1,out,11000,fee,expense,Partial\n'
            '1704067202,kraken,desk,,ETH,6,out,11000,fee,expense,Final'
        ),
    )
    assert result['report']['issues'] == [] and result['report']['positions'] == []
    assert '9876.54321' not in caplog.text


def test_annual_delete_draft(rotkehlchen_api_server: APIServer) -> None:
    server = rotkehlchen_api_server
    url = api_url_for(server, 'annualcloseresource')
    first = _calculate(server, year=2024)['identifier']
    second = _calculate(server, year=2024, compare_to=first)['identifier']
    assert_error_response(
        requests.delete(url, json={'identifier': first}),
        status_code=HTTPStatus.CONFLICT, contained_in_msg='compares against',
    )
    assert assert_proper_sync_response_with_result(
        requests.delete(url, json={'identifier': second}),
    ) is True
    assert_error_response(
        requests.get(url, params={'identifier': second}),
        status_code=HTTPStatus.NOT_FOUND, contained_in_msg='not found',
    )
    assert assert_proper_sync_response_with_result(
        requests.post(url, json={'identifier': first}),
    )['approved']
    assert_error_response(
        requests.delete(url, json={'identifier': first}),
        status_code=HTTPStatus.CONFLICT, contained_in_msg='approved',
    )
