"""Checks for the version-independent developer PnL comparator."""
import argparse
import json
import sys
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import EvmToken, UnderlyingToken
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.constants import DAY_IN_SECONDS, HOUR_IN_SECONDS, ONE
from rotkehlchen.constants.assets import (
    A_BTC,
    A_CDAI,
    A_DAI,
    A_ETH,
    A_ETH_EURE,
    A_EUR,
    A_KFEE,
    A_USD,
    A_WETH_ARB,
)
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.tests.utils.factories import make_evm_address
from rotkehlchen.types import ChainID, Price, Timestamp, TokenKind
from tools.pnl_diff.__main__ import _period, main
from tools.pnl_diff.compare import compare
from tools.pnl_diff.expectations import (
    Expectation,
    check_expectations,
    expected_amount,
    load_expectations,
    record,
)
from tools.pnl_diff.output import publish
from tools.pnl_diff.prices import FrozenPrices
from tools.pnl_diff.result import Entry, Pnl, Result
from tools.pnl_diff.snapshot import BASELINE_FILES, FORMAT_VERSION, fingerprints, write_json
from tools.pnl_diff.worker import _offline

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.globaldb.handler import GlobalDBHandler


def _entry(
        group: str,
        amount: str | None,
        *,
        asset: str = 'DAI',
        taxfree: str = '0',
        event_id: int = 1,
) -> Entry:
    return Entry(
        asset=asset,
        location='ethereum',
        group=group,
        timestamp_ms=event_id * 1000,
        event_id=event_id,
        kind='receive/reward',
        counterparty='dsr',
        pnl=None if amount is None else Pnl(FVal(amount), FVal(taxfree)),
    )


def _result(*entries: Entry) -> Result:
    result = Result(entries=list(entries))
    result.total = sum((entry.pnl for entry in entries if entry.pnl is not None), start=Pnl())
    result.assets = result.by_asset()
    assert result.reconciliation_errors() == []
    return result


def test_pnl_offsetting_differences(tmp_path: Path) -> None:
    before = _result(_entry('sale', '155', event_id=2))
    after = _result(_entry('withdrawal', '50'), _entry('sale', '105', event_id=2))
    diff = compare(before, after)
    assert diff['exit_code'] == 1
    assert diff['total']['delta']['total'] == diff['assets']['DAI']['delta']['total'] == '0'
    assert [(g['group'], g['delta']['taxable'], g['presence']) for g in diff['groups']] == [
        ('withdrawal', '50', 'after_only'), ('sale', '-50', 'both'),
    ]
    assert diff['one_sided_groups']['after_only'] == [('DAI', 'ethereum', 'withdrawal')]
    summary = publish(tmp_path, 'legacy_vs_history', diff, limit=1)
    assert '2 groups' in summary
    for private in ('DAI', 'withdrawal', 'sale', '155', '105', '50'):
        assert private not in summary
    assert len(json.loads((tmp_path / 'legacy_vs_history.json').read_text())['groups']) == 2

    # Offsetting spends can even share an asset, chain and group.
    before = _result(_entry('swap', '-9'), _entry('swap', '-5', event_id=2))
    after = _result(_entry('swap', '-4', event_id=2), _entry('swap', '-10'))
    assert compare(before, before)['exit_code'] == 0
    diff = compare(before, after)
    assert diff['exit_code'] == 1
    assert diff['groups'][0]['delta']['total'] == '0'
    events = diff['groups'][0]['events']
    assert events[1]['delta']['taxable'] == '-1'
    assert events[2]['delta']['taxable'] == '1'
    lost = compare(_result(_entry('pair', '7'), _entry('pair', '-7', event_id=2)), _result())
    assert lost['exit_code'] == 1
    assert lost['groups'][0]['presence'] == 'before_only'
    assert set(lost['groups'][0]['events']) == {1, 2}


