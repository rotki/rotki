"""Exercise the CLI against synthetic encrypted profiles, including commits in the WAL."""
import argparse
import json
import subprocess  # noqa: S404
import sys
from decimal import getcontext
from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.ethereum.modules.makerdao.constants import CPT_DSR
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import (
    A_CDAI,
    A_DAI,
    A_ETH,
    A_EUR,
    A_GRT,
    A_GRT_ARB,
    A_SOL,
    A_USD,
)
from rotkehlchen.constants.misc import GLOBALDB_NAME, USERDB_NAME
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.db.filtering import HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.exchanges.margin import margin_events
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.eth2 import EthDepositEvent, EthWithdrawalEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_BITMEX,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.locations.legacy_chars import location_to_v53_char
from rotkehlchen.tasks.events import update_asset_movement_matched_event
from rotkehlchen.tests.unit.accounting.parity.harness import (
    DEFAULT_EVM_ADDRESS,
    SECOND_EVM_ADDRESS,
    _load_default_accounting_rules,
    asset_movement,
    evm_event,
    history_event,
    swap_group,
    ts,
    ts_ms,
)
from rotkehlchen.tests.utils.cost_basis_report import (
    add_accounting_rule,
    add_eth2_validators,
    add_nontaxable_receive_rule,
)
from rotkehlchen.tests.utils.database import _use_prepared_db
from rotkehlchen.tests.utils.ethereum import TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.tests.utils.reconciliation import track_blockchain_account
from rotkehlchen.types import CostBasisMethod, Price, TimestampMS
from tools.pnl_diff import __main__ as cli, history, review as pnl_review, snapshot
from tools.pnl_diff.inputs import record_inputs
from tools.pnl_diff.prices import FrozenPrices
from tools.pnl_diff.result import Entry, Pnl, Result
from tools.pnl_diff.snapshot import fingerprints, read_manifest

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBConnection
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry
    from rotkehlchen.history.price import PriceHistorian
    from rotkehlchen.user_messages import MessagesAggregator

HAS_LEGACY: Final = find_spec('rotkehlchen.accounting.accountant') is not None

REQUIRES_LEGACY: Final = pytest.mark.skipif(
    not HAS_LEGACY,
    reason='A fresh dual-engine capture needs the legacy accountant',
)


@pytest.fixture(autouse=True, name='_fast_sqlcipher_kdf')
def fixture_cli_sqlcipher() -> None:
    """The CLI reopens these files in independent interpreters with SQLCipher defaults."""


def _cli(
        password: str,
        *args: str | Path,
        answers: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, '-m', 'tools.pnl_diff', *args, '--password-stdin'],
        check=False, capture_output=True, text=True, input='\n'.join((password, *answers, '')),
        timeout=120,
    )


