import csv
import json
from copy import deepcopy
from io import BytesIO, StringIO
from typing import Any
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from rotkehlchen.accounting.annual.export import export_report, unescape_csv_text
from rotkehlchen.accounting.annual.opening import read_opening
from rotkehlchen.accounting.annual.service import (
    approve_revision,
    calculate_revision,
    get_revision,
)
from rotkehlchen.assets.resolver import AssetResolver
from rotkehlchen.tasks.historical_balances import Bucket
from rotkehlchen.tests.utils.annual_close import ANNUAL_CLOSE_MARKS

pytestmark = ANNUAL_CLOSE_MARKS


@pytest.fixture(name='detail')
def fixture_detail() -> dict[str, Any]:
    custody = {
        'location': 'custom:desk', 'address': 'Desk, "A" €', 'protocol': 'vault',
        'native_asset': 'wrapped:AAA', 'asset': 'AAA',
    }
    return {
        'identifier': 9, 'year': 2024, 'parent_id': 3, 'approved': True,
        'created_at': 1735689601, 'policy': 'lower_of_cost', 'issue_count': 1, 'total_pnl': '1.5',
        'inputs': {
            'year': 2024, 'parent_id': 3, 'policy': 'lower_of_cost', 'threshold': '0.10',
            'same_pool_swap': 'market', 'principal_protocols': ['vault'],
            'mappings': [{'asset': 'wrapped:AAA', 'pool': 'AAA'}],
            'prices': [{
                'asset': 'AAA', 'timestamp': 1735689600, 'price': '7', 'reason': 'Closing quote',
            }],
            'rules': [{
                'category': 'receipt', 'contains': 'royalty', 'treatment': 'income',
                'reason': 'Monthly receipt',
            }],
            'overrides': [{'ref': 'out', 'treatment': 'payment', 'reason': 'Invoice'}],
            'notes': 'Reconciled in €',
        },
        'report': {
            'event_pnl': '7.5', 'loss': '6', 'reversal': '0', 'total_pnl': '1.5',
            'journal': [{
                **custody, 'ref': 'opening', 'timestamp': 1704067200, 'group': '',
                'category': 'opening', 'treatment': 'neutral', 'amount': '3', 'price': None,
                'price_source': '', 'reason': '', 'notes': '', 'basis': '0', 'proceeds': '0',
                'pnl': '0', 'balance': '3', 'cost': '30',
            }, {
                'ref': 'in', 'timestamp': 1704067201, 'group': 'second', 'location': 'wallet',
                'address': '', 'protocol': '', 'native_asset': 'BBB', 'asset': 'BBB',
                'category': 'income', 'treatment': 'income', 'amount': '2', 'price': '5',
                'price_source': 'history', 'reason': 'Monthly receipt', 'notes': 'royalty',
                'basis': '0',
                'proceeds': '10', 'pnl': '10', 'balance': '2', 'cost': '10',
            }, {
                **custody, 'ref': 'out', 'timestamp': 1704067201, 'group': 'third',
                'matched_ref': 'related',
                'category': 'payment', 'treatment': 'payment', 'amount': '-1', 'price': '7.5',
                'price_source': 'history', 'reason': 'Invoice', 'notes': 'Paid, "in full"\r\n€',
                'basis': '10', 'proceeds': '7.5', 'pnl': '-2.5', 'balance': '2', 'cost': '20',
            }],
            'pools': [{
                'asset': 'AAA', 'amount': '2', 'cost': '20', 'avg_cost': '7',
                'original_avg_cost': '10', 'depreciated': True, 'price': '7',
                'price_source': 'Manual: Closing quote',
                'loss': '6', 'reversal': '0', 'carry': '14', 'outstanding': '6',
            }, {
                'asset': 'BBB', 'amount': '2', 'cost': '10', 'avg_cost': '5',
                'original_avg_cost': '5', 'depreciated': False, 'price': None,
                'loss': '0', 'reversal': '0', 'carry': '10', 'outstanding': '0',
            }],
            'positions': [{
                'location': 'custom:desk', 'address': custody['address'], 'protocol': 'vault',
                'asset': 'wrapped:AAA', 'pool': 'AAA', 'amount': '1.000000000000000001',
            }, {
                'location': 'wallet', 'address': '', 'protocol': '',
                'asset': 'AAA', 'pool': 'AAA', 'amount': '0.999999999999999999',
            }, {
                'location': 'wallet', 'address': '', 'protocol': '',
                'asset': 'BBB', 'pool': 'BBB', 'amount': '2',
            }],
            'categories': [
                {'category': 'income', 'pnl': '10'}, {'category': 'payment', 'pnl': '-2.5'},
            ],
            'issues': [{'ref': 'in', 'message': 'No closing quote', 'blocking': False}],
        },
    }