def test_pnl_generated_reward_has_no_independent_source_id() -> None:
    """A callback and a later split can put the same profit on different rows."""
    callback = _result(_entry('withdrawal', '10'), _entry('withdrawal', '0'))
    split = _result(_entry('withdrawal', '0'), _entry('withdrawal', '10', event_id=2))
    split.details['changed_profit_groups'] = ['withdrawal']
    assert compare(callback, split)['exit_code'] == 0
    assert compare(split, callback)['exit_code'] == 0

    lost = _result(_entry('withdrawal', '0'))
    assert compare(callback, lost, baseline=split)['groups'][0]['change'] == 'new'
    assert compare(callback, split, baseline=lost)['groups'][0]['change'] == 'now_matches'
    # Stable IDs on two split runs can still expose cancelling changes.
    shifted = _result(_entry('withdrawal', '1'), _entry('withdrawal', '9', event_id=2))
    shifted.details['changed_profit_groups'] = ['withdrawal']
    assert set(compare(split, shifted)['groups'][0]['events']) == {1, 2}


def test_pnl_tolerance_is_exact_and_independent() -> None:
    before = _result(_entry('a', '1'))
    after = _result(_entry('a', '1.00000000000000000001'))
    assert compare(before, after)['exit_code'] == 1
    assert compare(before, after, tolerance=FVal('0.00000000000000000001'))['exit_code'] == 0
    assert compare(before, _result(_entry('a', '0', taxfree='1')))['exit_code'] == 1

    # Two individually small changes add up to a material change for the asset.
    diff = compare(_result(), _result(
        _entry('a', '0.6'), _entry('b', '0.6'), _entry('c', '-1.2', asset='ETH'),
    ), tolerance=FVal(1))
    assert diff['total']['exceeds_tolerance'] is False
    assert diff['assets']['DAI']['exceeds_tolerance'] is True
    assert [g['group'] for g in diff['groups']] == ['c']
    assert diff['exit_code'] == 1

    # Combined amounts and the portfolio total each get checked independently.
    assert compare(_result(), _result(_entry('a', '0.6', taxfree='0.5')), FVal(1))['different']
    diff = compare(_result(), _result(
        _entry('a', '0.6'), _entry('b', '0.6', asset='ETH'),
    ), FVal(1))
    assert diff['groups'] == []
    assert diff['exit_code'] == 1
    assert diff['total']['delta']['total'] == '1.2'


def test_pnl_classify_prior_differences() -> None:
    legacy = _result(_entry('aave', '20'))
    baseline = _result(_entry('same', '3', event_id=3), _entry('changed', '4', event_id=2))
    candidate = _result(
        _entry('aave', '20'), _entry('same', '3', event_id=3),
        _entry('changed', '9', event_id=2), _entry('new', '1'),
    )
    diff = compare(legacy, candidate, baseline=baseline)
    assert {row['group']: row['change'] for row in diff['groups']} == {
        'aave': 'now_matches', 'same': 'unchanged', 'changed': 'changed', 'new': 'new',
    }
    assert diff['groups'][0]['previous_delta']['total'] == '4'
    assert diff['groups'][-1]['previous_delta']['total'] == '-20'
    for field, key in (('asset', 'DAI'), ('kind', 'receive/reward'), ('counterparty', 'dsr')):
        assert diff['groups'][diff['first_difference_index'][field][key]]['group'] == 'new'
    assert compare(legacy, legacy, baseline=baseline)['exit_code'] == 0
    assert compare(baseline, legacy)['exit_code'] == 1


def test_pnl_incomplete_and_incompatible() -> None:
    zero = _result(_entry('a', '0'))
    missing = _result(_entry('a', None))
    diff = compare(zero, missing)
    assert diff['different'] is False
    assert diff['exit_code'] == 2
    assert diff['groups'][0]['unpriced'] == [0, 1]
    assert diff['groups'][0]['after_entries'][0]['pnl'] is None
    assert compare(_result(), zero)['one_sided_groups']['after_only'] == [('DAI', 'ethereum', 'a')]
    assert compare(_result(), missing)['groups'][0]['presence'] == 'after_only'
    assert compare(missing, _result(_entry('a', '10')))['exit_code'] == 1

    first, second = _result(), _result()
    for result, ts in ((first, 1), (second, 2)):
        result.gap('price_misses', 1)
        result.details['price_misses'] = [('DAI', 'USD', ts)]
    diff = compare(first, second)
    assert diff['coverage']['price_misses']['after_only'] == [('DAI', 'USD', 2)]
    assert diff['exit_code'] == 2
    first.inputs['rules'] = 'old'
    second.inputs['rules'] = 'new'
    assert compare(first, second)['failures'] == ['Incompatible accounting input: rules']
    assert compare(first, first, baseline=second)['exit_code'] == 2
    first.failures.append('stale')
    assert compare(first, _result(_entry('a', '1')))['exit_code'] == 2