@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_pnl_replay_from_saved_reports(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
) -> None:
    """Replaying the saved reports must still work when the old engine is no longer installed."""
    _load_default_accounting_rules(database)
    event = evm_event(
        at=10, amount='10', asset=A_DAI, event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
    )
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        identifier = DBHistoryEvents(database).add_history_event(cursor, event)
    assert identifier is not None
    override = DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=True, count_entire_amount_spend=False, count_cost_basis_pnl=True,
        ),
        links={'count_cost_basis_pnl': 'include_crypto2crypto'},
        event_ids=[identifier],
    )
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(A_DAI, A_USD, HistoricalPriceOracle.MANUAL, ts(10), Price(FVal(2))),
    ])
    snapshot.snapshot(
        database.user_data_dir / USERDB_NAME, GlobalDBHandler().filepath(), db_password, tmp_path,
    )
    record_inputs(database, ts(0), ts(20), saved := Result())
    saved.save(tmp_path / 'history.json')  # Prior version skipped this reward.
    saved.total = Pnl(FVal(20))
    saved.assets = {A_DAI.identifier: saved.total}
    saved.entries.append(Entry(
        asset=A_DAI.identifier, group=event.group_identifier, location=event.location,
        timestamp_ms=event.timestamp, event_id=identifier, kind='receive/reward',
        counterparty=None, pnl=saved.total,
    ))
    saved.save(tmp_path / 'legacy.json')
    snapshot.write_json(tmp_path / 'prices.json', [])
    snapshot.write_json(tmp_path / 'manifest.json', {
        'version': snapshot.FORMAT_VERSION, 'revision': 'synthetic', 'price_policy': 'cache-only',
        'parameters': {'start': ts(0), 'end': ts(20), 'method': None},
        'tolerance': '0', 'files': fingerprints(tmp_path),
    })
    failed = _cli('wrong-secret', 'replay', '--run', tmp_path, '--label', 'failed')
    assert failed.returncode == 2
    failed_dir = tmp_path / 'failed'
    failure = json.loads((failed_dir / 'failure.json').read_text())
    assert set(failure['workers']) == {'history'}
    assert failure['exit_code'] == 2
    assert 'wrong-secret' not in (failed_dir / failure['workers']['history']['log']).read_text()
    assert not any(path.is_dir() for path in failed_dir.iterdir())
    assert not (failed_dir / 'legacy_vs_history.json').exists()

    run = _cli(db_password, 'replay', '--run', tmp_path)
    assert run.returncode == 1, (run.stdout, run.stderr)
    assert 'Running legacy' not in run.stdout
    replay = tmp_path / 'candidate'
    assert json.loads((replay / 'prices.json').read_text()) == [
        [A_DAI.identifier, 'USD', ts(10), '2'],
    ]
    assert (tmp_path / 'prices.json').read_text().strip() == '[]'
    diff = json.loads((replay / 'legacy_vs_history.json').read_text())
    assert diff['exit_code'] == 0
    assert diff['groups'][0]['change'] == 'now_matches'
    changed = json.loads((replay / 'baseline_vs_history.json').read_text())
    assert changed['exit_code'] == 1
    assert changed['total']['delta']['taxable'] == '20'

    def fail_checkpoint(engine: str, *args: Any) -> Result | cli._WorkerFailure:
        if engine == 'checkpoint':
            return cli._WorkerFailure(engine, 1)
        return calculate(engine, *args)

    calculate = cli._calculate
    with (
        patch.object(cli, '_calculate', fail_checkpoint),
        patch.object(cli, 'read_password', return_value=db_password),
        patch.object(sys, 'argv', [
            'pnl_diff', 'replay', '--run', str(tmp_path), '--label', 'partial', '--check-replay',
        ]),
    ):
        assert cli.main() == 2
    partial = tmp_path / 'partial'
    assert set(json.loads((partial / 'failure.json').read_text())['workers']) == {'checkpoint'}
    assert not (partial / 'manifest.json').exists()
    assert not (partial / 'legacy_vs_history.json').exists()
    # Older captures wrote the manifest before trying the checkpoint worker.
    with pytest.raises(ValueError, match='worker failure'):
        snapshot.reviewed_revision(partial, read_manifest(tmp_path))
    with pytest.raises(ValueError, match='worker failure'):
        read_manifest(partial)

    # A deliberately different expectation must flag even two identical, complete reports.
    negative = _cli(
        db_password, 'review', '--run', replay, '--case', '1', '--record',
        answers=('25', '0', 'Deliberate negative control'),
    )
    assert negative.returncode == 1, (negative.stdout, negative.stderr)
    assert (
        f'Event override #{override} receive/reward None taxable=True '
        'count_cost_basis_pnl=True via include_crypto2crypto '
        f'count_entire_amount_spend=False treatment=none events=[{identifier}]'
    ) in negative.stdout
    assert 'legacy=differs history=differs' in negative.stdout
    rerun = _cli(
        db_password, 'replay', '--run', tmp_path, '--against', 'candidate', '--label', 'again',
    )
    assert rerun.returncode == 1, (rerun.stdout, rerun.stderr)
    again = tmp_path / 'again'
    assert json.loads((again / 'legacy_vs_history.json').read_text())['different'] is False
    assert json.loads((again / 'baseline_vs_history.json').read_text())['different'] is False
    assert json.loads((again / 'reviewed.json').read_text())['history_counts'] == {'differs': 1}
    assert 'negative control' not in (again / 'summary.md').read_text()


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_pnl_diff_isolated_capture_replay(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier DSR deposit changes basis. After splitting the withdrawal, totals still tie."""
    # Exercise redirected CLI output with a Windows code page on every platform.
    monkeypatch.setenv('PYTHONIOENCODING', 'cp1252')
    _load_default_accounting_rules(database)
    sale = swap_group(
        at=40, group_id='sale', location=LOCATION_ETHEREUM, location_label=DEFAULT_EVM_ADDRESS,
        spend=(A_DAI, '1050'), receive=(A_USD, '1155'),
    )
    for leg in sale:
        leg.timestamp = TimestampMS(leg.timestamp + 999)
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
            auto_create_profit_events=True,
        ))
        assert DBHistoryEvents(database).add_history_events(cursor, [
            *swap_group(
                at=10, group_id='buy', location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS, spend=(A_USD, '1000'), receive=(A_DAI, '1000'),
            ),
            evm_event(
                at=20, amount='1000', asset=A_DAI, counterparty=CPT_DSR,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            ),
            evm_event(
                at=30, amount='1050', asset=A_DAI, counterparty=CPT_DSR,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            ),
            *sale,
        ]) == 6
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(A_DAI, A_USD, HistoricalPriceOracle.MANUAL, ts(30), Price(ONE)),
    ])
    user_db = database.user_data_dir / USERDB_NAME
    output = tmp_path / 'capture'
    run = _cli(
        db_password, 'run', '--db', user_db, '--global-db', GlobalDBHandler().filepath(),
        '--out', output, '--from-ts', str(ts(21)), '--to-ts', str(ts(40)), '--method', 'HIFO',
        '--check-replay', '--limit', '1',
    )
    assert run.returncode == 1, (run.stdout, run.stderr)
    assert 'method hifo' in run.stdout
    assert 'Groups for review: 2' in run.stdout
    assert not any(path.is_dir() for path in output.iterdir())
    assert (output / GLOBALDB_NAME).is_file()
    assert not (output / 'review.db').exists()
    assert (output / USERDB_NAME).read_bytes()[:16] != b'SQLite format 3\x00'
    manifest = read_manifest(output)
    assert manifest['inputs']['events_through_end'] == 6
    assert manifest['inputs']['events_in_period'] == 3
    legacy = Result.load(output / 'legacy.json')
    current = Result.load(output / 'history.json')
    assert legacy.inputs == current.inputs
    assert legacy.details['legacy_end_boundary_events'] == 2
    assert legacy.total.taxable == current.total.taxable == 155
    assert legacy.gaps['missing_acquisitions'] == 1
    assert current.gaps['open_issues'] > 0
    assert legacy.failures == current.failures == []
    diff = json.loads((output / 'legacy_vs_history.json').read_text())
    assert [group['delta']['taxable'] for group in diff['groups']] == ['50', '-50']
    assert current.details['changed_profit_groups'] == [diff['groups'][0]['group']]
    assert diff['groups'][1]['group'] == 'sale'
    assert diff['groups'][1]['before_entries'][0]['event_id'] is None
    checkpoint = json.loads((output / 'history_vs_checkpoint.json').read_text())
    assert checkpoint['different'] is False
    assert checkpoint['failures'] == []
    assert Result.load(output / 'checkpoint.json').details['checkpoint_used'] is None
    assert 'No earlier cost basis checkpoint was available' in run.stdout
    assert 'sale' not in (output / 'summary.md').read_text()

    review = _cli(
        db_password, 'review', '--run', output, '--case', '1', '--record',
        answers=('50', '0', 'Private check of returned principal and interest'),
    )
    assert review.returncode == 0, (review.stdout, review.stderr)
    assert 'withdrawal/withdraw from protocol 1050' in review.stdout
    assert 'deposit/deposit to protocol 1000' in review.stdout
    assert "trade/spend 1000 'USD'" in review.stdout
    assert 'Recorded quote in USD: 1' in review.stdout
    assert 'legacy=missing history=matches' in review.stdout
    assert 'receive/reward' in review.stdout
    assert 'amount 50, taxable 50' in review.stdout
    unreviewed = _cli(db_password, 'review', '--run', output, '--unreviewed')
    assert unreviewed.returncode == 0
    assert '1 matching group.' in unreviewed.stdout and '#2' in unreviewed.stdout

    # Neither the generated reward nor the temporary cost basis method reached the original.
    with database.conn.read_ctx() as cursor:
        assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 6
        assert database.get_settings(cursor).cost_basis_method.serialize() == 'fifo'
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=False))
    replay = _cli(db_password, 'replay', '--run', output, '--label', 'head')
    assert replay.returncode == 1, (replay.stdout, replay.stderr)
    assert fingerprints(output) == manifest['files']
    assessed = json.loads((output / 'head' / 'reviewed.json').read_text())
    assert assessed['history_counts'] == {'matches': 1}
    assert 'Private check' not in (output / 'head' / 'summary.md').read_text()
    checked = _cli(db_password, 'review', '--run', output / 'head', '--check')
    assert checked.returncode == 0
    assert 'legacy=missing history=matches' in checked.stdout
    listed = _cli(
        db_password, 'review', '--run', output / 'head', '--counterparty', CPT_DSR,
        '--asset', A_DAI.identifier, '--kind', 'receive/reward', '--change', 'unchanged',
    )
    assert listed.returncode == 0
    assert '#1' in listed.stdout and '#2' not in listed.stdout
    replay_diff = json.loads((output / 'head' / 'legacy_vs_history.json').read_text())
    assert [g['change'] for g in replay_diff['groups']] == ['unchanged', 'unchanged']
    same = json.loads((output / 'head' / 'baseline_vs_history.json').read_text())
    assert same['different'] is False
    assert same['failures'] == []
    assert same['exit_code'] == 2  # Missing history remains visible despite agreement.

    reviewed = _cli(
        db_password, 'replay', '--run', output, '--against', 'head', '--label', 'follow-up',
    )
    assert reviewed.returncode == 1, (reviewed.stdout, reviewed.stderr)
    review_dir = output / 'follow-up'
    assert 'reference_revision' in json.loads((review_dir / 'manifest.json').read_text())
    assert json.loads((review_dir / 'baseline_vs_history.json').read_text()) == same
    (review_dir / 'prices.json').write_text('[]')
    with pytest.raises(ValueError, match='Reviewed replay changed'):
        snapshot.reviewed_revision(review_dir, manifest)

    (output / 'legacy.json').write_text('{}')
    failed = _cli(db_password, 'replay', '--run', output, '--label', 'other')
    assert failed.returncode == 2
    assert 'baseline or its snapshots changed' in failed.stderr
    assert not (output / 'other').exists()


@REQUIRES_LEGACY
def test_pnl_capture_rejects_bad_password(database: DBHandler, tmp_path: Path) -> None:
    output = tmp_path / 'rejected'
    failed = _cli(
        'wrong-secret', 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', GlobalDBHandler().filepath(), '--year', '2023', '--out', output,
    )
    assert failed.returncode == 2
    assert 'Check password' in failed.stderr
    assert 'wrong-secret' not in failed.stderr + failed.stdout
    assert not output.exists()


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_pnl_bad_event_still_runs_both_workers(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
) -> None:
    """Reproduce the invalid receive/fee combination in the v50 upgrade fixture."""
    with database.user_write() as cursor:
        identifier = DBHistoryEvents(database).add_history_event(cursor, evm_event(
            at=10, amount='10', asset=A_USD, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
        ))
        cursor.execute("UPDATE history_events SET subtype='fee' WHERE identifier=?", (identifier,))

    output = tmp_path / 'failed'
    run = _cli(
        db_password, 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', GlobalDBHandler().filepath(), '--year', '2023', '--out', output,
    )
    assert run.returncode == 2, (run.stdout, run.stderr)
    assert 'Running history' in run.stdout
    failure = json.loads((output / 'failure.json').read_text())
    assert 'legacy' in failure['workers']
    assert 'receive, fee' in (output / 'legacy.log').read_text()
    assert (output / 'history.json').exists() or 'history' in failure['workers']
    assert not (output / 'legacy_vs_history.json').exists()
    assert not any(path.is_dir() for path in output.iterdir())


def test_legacy_price_failure_redirected_output(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redirecting a diagnostic on Windows must not lose a non-Latin trade identifier."""
    monkeypatch.setenv('PYTHONIOENCODING', 'cp1252')
    report = Result()
    report.details['price_failures'] = [{
        'group': (group := '取引-3'), 'location': 'kraken', 'event_id': 123,
        'asset': 'SOL', 'timestamp_ms': 10000, 'from_asset': 'ETH', 'to_asset': 'USD',
        'time': 10, 'processed': 0, 'before_period': False,
    }]
    report.save(tmp_path / 'legacy.json')
    snapshot.write_json(tmp_path / 'manifest.json', {
        'version': snapshot.FORMAT_VERSION,
        'files': fingerprints(tmp_path, ('legacy.json',)),
    })
    result = _cli('', 'review', '--run', tmp_path, '--legacy-price-failures', '--asset', 'SOL')
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"  {group!a} at 'kraken', source 123 'SOL' at 10000 ms [no rows]",
        "    Missing 'ETH' to 'USD' at 10 s",
        '1 matching legacy price failure.',
    ]