def _rows(archive: ZipFile, name: str) -> list[dict[str, str]]:
    return list(csv.DictReader(StringIO(archive.read(name).decode(), newline=''), strict=True))


def test_export_frozen_revision(detail: dict[str, Any]) -> None:
    original = deepcopy(detail)
    with ZipFile(BytesIO(export_report(detail, wide=True))) as archive:
        assert set(archive.namelist()) == {
            'main.csv', 'amount_sums.csv', 'pnl_sums.csv', 'location_sums.csv',
            'cost_data.csv', 'issues.csv', 'settlements.csv', 'manifest.json',
        }
        rows = _rows(archive, 'main.csv')
        assert [
            (row['ref'], row['amount_AAA'], row['cost_AAA'], row['amount_BBB'], row['cost_BBB'])
            for row in rows
        ] == [
            ('opening', '3', '30', '0', '0'),
            ('in', '3', '30', '2', '10'),
            ('out', '2', '20', '2', '10'),
        ]
        assert rows[0]['price'] == ''
        assert rows[0]['matched_ref'] == ''
        for key, value in detail['report']['journal'][2].items():
            assert rows[2][key] == str(value)
        assert _rows(archive, 'pnl_sums.csv') == [
            *({**row, 'kind': 'category'} for row in detail['report']['categories']),
            {'category': 'event_pnl', 'pnl': '7.5', 'kind': 'total'},
            {'category': 'loss', 'pnl': '6', 'kind': 'total'},
            {'category': 'reversal', 'pnl': '0', 'kind': 'total'},
            {'category': 'total_pnl', 'pnl': '1.5', 'kind': 'total'},
        ]
        bridge = dict.fromkeys((
            'opening_amount', 'opening_cost', 'acquired_amount', 'acquired_cost',
            'disposed_amount', 'disposed_cost', 'event_pnl',
        ), '')
        assert _rows(archive, 'amount_sums.csv') == [
            {**bridge, **detail['report']['pools'][0], 'depreciated': 'true'},
            {
                **bridge, **detail['report']['pools'][1], 'depreciated': 'false',
                'price': '', 'price_source': '',
            },
        ]
        assert _rows(archive, 'issues.csv') == [
            {'ref': 'in', 'message': 'No closing quote', 'blocking': 'false', 'value_eur': ''},
        ]
        assert _rows(archive, 'settlements.csv') == []
        assert json.loads(archive.read('manifest.json')) == {
            **detail['inputs'], 'identifier': 9, 'approved': True, 'created_at': 1735689601,
            'opening': 'parent', 'issue_count': 1, 'event_pnl': '7.5', 'loss': '6',
            'reversal': '0', 'total_pnl': '1.5',
            'version': 1, 'history_digest': None, 'input_digests': {},
            'allow_opening_rounding': False, 'pool_custody': False,
        }
    assert detail == original


def test_missing_quotes_and_previous_costs(detail: dict[str, Any]) -> None:
    detail['report']['missing_prices'] = [{'asset': 'AAA', 'timestamp': 123}]
    detail['report']['opening_costs'] = [detail['report']['pools'][0]]
    with ZipFile(BytesIO(export_report(detail))) as archive:
        assert _rows(archive, 'missing_prices.csv') == [
            {'asset': 'AAA', 'timestamp': '123', 'price': '', 'reason': ''},
        ]
        assert _rows(archive, 'starting_costs.csv')[0]['asset'] == 'AAA'


def test_export_transfer_custody(detail: dict[str, Any]) -> None:
    opening, _, spend = detail['report']['journal']
    opening['destination'] = Bucket('wallet', '@desk', 'vault', 'wrapped:AAA').serialize()
    spend['source'] = Bucket('exchange', 'B, C', None, 'AAA').serialize()
    detail['report']['journal'] = [opening, {
        **opening, 'ref': 'move', 'treatment': 'transfer', 'category': 'move',
        'source': opening['destination'], 'destination': spend['source'],
    }, spend]
    with ZipFile(BytesIO(export_report(detail))) as archive:
        rows = _rows(archive, 'main.csv')
        assert [
            (
                row['source_location'], row['source_address'],
                row['source_protocol'], row['source_asset'],
            ) for row in rows
        ] == [
            (empty := ('', '', '', '')),
            (origin := ('wallet', "'@desk", 'vault', 'wrapped:AAA')),
            (target := ('exchange', 'B, C', '', 'AAA')),
        ]
        assert [
            (
                row['destination_location'], row['destination_address'],
                row['destination_protocol'], row['destination_asset'],
            ) for row in rows
        ] == [origin, target, empty]