def test_pnl_reconcile_and_roundtrip(tmp_path: Path) -> None:
    result = _result(_entry('income', '1.05'), _entry('empty', None))
    result.save(path := tmp_path / 'report.json')
    assert Result.load(path) == result
    result.assets.clear()
    assert result.reconciliation_errors() == [
        'Event contributions do not reconcile with asset PnL.',
        'Asset PnL does not reconcile with the engine total.',
    ]


def test_pnl_provisional_disposals_compare_lots_without_changing_pnl(
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
) -> None:
    before = _result(_entry('sale', '30'))
    after = _result(_entry('sale', '30'))
    for result, receipt in ((before, 2), (after, 3)):
        result.gap('provisional_disposals', 1)
        result.details['provisional_disposals'] = [(1, 'DAI', receipt, '4')]
    after.details['ambiguous_provisional_disposals'] = [(5, 'ETH', 6)]
    diff = compare(before, after)
    assert diff['different'] is False
    assert diff['groups'] == []
    assert diff['exit_code'] == 2
    assert diff['coverage']['ambiguous_provisional_disposals'] == {
        'before_only': [], 'after_only': [(5, 'ETH', 6)],
    }
    assert diff['coverage']['provisional_disposals'] == {
        'before_only': [(1, 'DAI', 2, '4')], 'after_only': [(1, 'DAI', 3, '4')],
    }
    publish(tmp_path, 'history_vs_checkpoint', diff, limit=1)
    assert 'provisional disposals changed' in capsys.readouterr().out
    # Older captures have no per-lot information to compare.
    assert 'provisional_disposals' not in compare(_result(), after)['coverage']


@pytest.mark.parametrize('traced', [False, True])
def test_pnl_legacy_price_failure_review(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        traced: bool,
) -> None:
    """A replay uses the original legacy report. An older capture has no such trace."""
    (replay := tmp_path / 'replay').mkdir()
    report = _result()
    if traced:
        report.details['price_failures'] = [{
            'group': f'swap-{index}', 'location': 'kraken', 'event_id': index,
            'asset': 'SOL', 'timestamp_ms': 10000, 'from_asset': asset, 'to_asset': 'USD',
            'time': 10, 'processed': 2, 'before_period': True,
        } for index, asset in enumerate(('DAI', 'ETH', 'ETH'))]
    report.save(tmp_path / 'legacy.json')
    write_json(replay / 'manifest.json', {
        'version': FORMAT_VERSION,
        'baseline_files': fingerprints(tmp_path, ('legacy.json',)),
    })
    monkeypatch.setattr(sys, 'argv', [
        'pnl_diff', 'review', '--run', str(replay), '--legacy-price-failures',
        '--asset', 'ETH', '--limit', '1',
    ])
    if not traced:
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2
        assert 'predates legacy price failure tracing' in capsys.readouterr().err
        return

    assert main() == 0
    assert capsys.readouterr().out.splitlines() == [
        "  'swap-1' at 'kraken', source 1 'SOL' at 10000 ms [partial, rows=2, before period]",
        "    Missing 'ETH' to 'USD' at 10 s",
        '2 matching legacy price failures.',
    ]
    (tmp_path / 'legacy.json').write_text('{}')
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert 'legacy.json report differs' in capsys.readouterr().err