@REQUIRES_LEGACY
@pytest.mark.parametrize('quoted', [False, True])
@pytest.mark.parametrize('later_sale', [False, True])
def test_pnl_legacy_price_failure(
        database: DBHandler,
        tmp_path: Path,
        quoted: bool,
        later_sale: bool,
) -> None:
    """The first sale breaks even. Skipping it changes which lot the next sale consumes."""
    from rotkehlchen.history.price import PriceHistorian
    from tools.pnl_diff.compare import compare

    _load_default_accounting_rules(database)
    events: list[HistoryBaseEntry] = [history_event(
        at=0, location=LOCATION_KRAKEN, location_label='exchange',
        event_type=HistoryEventType.EXCHANGE_TRANSFER,
        event_subtype=HistoryEventSubType.RECEIVE, asset=A_USD, amount=250,
    )]
    for at, (spend, receive, fee) in enumerate((
        ((A_USD, '99.99'), (A_SOL, '2.02'), None),
        ((A_USD, '140'), (A_SOL, '2'), None),
        ((A_SOL, '2'), (A_USD, '100'), (A_SOL, '0.02')),
        ((A_SOL, '2'), (A_USD, '180'), None),
    ), start=1):
        if at == 4 and not later_sale:
            break
        events.extend(swap_group(
            at=at, group_id=f'trade-{at}', location=LOCATION_KRAKEN,
            location_label='exchange', spend=spend, receive=receive, fee=fee,
        ))
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(), auto_create_profit_events=False,
            include_fees_in_cost_basis=True, cost_basis_method=CostBasisMethod.FIFO,
        ))
        DBHistoryEvents(database).add_history_events(cursor, events)

    prices = FrozenPrices(tmp_path / 'prices.json')
    prices.quotes['SOL', 'USD', ts(3)] = '50' if quoted else None
    with patch.object(PriceHistorian, '__new__', lambda _cls: prices):
        import_module('tools.pnl_diff.legacy').run_legacy(
            database, ts(0), ts(4), legacy := Result(), prices,
        )
        history.run_history(database, ts(0), ts(4), current := Result())

    diff = compare(legacy, current)
    assert not diff['failures']
    assert diff['exit_code'] == (0 if quoted else 1 if later_sale else 2)
    assert current.total.total == (40 if later_sale else 0)
    assert legacy.total.total == (current.total.total if quoted or not later_sale else 81)
    assert [row['group'] for row in diff['groups']] == (
        ['trade-4'] if later_sale and not quoted else []
    )
    assert len(legacy.details['missing_prices']) == int(not quoted)
    assert [row['group'] for row in legacy.details['price_failures']] == (
        [] if quoted else ['trade-3']
    )
    if not quoted:
        assert all(row.group != 'trade-3' for row in legacy.entries)
        assert any(row.group == 'trade-3' for row in current.entries)