@pytest.mark.parametrize(('address', 'protocol'), [
    ('@desk', '=vault'), ("'@desk", "'vault"), ("''desk", "'"),
    (' +desk', '-vault'), ('\t@desk', '\r=vault'), ('@desk  ', ' =vault\n'),
])
def test_export_opening_round_trip(detail: dict[str, Any], address: str, protocol: str) -> None:
    detail['report']['positions'][1].update(address=address, protocol=protocol)
    with ZipFile(BytesIO(export_report(detail))) as archive:
        positions = archive.read('location_sums.csv').decode()
        costs = archive.read('cost_data.csv').decode()
        row = _rows(archive, 'location_sums.csv')[1]
        assert (row['address'], row['protocol']) == (f"'{address}", f"'{protocol}")
    assert positions.splitlines()[0] == (
        'location,address,asset,amount,eur cost basis,protocol,pool,'
        'receipt_asset,receipt_amount,pooled'
    )
    assert costs.splitlines()[0] == (
        'asset,avg cost,original avg cost,amount,depreciated,carry,outstanding'
    )
    with patch.object(AssetResolver, 'check_existence', side_effect=lambda asset, **_: asset):
        opening = read_opening({'positions_csv': positions, 'costs_csv': costs}, None)
    assert opening.discrepancies == []
    assert opening == read_opening({}, detail['report'])


def test_unescape_preserves_unprefixed_labels() -> None:
    assert unescape_csv_text("'plain") == "'plain"
    assert unescape_csv_text("'-1") == "'-1"
    assert unescape_csv_text('desk') == 'desk'


@pytest.mark.parametrize('shares', ['0.000123456789012345', ''])
@pytest.mark.parametrize(('closed', 'mappings'), [
    ('EUR', []),
    ('CCC', [{'asset': 'CCC', 'pool': 'AAA'}]),
])
def test_receipt_and_closed_pool_rollover(
        detail: dict[str, Any],
        shares: str,
        closed: str,
        mappings: list[dict[str, str]],
) -> None:
    detail['report']['positions'][0].update(receipt_asset='receipt', receipt_amount=shares)
    detail['report']['pools'].append({
        'asset': closed, 'amount': '0', 'avg_cost': '0', 'original_avg_cost': '0',
        'depreciated': False, 'carry': '0', 'outstanding': '0',
    })
    with (
        ZipFile(BytesIO(export_report(detail))) as archive,
        patch.object(AssetResolver, 'check_existence', side_effect=lambda asset, **_: asset),
    ):
        opening = read_opening({
            'mappings': mappings,
            'positions_csv': archive.read('location_sums.csv').decode(),
            'costs_csv': archive.read('cost_data.csv').decode(),
        }, None)
        assert opening == read_opening({'mappings': mappings}, detail['report'])
    assert opening.discrepancies == []
    assert len(opening.receipts) == 1
    assert opening.costs[closed].amount == 0


def test_loss_category_and_loss_total_are_distinct(detail: dict[str, Any]) -> None:
    detail['report']['categories'].append({'category': 'loss', 'pnl': '-5'})
    with ZipFile(BytesIO(export_report(detail))) as archive:
        assert [
            (row['kind'], row['pnl']) for row in _rows(archive, 'pnl_sums.csv')
            if row['category'] == 'loss'
        ] == [('category', '-5'), ('total', '6')]


def test_export_csv_opening_manifest(detail: dict[str, Any]) -> None:
    detail['parent_id'] = None
    del detail['inputs']['parent_id']
    detail['inputs'].update({
        'positions_csv': 'location,address,asset,amount,eur cost basis\nwallet,,AAA,3,10',
        'costs_csv': 'asset,avg cost,original avg cost,amount,depreciated\nAAA,10,10,3,false',
    })
    with ZipFile(BytesIO(export_report(detail))) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['opening'] == 'csv'
        assert manifest['parent_id'] is None
        assert 'positions_csv' not in manifest
        assert 'costs_csv' not in manifest