@pytest.mark.parametrize('traced', [False, True])
def test_pnl_review_provisional_without_diff(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        traced: bool,
) -> None:
    """The history digest suffices for listing without a difference or snapshots."""
    for name in BASELINE_FILES:
        if name != 'history.json':
            (tmp_path / name).touch()
    report = _result(_entry('sale', '30'))
    if traced:
        report.details['provisional_disposals'] = [
            (1, 'ETH', 2, '5'), (3, 'DAI', 4, '2.5'), (3, 'DAI', 5, '1.5'),
        ]
        report.details['ambiguous_provisional_disposals'] = [(6, 'ETH', 7)]
    report.save(tmp_path / 'history.json')
    write_json(tmp_path / 'manifest.json', {
        'version': FORMAT_VERSION, 'revision': 'synthetic', 'price_policy': 'cache-only',
        'parameters': {'start': 0, 'end': 10, 'method': None},
        'tolerance': '0', 'files': fingerprints(tmp_path),
    })
    for name in BASELINE_FILES:
        if name != 'history.json':
            (tmp_path / name).unlink()
    monkeypatch.setattr(sys, 'argv', [
        'pnl_diff', 'review', '--run', str(tmp_path), '--provisional',
        '--asset', 'DAI', '--limit', '1',
    ])
    if traced:
        assert main() == 0
        assert capsys.readouterr().out.splitlines() == [
            "  Provisional PnL for disposal 3 uses 2.5 'DAI' from unpriced receipt 4",
            '2 matching unpriced receipt links.',
        ]
        monkeypatch.setattr(sys, 'argv', [
            'pnl_diff', 'review', '--run', str(tmp_path), '--provisional', '--asset', 'ETH',
        ])
        assert main() == 0
        assert capsys.readouterr().out.splitlines()[-2:] == [
            (
                "  Ambiguous disposal 6 of 'ETH'. Principal and unpriced reward share receipt 7. "
                'Reward quantity unknown.'
            ),
            '1 ambiguous link with shared principal and reward lot IDs.',
        ]
        write_json(tmp_path / 'failure.json', {'exit_code': 2})
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2
        assert 'worker failure' in capsys.readouterr().err
    else:
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2
        assert 'Direct lot tracing requires' in capsys.readouterr().err


@pytest.mark.parametrize('replay', [False, True])
def test_provisional_review_rejects_incomplete_history(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        replay: bool,
) -> None:
    report = _result()
    report.details['provisional_disposals'] = []
    report.failures = ['Cost basis processing did not finish.', 'Realized PnL is stale.']
    report.save(tmp_path / 'history.json')
    files = fingerprints(tmp_path, ('history.json',))
    write_json(tmp_path / 'manifest.json', {
        'version': FORMAT_VERSION,
        **({'baseline_files': {}, 'replay_files': files} if replay else {'files': files}),
    })
    monkeypatch.setattr(sys, 'argv', [
        'pnl_diff', 'review', '--run', str(tmp_path), '--provisional',
    ])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert all(failure in output.err for failure in report.failures)
    assert '0 matching' not in output.out

    (tmp_path / 'history.json').write_text('{}')
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert 'history.json' in capsys.readouterr().err


def test_pnl_replay_across_schema_versions() -> None:
    legacy = _result(_entry('reward', '20'))
    legacy.inputs = {'user_version': 54, 'global_version': 12, 'assets_version': 99}
    history = _result(_entry('reward', '20'))
    history.inputs = legacy.inputs | {'user_version': 55, 'global_version': 13}
    reviews = {('DAI', 'ethereum', 'reward'): Expectation(Pnl(FVal(20)), '10 DAI at 2 USD')}
    assert compare(legacy, history, baseline=history)['exit_code'] == 0
    assert check_expectations(legacy, history, reviews, FVal(0))['exit_code'] == 0
    history.inputs['assets_version'] += 1
    assert compare(legacy, history)['failures'] == [
        'Incompatible accounting input: assets_version',
    ]
    assert compare(legacy, legacy, baseline=history)['exit_code'] == 2
    assert check_expectations(legacy, history, reviews, FVal(0))['exit_code'] == 2


def test_pnl_lp_coverage_needs_two_observations(tmp_path: Path) -> None:
    full, checkpoint = _result(), _result()
    full.details['lp_gaps'] = [('pool', 'missing price')]
    full.gap('lp_gaps', 1)
    full.gap('unmatched_lp_exits', 2)
    diff = compare(full, checkpoint)
    assert diff['exit_code'] == 2
    assert diff['coverage']['before'] == full.gaps
    assert 'lp_gaps' not in diff['coverage']
    assert 'skipped' in publish(tmp_path, 'history_vs_checkpoint', diff, limit=0)

    checkpoint.details['lp_gaps'] = []
    assert compare(full, checkpoint)['coverage']['lp_gaps'] == {
        'before_only': [('pool', 'missing price')], 'after_only': [],
    }