@REQUIRES_LEGACY
@pytest.mark.parametrize('include_fees', [True, False])
def test_pnl_legacy_shared_fee_quote(
        database: DBHandler,
        tmp_path: Path,
        include_fees: bool,
) -> None:
    """Expensing a third-asset fee prices it after both trade legs have been booked."""
    from rotkehlchen.history.price import PriceHistorian

    _load_default_accounting_rules(database)
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
            include_fees_in_cost_basis=include_fees,
        ))
        for group in ('first', 'second'):
            DBHistoryEvents(database).add_history_events(cursor, swap_group(
                at=10, group_id=group, location=LOCATION_KRAKEN, location_label='exchange',
                spend=(A_SOL, 1), receive=(A_USD, 50), fee=(A_ETH, '0.01'),
            ))
    prices = FrozenPrices(tmp_path / 'prices.json')
    prices.quotes['ETH', 'USD', ts(10)] = None
    with patch.object(PriceHistorian, '__new__', lambda _cls: prices):
        import_module('tools.pnl_diff.legacy').run_legacy(
            database, ts(11 if include_fees else 10), ts(20), report := Result(), prices,
        )
    assert not report.failures
    assert report.gaps['missing_prices'] == 1
    failures = report.details['price_failures']
    assert [row['group'] for row in failures] == ['first', 'second']
    assert failures[0]['event_id'] != failures[1]['event_id']
    for row in failures:
        assert row['asset'] == 'SOL'
        assert (row['from_asset'], row['to_asset'], row['time']) == ('ETH', 'USD', ts(10))
        assert row['processed'] == (0 if include_fees else 2)
        assert row['before_period'] is include_fees
    assert [row.group for row in report.entries if row.asset == 'SOL'] == (
        [] if include_fees else ['first', 'second']
    )


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.parametrize('delayed_quote', [False, True])
def test_pnl_compound_redemption_basis(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
        price_historian: PriceHistorian,
        delayed_quote: bool,
) -> None:
    """Both engines can agree on a loss if a share is valued at the underlying unit price."""
    _load_default_accounting_rules(database)
    with GlobalDBHandler().conn.write_ctx() as cursor:
        cursor.execute(
            'INSERT OR REPLACE INTO underlying_tokens_list'
            '(identifier, weight, parent_token_entry) VALUES(?, ?, ?)',
            (A_DAI.identifier, '1', A_CDAI.identifier),
        )
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(A_DAI, A_USD, HistoricalPriceOracle.MANUAL, ts(20), Price(ONE)),
    ])
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        DBHistoryEvents(database).add_history_events(cursor, [
            # Fund the purchase before the reporting year.
            evm_event(
                at=1672531199, amount='200', asset=A_USD, event_type=HistoryEventType.RECEIVE,
            ),
            *swap_group(
                at=10, group_id='buy', location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_USD, '200'), receive=(A_CDAI, '10000'),
            ),
            evm_event(
                at=20, amount='5000', asset=A_CDAI, counterparty=CPT_COMPOUND,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.RETURN_WRAPPED,
                tx_ref=(tx_ref := make_evm_tx_hash()),
            ),
            evm_event(
                at=20, amount='100', asset=A_DAI, counterparty=CPT_COMPOUND,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.REDEEM_WRAPPED, tx_ref=tx_ref, sequence_index=1,
            ),
            *swap_group(
                at=30, group_id='sale', location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS, spend=(A_DAI, '100'), receive=(A_USD, '110'),
            ),
        ])
    if delayed_quote:
        # Seed the actual fallback basis and a sale checkpoint before the oracle answers.
        database.invalidate_outdated_historical_balances()
        database.invalidate_outdated_cost_basis()
        with (
            patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
            patch(
                'rotkehlchen.tasks.cost_basis.PriceHistorian',
                return_value=FrozenPrices(tmp_path / 'initial.json'),
            ),
        ):
            history.run_history(database, ts(0), ts(40), initial := Result())
        assert not initial.failures
        assert initial.total == Pnl(FVal(10))
        with database.conn.read_ctx() as cursor:
            assert cursor.execute(
                'SELECT COUNT(*) FROM cost_basis_checkpoints WHERE timestamp BETWEEN ? AND ?',
                (ts(20) * 1000, ts(30) * 1000),
            ).fetchone()[0] > 0

        price_historian.set_oracles_order([HistoricalPriceOracle.DEFILLAMA])
        with (
            patch.object(price_historian._defillama, 'can_query_history', return_value=True),
            patch.object(
                price_historian._defillama, 'query_historical_price',
                return_value=(quote := Price(FVal('0.018'))),
            ) as query,
        ):
            assert price_historian.query_historical_price(A_CDAI, A_USD, ts(20)) == quote
            query.assert_called_once()
    else:
        GlobalDBHandler.add_historical_prices([
            HistoricalPrice(
                A_CDAI, A_USD, HistoricalPriceOracle.MANUAL, ts(20), Price(FVal('0.02')),
            ),
        ])
    run = _cli(
        db_password, 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', GlobalDBHandler().filepath(), '--year', '2023',
        '--out', (output := tmp_path / 'run'), '--check-replay',
    )
    assert run.returncode == 0, (run.stdout, run.stderr)
    for engine in ('legacy', 'history', 'checkpoint'):
        result = Result.load(output / f'{engine}.json')
        assert result.total == result.assets[A_DAI.identifier] == Pnl(
            FVal(20 if delayed_quote else 10),
        )
    if delayed_quote:
        assert result.details['seeded'] is False
        assert 0 < result.details['checkpoint_available'] <= result.details['replay_from_ms']


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_pnl_diff_legacy_callback(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
) -> None:
    """Aave V2 emits additional legacy income on the redeem leg of the withdrawal."""
    _load_default_accounting_rules(database)
    adai = Asset('eip155:1/erc20:0x028171bCA77440897B824Ca71D1c56caC55b68A3')
    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=10, group_id='buy', location=LOCATION_ETHEREUM, location_label=DEFAULT_EVM_ADDRESS,
            spend=(A_USD, '100'), receive=(A_DAI, '100'),
        ),
    ]
    for at, amount, legs in (
        (20, '100', (
            (A_DAI, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED),
            (adai, HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED),
        )),
        (30, '120', (
            (adai, HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED),
            (A_DAI, HistoryEventType.WITHDRAWAL, HistoryEventSubType.REDEEM_WRAPPED),
        )),
    ):
        tx_ref = make_evm_tx_hash()
        events.extend(evm_event(
            at=at, amount=amount, asset=asset, counterparty=CPT_AAVE_V2,
            event_type=kind, event_subtype=subtype, tx_ref=tx_ref, sequence_index=index,
        ) for index, (asset, kind, subtype) in enumerate(legs))
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
            auto_create_profit_events=True,
        ))
        DBHistoryEvents(database).add_history_events(cursor, events)
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(asset, A_USD, HistoricalPriceOracle.MANUAL, ts(30), Price(ONE))
        for asset in (A_DAI, adai)
    ])
    output = tmp_path / 'run'
    run = _cli(
        db_password, 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', GlobalDBHandler().filepath(), '--year', '2023', '--out', output,
    )
    assert run.returncode == 1, (run.stdout, run.stderr)
    diff = json.loads((output / 'legacy_vs_history.json').read_text())
    assert diff['total']['before']['taxable'] == '20'
    assert diff['total']['delta']['taxable'] == '-20'
    group, = diff['groups']
    assert group['group'] == events[-1].group_identifier
    # Only the interest is realized. The non-taxable return of principal adds inventory.
    assert [entry['pnl']['taxable'] for entry in group['before_entries']] == ['20']
    assert {e['counterparty'] for e in group['before_entries']} == {CPT_AAVE_V2}
    # The DAI case has no contribution for the aDAI spent in the same transaction.
    review = _cli(db_password, 'review', '--run', output, '--case', '1')
    assert review.returncode == 0, (review.stdout, review.stderr)
    assert "spend/return wrapped 'aave-v2' taxable=False" in review.stdout
    assert 'spend/return wrapped None taxable=False' in review.stdout
    assert 'trade/spend None taxable=' not in review.stdout  # Earlier purchase only.
    rules = json.loads((output / 'history.json').read_text())['details']['profile_rules']
    assert any(
        rule['kind'] == 'trade/spend' and rule['accounting_treatment'] == 'swap'
        for rule in rules
    )