def test_export_corrected_opening(detail: dict[str, Any]) -> None:
    """Include the explained changes separately from same-year differences, without raw sheets."""
    detail['inputs'].update(
        positions_csv='unrelated opening metadata',
        costs_csv='unrelated cost metadata',
        opening_change_reason='Prior receipt evidence corrected',
    )
    summary = {'revision_id': 3, 'changed_pools': 1, 'changed_positions': 1, 'carry': '-7'}
    opening: dict[str, Any] = {
        **summary,
        'changes': [{
            'kind': 'asset', 'name': 'AAA', 'change': 'updated',
            'amount': '-1', 'carry': '-7', 'outstanding': '0',
        }],
        'positions': [{
            'pool': 'AAA', 'location': 'wallet', 'address': '@desk', 'protocol': 'vault',
            'asset': 'AAA', 'before_amount': '2', 'after_amount': '1',
            'before_receipt_asset': 'share', 'before_receipt_amount': '1.000000000000000001',
            'after_receipt_asset': 'share', 'after_receipt_amount': '1',
        }],
    }
    detail['report']['opening_changes'] = opening
    with ZipFile(BytesIO(export_report(detail))) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['opening'] == 'adjusted_parent'
        assert manifest['opening_change_reason'] == detail['inputs']['opening_change_reason']
        assert manifest['opening_changes'] == summary
        assert 'changes.csv' not in archive.namelist()
        assert b'unrelated' not in archive.read('manifest.json')
        assert _rows(archive, 'opening_changes.csv') == opening['changes']
        assert _rows(archive, 'opening_position_changes.csv') == [
            {**opening['positions'][0], 'address': "'@desk"},
        ]


@pytest.mark.parametrize('db_settings', [{'annual_close_enabled': True}])
@pytest.mark.parametrize(('asset', 'places'), [('EUR', 78), ('EUR', 80), ('ETH', 80)])
def test_approved_units_roll_over_in_csv_and_parent(database, asset: str, places: int) -> None:
    """A small receipt following a large one must survive approval and both opening methods."""
    draft = calculate_revision(database, {
        'year': 2024,
        'adjustments_csv': (
            'timestamp,location,address,protocol,asset,amount,direction,price,category,'
            'treatment,reason\n'
            f'1704067201,ethereum,A,,{asset},1,in,1,purchase,neutral,first\n'
            f'1704067202,ethereum,A,,{asset},1e-{places},in,1,purchase,neutral,second\n'
        ),
        'prices': [{'asset': asset, 'timestamp': 1735689600, 'price': '1', 'reason': 'closing'}]
        if asset == 'ETH' else [],
    })
    assert draft['report']['issues'] == []
    approve_revision(database, draft['identifier'])
    saved = get_revision(database, draft['identifier'])
    assert saved['approved']
    with ZipFile(BytesIO(export_report(saved))) as archive:
        opening = read_opening({
            'positions_csv': archive.read('location_sums.csv').decode(),
            'costs_csv': archive.read('cost_data.csv').decode(),
        }, None)
    assert opening == read_opening({}, saved['report'])
    assert saved['report']['pools'][0]['amount'] == '1.' + '0' * (places - 1) + '1'
    if asset == 'EUR':
        assert saved['report']['pools'][0]['original_avg_cost'] == '1'
    assert not opening.discrepancies


def test_export_settlements(detail: dict[str, Any]) -> None:
    detail['report']['settlements'] = [{
        'ref': 'in', 'invoice': 'Invoice, 1', 'date': '2024-01-01', 'currency': 'EUR',
        'amount': '11.50', 'booked_eur': '11.50', 'fee_booked': True, 'settlement_eur': '10',
        'difference': '-1.50', 'review_reason': 'Checked invoice',
    }, {
        'ref': 'out', 'invoice': '=1+2', 'date': '2024-01-01', 'currency': 'USD',
        'amount': '12', 'booked_eur': '10', 'fee_booked': False, 'settlement_eur': None,
        'difference': None,
    }]
    with ZipFile(BytesIO(export_report(detail))) as archive:
        assert _rows(archive, 'settlements.csv') == [
            {**detail['report']['settlements'][0], 'fee_booked': 'true'},
            {
                **detail['report']['settlements'][1], 'invoice': "'=1+2", 'fee_booked': 'false',
                'settlement_eur': '', 'difference': '', 'review_reason': '',
            },
        ]