@pytest.mark.parametrize(('legacy', 'history', 'old_status', 'new_status', 'exit_code'), [
    ('0', '20', 'differs', 'matches', 0),
    ('20', '0', 'matches', 'differs', 1),
    ('0', '0', 'differs', 'differs', 1),
    ('20', '20', 'matches', 'matches', 0),
    (None, '20', 'unpriced', 'matches', 0),
    ('20', None, 'matches', 'unpriced', 2),
])
def test_pnl_check_independent_of_legacy(
        legacy: str | None,
        history: str | None,
        old_status: str,
        new_status: str,
        exit_code: int,
) -> None:
    reviews = {('DAI', 'ethereum', 'exit'): Expectation(Pnl(FVal(20)), '120 less 100')}
    result = check_expectations(
        _result(_entry('exit', legacy)), _result(_entry('exit', history)), reviews, FVal(0),
    )
    assert result['groups'][0]['legacy']['status'] == old_status
    assert result['groups'][0]['history']['status'] == new_status
    assert result['exit_code'] == exit_code


def test_pnl_review_is_bound_to_capture_and_group(tmp_path: Path) -> None:
    manifest = {'files': {'legacy.json': 'first'}}
    key = ('DAI', 'ethereum', 'exit')
    record(tmp_path, manifest, key, Expectation(None, 'Missing the receipt'))
    pending = load_expectations(tmp_path, manifest)
    assert check_expectations(_result(), _result(), pending, FVal(0))['exit_code'] == 2
    record(tmp_path, manifest, key, Expectation(expected_amount('0', '20'), 'Held over a year'))
    reviewed = load_expectations(tmp_path, manifest)
    assert len(reviewed) == 1
    assert reviewed[key].amount == Pnl(FVal(0), FVal(20))
    result = check_expectations(
        _result(_entry('exit', '20')), _result(_entry('other', '0', taxfree='20')),
        reviewed, FVal(0),
    )
    assert result['groups'][0]['legacy']['status'] == 'differs'
    assert result['groups'][0]['history']['status'] == 'missing'
    assert result['exit_code'] == 1
    with pytest.raises(ValueError, match='different capture'):
        load_expectations(tmp_path, {'files': {'legacy.json': 'second'}})
    with pytest.raises(ValueError, match='reasoning'):
        record(tmp_path, manifest, key, Expectation(Pnl(), ' '))
    with pytest.raises(ValueError, match='finite'):
        expected_amount('NaN', '0')


@pytest.mark.parametrize('has_history', [True, False])
def test_pnl_share_ignores_manual_current(
        globaldb: GlobalDBHandler,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        has_history: bool,
) -> None:
    """A nearer current-only quote cannot replace a historical quote or a missing price."""
    monkeypatch.setattr(Inquirer, 'eur_pegged_assets', set(), raising=False)
    globaldb.add_historical_prices([
        HistoricalPrice(
            A_CDAI, A_USD, HistoricalPriceOracle.MANUAL_CURRENT,
            (trade := Timestamp(1_700_000_000)), Price(FVal('0.025')),
        ),
    ])
    prices = FrozenPrices(tmp_path / 'prices.json')
    if has_history:
        globaldb.add_single_historical_price(HistoricalPrice(
            A_CDAI, A_USD, HistoricalPriceOracle.MANUAL, Timestamp(trade - 60),
            (quote := Price(FVal('0.02'))),
        ))
        assert prices.query_historical_price(A_CDAI, A_USD, trade) == quote
    else:
        with pytest.raises(NoPriceForGivenTimestamp):
            prices.query_historical_price(A_CDAI, A_USD, trade)