def test_pnl_review_related_rules(capsys: pytest.CaptureFixture[str]) -> None:
    """Distinguish old captures from explicit nulls and limit overrides to this group."""
    old = {
        'kind': 'spend/return wrapped', 'counterparty': None, 'event_ids': None,
        'taxable': False, 'linked_setting': 'include_crypto2crypto',
    }
    group: dict[str, Any] = {'before_entries': [], 'after_entries': []}
    sources: dict[int, tuple[str, str | None]] = {7: ('spend/return wrapped', CPT_AAVE_V2)}
    pnl_review._show_rules(group=group, rules=[{**old, 'id': 1}], sources=sources)
    assert capsys.readouterr().out.strip() == (
        'Related rule #1 spend/return wrapped None taxable=False via include_crypto2crypto '
        'treatment=not recorded'
    )
    pnl_review._show_rules(
        group=group,
        rules=[
            {
                **old, 'id': 2, 'event_ids': [7, 9], 'linked_setting': None,
                'accounting_treatment': 'basis transfer',
            },
            {**old, 'id': 3, 'event_ids': [8]},
        ],
        sources=sources,
    )
    assert capsys.readouterr().out.strip() == (
        'Event override #2 spend/return wrapped None taxable=False treatment=basis transfer '
        'events=[7]'
    )


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
@pytest.mark.parametrize('taxable_reward', [True, False])
def test_pnl_cross_chain_reward_source(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
        taxable_reward: bool,
) -> None:
    """GRT migration income belongs to Arbitrum but the source event is on Ethereum."""
    _load_default_accounting_rules(database)
    DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.REWARD,
        counterparty=CPT_THEGRAPH,
        rule=BaseEventSettings(
            taxable=taxable_reward, count_entire_amount_spend=False, count_cost_basis_pnl=True,
        ),
        links={},
        force_update=True,
    )
    events = [
        evm_event(
            at=1, amount='900', asset=A_GRT, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
        ),
        evm_event(
            at=2, amount='900', asset=A_GRT, event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET, counterparty=CPT_THEGRAPH,
        ),
        evm_event(
            at=3, amount='1000', asset=A_GRT, event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE, counterparty=CPT_THEGRAPH,
            extra_data={'delegator_l2': TEST_ADDR2},
        ),
        evm_event(
            at=4, amount='1005', asset=A_GRT_ARB, event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REMOVE_ASSET, counterparty=CPT_THEGRAPH,
            location=LOCATION_ARBITRUM_ONE, location_label=TEST_ADDR2,
        ),
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
            auto_create_profit_events=True,
        ))
        DBHistoryEvents(database).add_history_events(cursor, events)
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(asset, A_USD, HistoricalPriceOracle.MANUAL, ts(3), Price(FVal(4)))
        for asset in (A_GRT, A_GRT_ARB)
    ])
    output = tmp_path / 'migration'
    run = _cli(
        db_password, 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', GlobalDBHandler().filepath(), '--year', '2023', '--out', output,
    )
    assert run.returncode == 1, (run.stdout, run.stderr)
    withdrawal, *others = json.loads((output / 'legacy_vs_history.json').read_text())['groups']
    assert withdrawal['before']['taxable'] == '4020'
    if taxable_reward:
        assert withdrawal['after']['taxable'] == '20'  # 1005 less the 1000 migrated
        migration, = others
        assert migration['location'] == LOCATION_ARBITRUM_ONE
        assert migration['after']['taxable'] == '400'  # 1000 less the 900 delegated
    else:
        assert withdrawal['after']['taxable'] == '0'
        assert others == []
    review = _cli(
        db_password, 'review', '--run', output, '--case', '2' if taxable_reward else '1',
        '--context-asset', A_GRT.identifier,
    )
    assert review.returncode == 0, (review.stdout, review.stderr)
    assert f"receive/reward 'thegraph' taxable={taxable_reward}" in review.stdout
    assert 'informational/none 1000' in review.stdout
    assert 'staking/deposit asset 900' in review.stdout


def test_pnl_detects_missing_margin_settlement(database: DBHandler) -> None:
    position = MarginPosition(
        location=LOCATION_BITMEX, open_time=ts(1), close_time=ts(2), profit_loss=FVal(5),
        pl_currency=A_DAI, fee=FVal('0.01'), fee_currency=A_DAI, link='settlement',
    )
    pnl, fee = margin_events(position)
    with database.user_write() as cursor:
        database.add_margin_positions(cursor, [position])
        DBHistoryEvents(database).add_history_event(cursor, pnl)
    record_inputs(database, ts(1), ts(2), result := Result())
    assert result.gaps['unmatched_margin_legs'] == 1
    assert result.details['unmatched_margin_groups'] == [fee.group_identifier]
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, fee)
    record_inputs(database, ts(1), ts(2), result := Result())
    assert 'unmatched_margin_legs' not in result.gaps


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
@pytest.mark.parametrize(('asset', 'status'), [(A_USD, 0), (A_DAI, 2)])
def test_pnl_ignored_and_unpriced_rewards(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
        asset: Asset,
        status: int,
) -> None:
    _load_default_accounting_rules(database)
    rewards = [
        evm_event(
            at=10 + i, amount='10', asset=currency, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.REWARD,
        ) for i, currency in enumerate((asset, A_USD, A_ETH))
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        DBHistoryEvents(database).add_history_events(cursor, rewards)
        database.add_to_ignored_action_ids(cursor, [rewards[1].group_identifier])
        database.add_to_ignored_assets(cursor, A_ETH)

    run = _cli(
        db_password, 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', GlobalDBHandler().filepath(), '--year', '2023', '--out', tmp_path / 'run',
    )
    assert run.returncode == status, (run.stdout, run.stderr)
    for engine in ('legacy', 'history'):
        report = Result.load(tmp_path / 'run' / f'{engine}.json')
        assert [e.group for e in report.entries] == [rewards[0].group_identifier]
        if asset == A_USD:
            assert report.total.taxable == 10
            assert report.gaps == {}
        else:
            assert report.entries[0].pnl is None
            assert report.gaps['price_misses'] == report.gaps['unpriced_events'] == 1


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_pnl_non_taxable_receipts(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
) -> None:
    """Keep acquisitions in inventory without reporting a realized zero or a missing gain."""
    _load_default_accounting_rules(database)
    receipts = [
        evm_event(
            at=10 + i, amount='10', asset=currency, event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
        ) for i, currency in enumerate((A_DAI, A_ETH))
    ]
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
        ))
        identifiers: list[int] = []
        for event in receipts:
            identifier = DBHistoryEvents(database).add_history_event(cursor, event)
            assert identifier is not None
            identifiers.append(identifier)
    DBAccountingRules(database).add_accounting_rule(
        event_type=HistoryEventType.RECEIVE, event_subtype=HistoryEventSubType.NONE,
        counterparty=None,
        rule=BaseEventSettings(
            taxable=False, count_entire_amount_spend=False, count_cost_basis_pnl=False,
        ),
        links={},
        event_ids=identifiers,
    )
    GlobalDBHandler.add_historical_prices([
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.MANUAL, ts(11), Price(FVal(2))),
    ])
    output = tmp_path / 'run'
    run = _cli(
        db_password, 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', GlobalDBHandler().filepath(), '--year', '2023', '--out', output,
    )
    assert run.returncode == 2, (run.stdout, run.stderr)
    for engine in ('legacy', 'history'):
        report = Result.load(output / f'{engine}.json')
        assert report.entries == []
        assert 'unpriced_events' not in report.gaps
        assert report.gaps['price_misses'] == 1
    diff = json.loads((output / 'legacy_vs_history.json').read_text())
    assert diff['groups'] == []
    assert diff['one_sided_groups']['before_only'] == []