def test_export_confirmed_imports(detail: dict[str, Any]) -> None:
    """Only accepted evidence appears in the audit files, with exact quantities."""
    payment = {
        'location': 'bitcoin', 'tx_hash': 'ab' * 32, 'ref': 'in', 'asset': 'BTC',
        'amount': '0.00000001', 'address': '@desk', 'timestamp': 1704067201,
    }
    reward = {
        'network': 'relay', 'kind': 'reward', 'address': 'validator', 'reference': '12-4',
        'timestamp': 1704067202, 'amount': '0.000000000001',
    }
    detail['inputs'].update(payments=[payment], kusama=[reward])
    with ZipFile(BytesIO(export_report(detail))) as archive:
        assert _rows(archive, 'payments.csv') == [{
            **payment, 'timestamp': '1704067201', 'address': "'@desk",
        }]
        assert _rows(archive, 'kusama.csv') == [{
            **reward, 'timestamp': '1704067202', 'extrinsic_index': '',
        }]
        assert b'validator' not in archive.read('manifest.json')


def test_export_safe_csv(detail: dict[str, Any]) -> None:
    report = detail['report']
    report['journal'][0].update({
        'notes': '  =1+1', 'group': '\t=1', 'ref': '+1+2', 'reason': '-2+3',
        'address': '@SUM(A1)', 'amount': '-0.000000000000000001', 'pnl': '-1e-18',
        'matched_ref': '\ufeff=1', 'balance': '-1+2', 'cost': '-3.75',
    })
    report['positions'][0]['protocol'] = '\r=2'
    report['issues'][0]['message'] = '\n=3'
    report['categories'][0]['category'] = ' @SUM(A2)'
    report['pools'][0]['asset'] = report['positions'][0]['pool'] = '=4'
    report['positions'][1]['pool'] = '=4'
    with ZipFile(BytesIO(export_report(detail, wide=True))) as archive:
        row, other, _ = _rows(archive, 'main.csv')
        assert row['amount'] == '-0.000000000000000001'
        assert row['pnl'] == '-1e-18'
        assert other['amount_AAA'] == "'-1+2"
        assert other['cost_AAA'] == '-3.75'
        for field in ('notes', 'group', 'ref', 'reason', 'address', 'matched_ref'):
            assert row[field] == "'" + report['journal'][0][field]
        assert _rows(archive, 'location_sums.csv')[0]['protocol'] == "'\r=2"
        assert _rows(archive, 'issues.csv')[0]['message'] == "'\n=3"
        assert _rows(archive, 'pnl_sums.csv')[0]['category'] == "' @SUM(A2)"
        for name in ('cost_data.csv', 'amount_sums.csv'):
            assert _rows(archive, name)[0]['asset'] == "'=4"


def test_empty_export() -> None:
    detail = {
        'identifier': 1, 'year': 2024, 'parent_id': None, 'approved': False,
        'created_at': 1735689601, 'policy': 'cost', 'issue_count': 0, 'total_pnl': '0',
        'inputs': {'year': 2024},
        'report': {
            'event_pnl': '0', 'loss': '0', 'reversal': '0', 'total_pnl': '0',
            'journal': [], 'positions': [], 'pools': [], 'issues': [], 'categories': [],
        },
    }
    with ZipFile(BytesIO(export_report(detail))) as archive:
        for name in archive.namelist():
            if name.endswith('.csv') and name != 'pnl_sums.csv':
                assert len(archive.read(name).splitlines()) == 1
        assert _rows(archive, 'pnl_sums.csv') == [
            {'category': key, 'pnl': '0', 'kind': 'total'}
            for key in ('event_pnl', 'loss', 'reversal', 'total_pnl')
        ]
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['opening'] == 'zero'
        assert manifest['threshold'] == '0.05'
        assert manifest['same_pool_swap'] == 'carry'
        assert manifest['rules'] == []


def test_compact_journal_limits_wide_exports(detail: dict[str, Any]) -> None:
    from rotkehlchen.errors.misc import InputError

    report = detail['report']
    report['journal'] = [report['journal'][0] | {'asset': str(i)} for i in range(1100)]
    with ZipFile(BytesIO(export_report(detail))) as archive:
        rows = _rows(archive, 'main.csv')
        assert len(rows) == 1100 and len(rows[0]) < 40
        assert rows[0]['balance'] == '3' and rows[0]['cost'] == '30'
    with pytest.raises(InputError, match='compact journal'):
        export_report(detail, wide=True)