def test_pnl_compound_address_on_another_chain(
        globaldb: GlobalDBHandler,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same address on a second chain is still an ordinary one-to-one wrapper."""
    monkeypatch.setattr(Inquirer, 'eur_pegged_assets', set(), raising=False)
    globaldb.add_asset(token := EvmToken.initialize(
        address=A_CDAI.resolve_to_evm_token().evm_address,
        chain_id=ChainID.ARBITRUM_ONE,
        token_kind=TokenKind.ERC20,
        decimals=18,
        name='Wrapper',
        symbol='WRAP',
        underlying_tokens=[UnderlyingToken(
            address=A_WETH_ARB.resolve_to_evm_token().evm_address,
            token_kind=TokenKind.ERC20,
            weight=ONE,
        )],
    ))
    globaldb.add_single_historical_price(HistoricalPrice(
        A_WETH_ARB, A_USD, HistoricalPriceOracle.MANUAL,
        (trade := Timestamp(1_700_000_000)), Price(ONE),
    ))
    assert FrozenPrices(tmp_path / 'prices.json').query_historical_price(
        token, A_USD, trade,
    ) == ONE


def test_pnl_missing_share_quote(
        globaldb: GlobalDBHandler,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the one-to-one wrapper can use the underlying quote on its own."""
    monkeypatch.setattr(Inquirer, 'eur_pegged_assets', set(), raising=False)
    globaldb.add_single_historical_price(HistoricalPrice(
        A_DAI, A_USD, HistoricalPriceOracle.MANUAL, (trade := Timestamp(1704067200)), Price(ONE),
    ))
    prices = FrozenPrices(tmp_path / 'prices.json')

    def wrapper(protocol: str) -> EvmToken:
        token = EvmToken.initialize(
            address=make_evm_address(), chain_id=ChainID.ETHEREUM, token_kind=TokenKind.ERC20,
            decimals=18, name='Wrapper', symbol='WRAP', protocol=protocol,
            underlying_tokens=[UnderlyingToken(
                address=A_DAI.resolve_to_evm_token().evm_address,
                token_kind=TokenKind.ERC20, weight=ONE,
            )],
        )
        globaldb.add_asset(token)
        return token

    assert prices.query_historical_price(wrapper(CPT_COMPOUND_V3), A_USD, trade) == ONE
    with pytest.raises(NoPriceForGivenTimestamp):
        prices.query_historical_price(wrapper(CPT_COMPOUND), A_USD, trade)


@pytest.mark.parametrize('offset', [60, 12 * HOUR_IN_SECONDS + 60])
def test_pnl_daily_fiat_conversion(
        globaldb: GlobalDBHandler,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        offset: int,
) -> None:
    monkeypatch.setattr(Inquirer, 'eur_pegged_assets', {A_ETH_EURE.identifier}, raising=False)
    day = Timestamp(1704067200)
    trade = Timestamp(day + offset)
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.DEFILLAMA, trade, Price(FVal(2000))),
        HistoricalPrice(A_USD, A_EUR, HistoricalPriceOracle.ECB, day, Price(FVal('0.9'))),
        HistoricalPrice(A_EUR, A_USD, HistoricalPriceOracle.XRATESCOM, day, Price(FVal('1.1'))),
    ])
    prices = FrozenPrices(tmp_path / 'prices.json')
    assert prices.query_historical_price(A_ETH, A_EUR, trade) == FVal(1800)
    assert prices.query_historical_price(A_KFEE, A_EUR, trade) == FVal('0.009')
    assert prices.query_historical_price(A_ETH_EURE, A_USD, trade) == FVal('1.1')
    with pytest.raises(NoPriceForGivenTimestamp):
        prices.query_historical_price(A_ETH, A_EUR, Timestamp(trade + HOUR_IN_SECONDS + 1))


def test_pnl_uses_trade_day_for_fiat_conversion(
        globaldb: GlobalDBHandler,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Inquirer, 'eur_pegged_assets', {A_ETH_EURE.identifier}, raising=False)
    day = Timestamp(1704067200)
    trade = Timestamp(day + DAY_IN_SECONDS - 60)
    midnight = Timestamp(day + DAY_IN_SECONDS)
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.COINBASE, midnight, Price(FVal(2000))),
        HistoricalPrice(A_BTC, A_USD, HistoricalPriceOracle.MANUAL, trade, Price(FVal(40000))),
        HistoricalPrice(A_USD, A_EUR, HistoricalPriceOracle.ECB, day, Price(FVal('0.9'))),
        HistoricalPrice(A_USD, A_EUR, HistoricalPriceOracle.ECB, midnight, Price(FVal('0.8'))),
        HistoricalPrice(
            A_EUR, A_USD, HistoricalPriceOracle.XRATESCOM, midnight, Price(FVal('1.1')),
        ),
    ])
    prices = FrozenPrices(tmp_path / 'prices.json')
    assert prices.query_historical_price(A_ETH, A_EUR, trade) == FVal(1800)
    assert prices.query_historical_price(A_ETH, A_EUR, midnight) == FVal(1600)
    with pytest.raises(NoPriceForGivenTimestamp):
        prices.query_historical_price(A_BTC, A_EUR, trade)
    with pytest.raises(NoPriceForGivenTimestamp):
        prices.query_historical_price(A_ETH_EURE, A_USD, trade)