def test_pnl_unpriced_receipt_lookup_by_event(database: DBHandler) -> None:
    """Each missing price should look up its event even when many receipts share an asset."""
    with database.conn.read_ctx() as cursor:
        with patch.object(cursor, 'execute', wraps=cursor.execute) as execute:
            history._unpriced_receipts(cursor)

        statement, bindings = execute.call_args.args
        plan = [row[3] for row in cursor.execute(f'EXPLAIN QUERY PLAN {statement}', bindings)]
        assert any('SEARCH b ' in step and 'event_identifier=?' in step for step in plan), plan


@pytest.mark.parametrize('wallet_based', [False, True])
def test_pnl_unpriced_receipt_through_transfer(
        database: DBHandler,
        tmp_path: Path,
        wallet_based: bool,
) -> None:
    """Only the receiving wallet runs out of the first lot during the second sale."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    for address in (DEFAULT_EVM_ADDRESS, SECOND_EVM_ADDRESS):
        track_blockchain_account(database, address)
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(), auto_create_profit_events=False,
            wallet_based_cost_tracking=wallet_based,
        ))
        events = DBHistoryEvents(database)
        receipt = events.add_history_event(cursor, evm_event(
            at=10, amount='10', event_type=HistoryEventType.RECEIVE,
        ))
        events.add_history_events(cursor, [
            evm_event(
                at=20, amount='6', event_type=HistoryEventType.TRANSFER,
                address=SECOND_EVM_ADDRESS,
            ),
            evm_event(
                at=30, amount='2', event_type=HistoryEventType.RECEIVE,
                location_label=SECOND_EVM_ADDRESS,
            ),
        ])
        sales = [events.add_history_event(cursor, evm_event(
            at=at, amount=amount, event_type=HistoryEventType.SPEND,
            location_label=SECOND_EVM_ADDRESS,
        )) for at, amount in ((40, '4'), (50, '3'))]

    prices = FrozenPrices(tmp_path / 'prices.json')
    prices.quotes = {
        ('ETH', 'USD', ts(10)): None, ('ETH', 'USD', ts(30)): '5',
        ('ETH', 'USD', ts(40)): '7.5', ('ETH', 'USD', ts(50)): '7.5',
    }
    database.invalidate_outdated_historical_balances()
    database.invalidate_outdated_cost_basis()
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian', return_value=prices),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        second_gain = '17.5' if wallet_based else '22.5'
        for replay in (False, True):
            history.run_history(database, ts(35), ts(60), result := Result(), replay=replay)
            assert not result.failures
            assert [e.pnl for e in result.entries] == [Pnl(FVal(30)), Pnl(FVal(second_gain))]
            if replay:
                assert result.details['checkpoint_available'] > ts(20) * 1000
            assert result.details['provisional_disposals'] == [
                (sales[0], 'ETH', receipt, '4'),
                (sales[1], 'ETH', receipt, '2' if wallet_based else '3'),
            ]
            assert result.gaps['provisional_disposals'] == 2

        # A known zero price gives the same gains, but resolves the missing-price dependency.
        for price, gains, remaining in (
                ('0', ('30', second_gain), '5' if wallet_based else '10'),
                ('5', ('10', '7.5'), '5' if wallet_based else '25'),
        ):
            prices.quotes['ETH', 'USD', ts(10)] = price
            with database.user_write() as cursor:
                mark_stale_from_ts(cursor, TimestampMS(ts(10) * 1000))
            for replay in (True, False):
                history.run_history(database, ts(35), ts(60), result := Result(), replay=replay)
                assert not result.failures
                assert [e.pnl for e in result.entries] == [Pnl(FVal(gain)) for gain in gains]
                assert result.details['provisional_disposals'] == []
                assert 'provisional_disposals' not in result.gaps
                with database.conn.read_ctx() as cursor:
                    assert cursor.execute(
                        'SELECT post_spend_basis_remaining FROM event_cost_basis '
                        'WHERE event_identifier=?', (sales[1],),
                    ).fetchone() == (remaining,)


@pytest.mark.parametrize('source', ['validator', 'delegation', 'uncovered'])
def test_unpriced_withdrawal_reward(
        database: DBHandler,
        tmp_path: Path,
        source: str,
) -> None:
    """Trace the reward across the report boundary without pricing the returned principal."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    items: list[HistoryBaseEntry]
    if source == 'delegation':
        add_accounting_rule(
            database, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, CPT_THEGRAPH,
        )
        asset, principal, reward = A_GRT, 100, 5
        items = [
            evm_event(10, principal, HistoryEventType.RECEIVE, asset=asset),
            evm_event(
                20, principal, HistoryEventType.STAKING, HistoryEventSubType.DEPOSIT_ASSET,
                asset=asset, counterparty=CPT_THEGRAPH,
            ),
            evm_event(
                30, principal + reward, HistoryEventType.STAKING, HistoryEventSubType.REMOVE_ASSET,
                asset=asset, counterparty=CPT_THEGRAPH,
            ),
        ]
    else:
        add_eth2_validators(database, withdrawal_address=DEFAULT_EVM_ADDRESS)
        asset, principal, reward = A_ETH, 32, 1
        items = [] if source == 'uncovered' else [
            evm_event(10, principal, HistoryEventType.RECEIVE),
            EthDepositEvent(
                tx_ref=make_evm_tx_hash(), validator_index=42, sequence_index=0,
                timestamp=ts_ms(20), amount=FVal(principal), depositor=DEFAULT_EVM_ADDRESS,
            ),
        ]
        items.append(EthWithdrawalEvent(
            validator_index=42, timestamp=ts_ms(30), amount=FVal(principal + reward),
            withdrawal_address=DEFAULT_EVM_ADDRESS, is_exit=True,
        ))

    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(),
            eth_staking_taxable_after_withdrawal_enabled=True,
            auto_create_profit_events=False,
        ))
        events = DBHistoryEvents(database)
        receipt = [events.add_history_event(cursor, item) for item in items][-1]
        first, second = [events.add_history_event(cursor, evm_event(
            at=at, amount=amount, event_type=HistoryEventType.SPEND, asset=asset,
        )) for at, amount in ((40, principal), (50, reward))]

    prices = FrozenPrices(tmp_path / 'prices.json')
    prices.quotes = {
        (asset.identifier, 'USD', ts(at)): price
        for at, price in ((10, '1000'), (20, '1000'), (30, None), (40, '2500'), (50, '2500'))
    }
    database.invalidate_outdated_historical_balances()
    database.invalidate_outdated_cost_basis()
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian', return_value=prices),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        for replay in (False, True):
            history.run_history(database, ts(35), ts(60), result := Result(), replay=replay)
            assert not result.failures
            if replay:
                assert result.details['checkpoint_available'] is not None
            if source == 'uncovered':
                assert result.details['provisional_disposals'] == []
                assert result.details['ambiguous_provisional_disposals'] == [
                    (first, asset.identifier, receipt), (second, asset.identifier, receipt),
                ]
            else:
                assert result.details['provisional_disposals'] == [
                    (second, asset.identifier, receipt, str(reward)),
                ]
                assert 'ambiguous_provisional_disposals' not in result.gaps