def test_pnl_prefers_direct_quotes_over_usd_conversion(
        globaldb: GlobalDBHandler,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Inquirer, 'eur_pegged_assets', set(), raising=False)
    day = Timestamp(1704067200)
    trade = Timestamp(day + 12 * HOUR_IN_SECONDS)
    globaldb.add_historical_prices([
        HistoricalPrice(A_ETH, A_USD, HistoricalPriceOracle.DEFILLAMA, trade, Price(FVal(2000))),
        HistoricalPrice(A_USD, A_EUR, HistoricalPriceOracle.ECB, day, Price(FVal('0.9'))),
        HistoricalPrice(A_ETH, A_EUR, HistoricalPriceOracle.COINGECKO, day, Price(FVal(1700))),
        HistoricalPrice(A_ETH, A_EUR, HistoricalPriceOracle.MANUAL, trade, Price(FVal(1900))),
    ])
    prices = FrozenPrices(tmp_path / 'prices.json')
    assert prices.query_historical_price(A_ETH, A_EUR, trade) == FVal(1900)
    later = Timestamp(trade + HOUR_IN_SECONDS + 1)
    assert prices.query_historical_price(A_ETH, A_EUR, later) == FVal(1700)


def test_pnl_freezes_hits_and_misses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def lookup(_from: object, _to: object, timestamp: Timestamp) -> Price | None:
        return Price(FVal('1.23')) if timestamp == 1 else None

    monkeypatch.setattr('tools.pnl_diff.prices._cached_price', lookup)
    prices = FrozenPrices(path := tmp_path / 'prices.json')
    assert prices.query_historical_price(A_DAI, A_USD, Timestamp(1)) == FVal('1.23')
    with pytest.raises(NoPriceForGivenTimestamp):
        prices.query_historical_price(A_DAI, A_USD, Timestamp(2))
    prices.save(path)
    monkeypatch.setattr('tools.pnl_diff.prices._cached_price', lambda *_: Price(FVal('9')))
    replay = FrozenPrices(path)
    assert replay.query_historical_price(A_DAI, A_USD, Timestamp(1)) == FVal('1.23')
    with pytest.raises(NoPriceForGivenTimestamp):
        replay.query_historical_price(A_DAI, A_USD, Timestamp(2))
    assert replay.query_historical_price(A_DAI, A_USD, Timestamp(3)) == FVal(9)
    assert replay.misses == prices.misses
    with pytest.raises(RuntimeError, match='Unexpected network access'):
        _offline('socket.connect', ())


def test_pnl_period() -> None:
    args = argparse.Namespace(year=2024, timezone='Europe/Madrid', from_ts=None, to_ts=None)
    assert _period(args) == (1704063600, 1735685999)
    args.from_ts = args.to_ts = 0
    with pytest.raises(ValueError, match='either'):
        _period(args)
    args.year = None
    assert _period(args) == (0, 0)
    args.from_ts = 1
    with pytest.raises(ValueError, match='ordered'):
        _period(args)
    args.to_ts = None
    with pytest.raises(ValueError, match='both'):
        _period(args)


@pytest.mark.parametrize(('options', 'error'), [
    (['--tolerance', '-0.01'], 'finite and nonnegative'),
    (['--tolerance', 'nan'], 'finite and nonnegative'),
    (['--tolerance', 'inf'], 'finite and nonnegative'),
    (['--limit', '-1'], 'nonnegative'),
    ([], 'Capture on a revision with both engines. Use replay here.'),
])
def test_pnl_invalid_arguments(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        options: list[str],
        error: str,
) -> None:
    output = tmp_path / 'rejected'
    monkeypatch.setattr(sys, 'argv', [
        'pnl_diff', 'run', '--db', 'unused', '--out', str(output), '--year', '2025', *options,
    ])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert error in capsys.readouterr().err
    assert not output.exists()