def test_pnl_french_portfolio(database: DBHandler, tmp_path: Path) -> None:
    """Compare replay against the effective portfolio settings without tracing FIFO rates."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_EUR.resolve_to_asset_with_oracles(),
            cost_basis_method=CostBasisMethod.FRANCE,
            wallet_based_cost_tracking=True, include_crypto2crypto=True,
            auto_create_profit_events=False,
        ))
        DBHistoryEvents(database).add_history_events(cursor, [
            evm_event(at=10, amount='2', event_type=HistoryEventType.RECEIVE),
            evm_event(at=20, amount='1', event_type=HistoryEventType.SPEND),
        ])
    record_inputs(database, ts(0), ts(30), inputs := Result())
    assert inputs.inputs['settings']['wallet_based_cost_tracking'] is False
    assert inputs.inputs['settings']['include_crypto2crypto'] is False
    prices = FrozenPrices(tmp_path / 'prices.json')
    prices.quotes = {('ETH', 'EUR', ts(10)): '10', ('ETH', 'EUR', ts(20)): '30'}
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian', return_value=prices),
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
        patch.object(history, '_unpriced_receipts') as trace_lots,
    ):
        for replay in (False, True):
            history.run_history(database, ts(0), ts(30), result := Result(), replay=replay)
            assert not result.failures
            assert result.total == Pnl(FVal(20))
        trace_lots.assert_not_called()


@pytest.mark.parametrize('method', [
    CostBasisMethod.FIFO, CostBasisMethod.LIFO, CostBasisMethod.HIFO, CostBasisMethod.ACB,
    CostBasisMethod.UK,
])
@pytest.mark.parametrize(('purchase_at', 'wallet_based'), [(10, False), (60, True)])
def test_pnl_matched_unpriced_receipt_and_shortfall(
        database: DBHandler,
        tmp_path: Path,
        method: CostBasisMethod,
        purchase_at: int,
        wallet_based: bool,
) -> None:
    """Trace the covered part of a sale even if the matched withdrawal comes after the report."""
    add_nontaxable_receive_rule(database)
    add_accounting_rule(database, HistoryEventType.SPEND)
    withdrawal, = asset_movement(
        at=purchase_at + 10, location=LOCATION_KRAKEN, location_label='kraken',
        subtype=HistoryEventSubType.SPEND, asset=A_ETH, amount='2',
    )
    deposit = evm_event(at=30, amount='2', event_type=HistoryEventType.RECEIVE)
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(
            main_currency=A_USD.resolve_to_asset_with_oracles(), cost_basis_method=method,
            wallet_based_cost_tracking=wallet_based,
            auto_create_profit_events=False,
        ))
        events = DBHistoryEvents(database)
        receipt = events.add_history_event(cursor, history_event(
            at=purchase_at, location=LOCATION_KRAKEN, location_label='kraken',
            event_type=HistoryEventType.RECEIVE, amount='2',
        ))
        withdrawal.identifier = events.add_history_event(cursor, withdrawal)
        deposit.identifier = events.add_history_event(cursor, deposit)
        sale = events.add_history_event(cursor, evm_event(
            at=40, amount='3', event_type=HistoryEventType.SPEND,
        ))
    update_asset_movement_matched_event(
        events_db=events, asset_movement=withdrawal, fee_event=None,
        matched_event=deposit, is_deposit=False,
    )
    prices = FrozenPrices(tmp_path / 'prices.json')
    prices.quotes = {('ETH', 'USD', ts(purchase_at)): None, ('ETH', 'USD', ts(40)): '10'}
    with patch('rotkehlchen.tasks.cost_basis.PriceHistorian', return_value=prices):
        history.run_history(database, ts(35), ts(50), result := Result())
    assert not result.failures
    assert result.total == Pnl(FVal(30))
    assert any(issue[0] == 'missing_cost_basis' for issue in result.details['issues'])
    if method.uses_average_cost:
        assert 'provisional_disposals' not in result.details
    else:
        assert result.details['provisional_disposals'] == [(sale, 'ETH', receipt, '2')]


@REQUIRES_LEGACY
@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_pnl_review_migrated_group(
        user_data_dir: Path,
        globaldb: GlobalDBHandler,
        messages_aggregator: MessagesAggregator,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
) -> None:
    """A v53 margin position only has history event IDs after the accounting upgrade."""
    from rotkehlchen.tests.db.test_db_upgrades import _init_db_with_target_version

    _use_prepared_db(user_data_dir, 'v50_rotkehlchen.db')
    db = _init_db_with_target_version(
        target_version=53, user_data_dir=user_data_dir,
        msg_aggregator=messages_aggregator, resume_from_backup=False,
    )
    with db.conn.write_ctx() as cursor:
        # The upgrade fixture includes obsolete event pairs that no report can deserialize.
        cursor.execute('DELETE FROM history_events')
        cursor.execute('DELETE FROM margin_positions')
        cursor.execute("INSERT OR IGNORE INTO assets(identifier) VALUES ('ETH')")
        cursor.execute(
            'INSERT INTO margin_positions(id, location, close_time, profit_loss, pl_currency) '
            "VALUES ('synthetic', ?, ?, '2', 'ETH')",
            (location_to_v53_char(LOCATION_KRAKEN), ts(10)),
        )
    db.logout()
    output = tmp_path / 'run'
    run = _cli(
        '123', 'run', '--db', user_data_dir / USERDB_NAME, '--global-db', globaldb.filepath(),
        '--from-ts', str(ts(9)), '--to-ts', str(ts(11)), '--out', output,
    )
    assert (output / 'manifest.json').exists(), (run.stdout, run.stderr)
    with snapshot.open_user(output / USERDB_NAME, '123') as user, user.read_ctx() as cursor:
        version = cursor.execute("SELECT value FROM settings WHERE name='version'").fetchone()
        assert version == ('53',)
    with patch.object(pnl_review, 'read_password', return_value='123'):
        ids = pnl_review._source_events(
            args=argparse.Namespace(run=output, password_stdin=True, prior=0, context_asset=None),
            root=output,
            group={
                'asset': 'ETH', 'location': LOCATION_KRAKEN, 'group': 'margin_position_synthetic',
                'timestamp_ms': ts(10) * 1000,
            },
            currency='USD',
        )
    assert len(ids) == 1
    evidence = capsys.readouterr().out
    assert "'kraken' 'margin_position_synthetic'" in evidence
    assert "margin/profit 2 'ETH'" in evidence
    assert 'review.db' in read_manifest(output)['files']
    (output / 'review.db').unlink()
    with pytest.raises(ValueError, match='snapshots changed'):
        read_manifest(output)


@pytest.mark.parametrize(('available', 'used', 'message'), [
    (None, None, 'No earlier cost basis checkpoint was available'),
    (20, None, 'did not use one'),
    (20, 10, 'restored an earlier cost basis checkpoint'),
    (20, 20, 'restored the latest available cost basis checkpoint'),
])
def test_pnl_checkpoint_summary(
        available: int | None,
        used: int | None,
        message: str,
) -> None:
    result = Result(details={'checkpoint_available': available, 'checkpoint_used': used})
    assert message in cli._checkpoint_note(result)
    result.failures.append('incomplete')
    assert 'incremental pass failed' in cli._checkpoint_note(result)


def _prepare_replay_events(database: DBHandler) -> None:
    _load_default_accounting_rules(database)
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=False))
        DBHistoryEvents(database).add_history_events(cursor, [
            evm_event(
                at=i, amount='10', asset=A_DAI, event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.REWARD,
            ) for i in (10, 20, 30)
        ])
    database.invalidate_outdated_historical_balances()
    database.invalidate_outdated_cost_basis()


@pytest.mark.parametrize('pending', ['balances', 'cost_basis', 'neither'])
def test_pnl_replay_settles_pending_work(
        database: DBHandler,
        pending: str,
) -> None:
    _prepare_replay_events(database)
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as prices,
        patch('rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL', 1),
    ):
        prices.return_value.query_historical_price.return_value = Price(ONE)
        history._process(database, initial := Result())
        assert not initial.failures
        if pending != 'neither':
            with database.user_write() as cursor:
                mark_stale_from_ts(
                    cursor, 0,
                    include_balances=pending == 'balances',
                    include_cost_basis=pending == 'cost_basis',
                )
        history._replay(database, ts(40), replay := Result())
        assert not replay.failures
        assert replay.details['seeded'] is (pending != 'neither')
        assert replay.details['replay_from_ms'] == ts(30) * 1000
        assert 0 < replay.details['checkpoint_available'] <= replay.details['replay_from_ms']
        assert replay.details['checkpoint_used'] == replay.details['checkpoint_available']
    with database.conn.read_ctx() as cursor:
        for key in (DBCacheStatic.STALE_BALANCES_FROM_TS, DBCacheStatic.STALE_COST_BASIS_FROM_TS):
            assert database.get_static_cache(cursor, key) is None


@pytest.mark.parametrize(('case', 'expected'), [
    ('other_method', None),
    ('orphan', 20),
    ('no_checkpoint', None),
])
def test_pnl_replay_records_the_accepted_checkpoint(
        database: DBHandler,
        case: str,
        expected: int | None,
) -> None:
    _prepare_replay_events(database)
    with (
        patch('rotkehlchen.tasks.cost_basis.PriceHistorian') as prices,
        patch(
            'rotkehlchen.tasks.cost_basis.COST_BASIS_CHECKPOINT_INTERVAL',
            10 if case == 'no_checkpoint' else 1,
        ),
    ):
        prices.return_value.query_historical_price.return_value = Price(ONE)
        history._process(database, initial := Result())
        assert not initial.failures
        if case == 'other_method':
            with database.user_write() as cursor:
                state = json.loads(cursor.execute(
                    'SELECT state FROM cost_basis_checkpoints WHERE timestamp=?',
                    (ts(30) * 1000,),
                ).fetchone()[0])
                state['method'] = 'lifo' if state['method'] == 'fifo' else 'fifo'
                cursor.execute(
                    'UPDATE cost_basis_checkpoints SET state=? WHERE timestamp=?',
                    (json.dumps(state), ts(30) * 1000),
                )

        # A deserialized checkpoint can still be rejected by the transfer match check.
        with patch(
            'rotkehlchen.accounting.cost_basis.matched_transfers.'
            'AssetMovementMatches.check_checkpoint',
            side_effect=[(None, True), (None, False)] if case == 'orphan' else [],
        ) as validate:
            history._replay(database, ts(40), replay := Result())

    assert not replay.failures
    assert replay.details['seeded'] is False
    assert validate.call_count == (2 if case == 'orphan' else 0)
    assert replay.details['checkpoint_available'] == (
        None if case == 'no_checkpoint' else ts(30) * 1000
    )
    assert replay.details['checkpoint_used'] == (None if expected is None else ts(expected) * 1000)


@pytest.mark.parametrize('use_in_memory_globaldb', [False])
def test_pnl_snapshot_rejects_concurrent_commit(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    vacuum = snapshot.DBConnection.vacuum_into

    def concurrent_commit(connection: DBConnection, target: Path) -> None:
        vacuum(connection, target)
        if target.name == USERDB_NAME:
            with database.user_write() as cursor:
                database.add_to_ignored_action_ids(cursor, ['new ignored group'])

    monkeypatch.setattr(snapshot.DBConnection, 'vacuum_into', concurrent_commit)
    with pytest.raises(ValueError, match='changed during capture'):
        snapshot.snapshot(
            database.user_data_dir / USERDB_NAME, GlobalDBHandler().filepath(), db_password,
            tmp_path,
        )


@REQUIRES_LEGACY
def test_pnl_capture_rejects_empty_globaldb(
        database: DBHandler,
        db_password: str,
        tmp_path: Path,
) -> None:
    (empty := tmp_path / GLOBALDB_NAME).touch()
    failed = _cli(
        db_password, 'run', '--db', database.user_data_dir / USERDB_NAME,
        '--global-db', empty, '--year', '2023', '--out', output := tmp_path / 'rejected',
    )
    assert failed.returncode == 2
    assert 'Expected a price_history table' in failed.stderr
    assert not output.exists()


@pytest.mark.parametrize('failed_stage', ['balances', 'cost_basis'])
def test_pnl_incomplete_processing(
        database: DBHandler,
        monkeypatch: pytest.MonkeyPatch,
        failed_stage: str,
) -> None:
    with database.user_write() as cursor:
        database.set_settings(cursor, ModifiableDBSettings(auto_create_profit_events=False))
    monkeypatch.setattr(
        history, 'process_historical_balances', lambda *a, **kw: failed_stage != 'balances',
    )
    monkeypatch.setattr(history, 'process_cost_basis', lambda *a, **kw: False)
    result = Result()
    history._process(database, result)
    assert result.failures == [
        'Historical balance processing did not finish.' if failed_stage == 'balances'
        else 'Cost basis processing did not finish.',
    ]


def test_pnl_reconciliation_preserves_report_precision(
        database: DBHandler,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report adds the cancelling terms first, the timestamp-ordered export adds them last."""
    precision = getcontext().prec
    large = FVal(f'1e{precision}')
    result = Result(entries=[
        Entry('ETH', 'ethereum', 'income', i, i, 'receive/reward', None, Pnl(amount))
        for i, amount in enumerate((large, ONE, -large))
    ])
    filters = HistoryEventFilterQuery.make()
    monkeypatch.setattr(history, 'query_realized_pnl', lambda *args, **kwargs: {
        'total_realized_pnl': '1',
        'total_taxfree_pnl': '0',
        'breakdown': [{'group_key': 'ETH', 'realized_pnl': '1', 'taxfree_pnl': '0'}],
    })
    history._read_report(database, filters, result)
    assert result.by_asset()['ETH'].taxable == 0
    history._reconcile(database, filters, result)
    assert result.failures == []
    assert result.total.taxable == 1
    assert result.details['reconciled_at_precision'] > precision
    assert getcontext().prec == precision

    del result.entries[1]
    history._reconcile(database, filters, result)
    assert result.failures == ['Event contributions do not reconcile with asset PnL.']
