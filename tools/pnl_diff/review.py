"""Private evidence for one discrepancy and independent expectations for future runs."""
import hashlib
import json
from datetime import UTC, datetime
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.constants.misc import USERDB_NAME
from rotkehlchen.fval import FVal
from tools.pnl_diff.expectations import (
    Expectation,
    check_expectations,
    expected_amount,
    load_expectations,
    record,
)
from tools.pnl_diff.prices import FrozenPrices
from tools.pnl_diff.result import Result
from tools.pnl_diff.snapshot import (
    FORMAT_VERSION,
    REVIEW_DB_NAME,
    open_user,
    read_manifest,
    read_password,
    reviewed_revision,
)

if TYPE_CHECKING:
    import argparse

    from tools.pnl_diff.compare import GroupKey

_SOURCE: Final = (
    'SELECT h.identifier, h.timestamp, h.group_identifier, h.sequence_index, h.location, '
    'h.type, h.subtype, h.amount, h.asset, c.counterparty, '
    'h.ignored OR EXISTS(SELECT 1 FROM ignored_actions WHERE identifier=h.group_identifier), '
    'h.location_label '
    'FROM history_events h LEFT JOIN chain_events_info c ON h.identifier=c.identifier '
)
_KEY: Final = itemgetter('asset', 'location', 'group')


def add_review_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--run', required=True, type=Path, help='Capture or replay directory')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--case', type=int, help='Inspect this numbered legacy vs history group')
    mode.add_argument('--check', action='store_true', help='Check all independent expectations')
    mode.add_argument(
        '--provisional', action='store_true',
        help='List numeric history disposals that consumed unpriced receipts',
    )
    mode.add_argument(
        '--legacy-price-failures', action='store_true',
        help='List legacy events interrupted by a missing quote, including zero differences',
    )
    parser.add_argument('--asset', help='List groups for this asset identifier')
    parser.add_argument('--counterparty', help='List groups for this counterparty')
    parser.add_argument('--kind', help='List groups with this event type/subtype')
    parser.add_argument(
        '--change', choices=('new', 'changed', 'unchanged', 'now_matches'),
        help='List replay groups with this change relative to the reference',
    )
    parser.add_argument('--unreviewed', action='store_true', help='Only list undecided groups')
    parser.add_argument('--record', action='store_true', help='Record a conclusion for --case')
    parser.add_argument('--context-asset', help='Show earlier events for a related asset')
    parser.add_argument('--prior', type=int, default=5, help='Number of earlier rows to inspect')
    parser.add_argument('--password-stdin', action='store_true', help='Read one stdin line')
    parser.add_argument('--limit', type=int, default=10, help='Maximum listed cases')


def _read(path: Path) -> dict[str, Any]:
    with path.open(encoding='utf8') as source:
        return json.load(source)


def _pnl(amount: dict[str, str] | None) -> str:
    if amount is None:
        return 'unpriced'
    return f"taxable {amount['taxable']}, tax-free {amount['taxfree']}"


def _list_cases(
        args: argparse.Namespace,
        groups: list[dict[str, Any]],
        reviews: dict[GroupKey, Expectation],
) -> None:
    count = 0
    for index, group in enumerate(groups, 1):
        key = _KEY(group)
        decision = reviews.get(key)
        if (
            (args.asset and key[0] != args.asset) or
            (args.change and group.get('change') != args.change) or
            (args.unreviewed and decision is not None and decision.amount is not None)
        ):
            continue
        entries = (*group['before_entries'], *group['after_entries'])
        if args.kind and all(entry['kind'] != args.kind for entry in entries):
            continue
        counterparties = sorted({
            entry['counterparty'] for entry in entries if entry['counterparty'] is not None
        })
        if args.counterparty and args.counterparty not in counterparties:
            continue
        count += 1
        if count <= args.limit:
            status = 'unreviewed' if decision is None else (
                'undecided' if decision.amount is None else 'expectation recorded'
            )
            change = f", {group['change'].replace('_', ' ')}" if 'change' in group else ''
            print(f'#{index} {key!r} {counterparties!r} [{status}{change}]')
            print(f"  History minus legacy: {_pnl(group['delta'])}")
    noun = 'group' if count == 1 else 'groups'
    print(f'{count} matching {noun}. Case numbers refer to this run only.')


def _source_events(
        args: argparse.Namespace,
        root: Path,
        group: dict[str, Any],
        currency: str,
) -> dict[int, tuple[str, str | None]]:
    """Return all source legs by ID, excluding transactions printed for context."""
    asset, _, identifier = _KEY(group)
    source = args.run / REVIEW_DB_NAME
    with (
        open_user(
            source if source.is_file() else root / USERDB_NAME,
            read_password(args.password_stdin),
        ) as user,
        user.read_ctx() as cursor,
    ):
        # A migration can realize income on a different chain from its source transaction.
        original = list(cursor.execute(
            _SOURCE + 'WHERE h.group_identifier=? ORDER BY h.sequence_index',
            (identifier,),
        ))
        # Include the other legs so a purchase shows the amount paid and any fees.
        earlier = list(cursor.execute(
            _SOURCE + 'WHERE h.group_identifier IN ('
            'SELECT group_identifier FROM history_events WHERE asset=? AND timestamp<? '
            'ORDER BY timestamp DESC, identifier DESC LIMIT ?) '
            'ORDER BY h.timestamp DESC, h.group_identifier, h.sequence_index',
            (args.context_asset or asset, group['timestamp_ms'], args.prior),
        ))
    prices = FrozenPrices(args.run / 'prices.json')
    for heading, rows in (
        ('Original group on the frozen profile', original),
        ('Earlier events for context, most recent first', earlier),
    ):
        print(f'\n{heading} ({len(rows)})')
        for event_id, ts, name, seq, loc, kind, sub, amount, token, cpt, ignored, label in rows:
            time = datetime.fromtimestamp(ts / 1000, tz=UTC).isoformat(timespec='milliseconds')
            print(f'  {time} #{event_id} {loc!r} {name!r} leg {seq} account {label!r}')
            print(f'    {kind}/{sub} {amount} {token!r} {cpt!r} ignored={bool(ignored)}')
            price_key = token, currency, ts // 1000
            if price_key in prices.quotes:
                price = prices.quotes[price_key]
                print(f'    Recorded quote in {currency}: {price or "missing"}')
    return {row[0]: (f'{row[5]}/{row[6]}', row[9]) for row in original}


def _show_rules(
        group: dict[str, Any],
        rules: list[dict[str, Any]],
        sources: dict[int, tuple[str, str | None]],
) -> None:
    """A different leg can determine pairing without producing a contribution for this asset."""
    entries = [*group['before_entries'], *group['after_entries']]
    kinds = set(sources.values())
    kinds.update((row['kind'], row['counterparty']) for row in entries)
    for kind, counterparty in tuple(kinds):
        kinds.add((kind, None))
        if counterparty is not None:
            kinds.update((('receive/reward', counterparty), ('receive/reward', None)))
    for rule in rules:
        events = ''
        if (event_ids := rule['event_ids']) is not None:
            if not (matched := sources.keys() & event_ids):
                continue
            scope = 'Event override'
            events = f' events={sorted(matched)}'
        elif (rule['kind'], rule['counterparty']) in kinds:
            scope = 'Related rule'
        else:
            continue
        links = rule.get('links') or {'taxable': rule.get('linked_setting')}
        fields = []
        for field in ('taxable', 'count_cost_basis_pnl', 'count_entire_amount_spend'):
            if field in rule:
                setting = f' via {link}' if (link := links.get(field)) else ''
                fields.append(f'{field}={rule[field]}{setting}')
        # A recorded null is an explicit absence of treatment. Older reports omitted it.
        treatment = rule.get('accounting_treatment', 'not recorded') or 'none'
        print(f"{scope} #{rule['id']} {rule['kind']} {rule['counterparty']!r} "
              f"{' '.join(fields)} treatment={treatment}{events}")


def _report_details(
        directory: Path,
        manifest: dict[str, Any],
        legacy: bool,
) -> dict[str, Any]:
    """Only the requested report and its digest are needed for a read-only list."""
    if (directory / 'failure.json').exists():
        raise ValueError('This run had a worker failure. Choose a completed run.')
    if not isinstance(manifest, dict) or manifest.get('version') != FORMAT_VERSION:
        raise ValueError('Unsupported PnL run format.')
    if 'baseline_files' in manifest:
        files = manifest.get('baseline_files' if legacy else 'replay_files')
        if legacy:
            directory = directory.parent  # Replays reuse the capture's legacy report.
    else:
        files = manifest.get('files')
    name = 'legacy.json' if legacy else 'history.json'
    data = (directory / name).read_bytes()
    if not isinstance(files, dict) or files.get(name) != hashlib.sha256(data).hexdigest():
        raise ValueError(f'The {name} report differs from the saved manifest.')
    report = json.loads(data)
    if failures := report['failures']:
        raise ValueError(f'Incomplete PnL report in {name}. ' + ' '.join(failures))
    return report['details']


def _show_legacy_price_failures(details: dict[str, Any], limit: int, asset: str | None) -> None:
    if (failures := details.get('price_failures')) is None:
        raise ValueError('This capture predates legacy price failure tracing.')
    count = 0
    for row in failures:
        if asset and asset not in (row['asset'], row['from_asset'], row['to_asset']):
            continue
        count += 1
        if count <= limit:
            status = f"partial, rows={row['processed']}" if row['processed'] else 'no rows'
            period = ', before period' if row['before_period'] else ''
            print(f"  {row['group']!r} at {row['location']!r}, source {row['event_id']} "
                  f"{row['asset']!r} at {row['timestamp_ms']} ms [{status}{period}]")
            print(f"    Missing {row['from_asset']!r} to {row['to_asset']!r} at {row['time']} s")
    print(f'{count} matching legacy price {"failure" if count == 1 else "failures"}.')


def _show_provisional(
        details: dict[str, Any],
        limit: int,
        asset: str | None,
        events: set[int] | None = None,
) -> None:
    if (links := details.get('provisional_disposals')) is None:
        if events is None:
            raise ValueError('Direct lot tracing requires a current FIFO, LIFO or HIFO report.')
        return

    count = 0
    for spend, identifier, receipt, amount in links:
        if (asset and identifier != asset) or (events is not None and spend not in events):
            continue
        count += 1
        if count <= limit:
            print(f'  Provisional PnL for disposal {spend} uses {amount} {identifier!r} '
                  f'from unpriced receipt {receipt}')
    if events is None or count > limit:
        print(f'{count} matching unpriced receipt {"link" if count == 1 else "links"}.')
    uncertain = 0
    for spend, identifier, receipt in details.get('ambiguous_provisional_disposals', ()):
        if (asset and identifier != asset) or (events is not None and spend not in events):
            continue
        uncertain += 1
        if count + uncertain <= limit:
            print(f'  Ambiguous disposal {spend} of {identifier!r}. Principal and unpriced '
                  f'reward share receipt {receipt}. Reward quantity unknown.')
    if uncertain:
        print(f'{uncertain} ambiguous {"link" if uncertain == 1 else "links"} '
              'with shared principal and reward lot IDs.')


def _evidence(
        args: argparse.Namespace,
        root: Path,
        group: dict[str, Any],
) -> None:
    print(f'Case #{args.case} {_KEY(group)!r}')
    history = _read(args.run / 'history.json')
    settings, details = history['inputs']['settings'], history['details']
    del history
    print(f"Currency {settings['main_currency']}, method {settings['cost_basis_method']}, "
          f"automatic profit events={settings['auto_create_profit_events']}, "
          f"fees in basis={settings['include_fees_in_cost_basis']}, "
          f"tax-free period in seconds={settings['taxfree_after_period']}")
    sources = _source_events(args, root, group, settings['main_currency'])
    _show_rules(group, details.get('profile_rules', []), sources)
    for side, engine in (('before', 'Legacy'), ('after', 'History')):
        entries = group[f'{side}_entries']
        print(f'\n{engine} ({len(entries)} contributions), {_pnl(group[side])}')
        for row in entries:
            quantity = row.get('amount') or 'unknown'
            print(f"  Source {row['event_id']} {row['kind']} {row['counterparty']!r} "
                  f"amount {quantity}, {_pnl(row['pnl'])}")
            if row.get('unit_price') is not None:
                print(f"    Report unit price {row['unit_price']}")
    _show_provisional(
        details, args.limit, group['asset'], {e['event_id'] for e in group['after_entries']},
    )
    if group['group'] in details['changed_profit_groups']:
        print('The balance pass created or changed profit entries in this group.')
    issues = [row for row in details['issues'] if (
        row[2] == group['asset'] and row[1] <= group['timestamp_ms']
    )]
    print(f'Open history issues for this asset through this event: {len(issues)}')
    for kind, at, _, event_id in reversed(issues[-args.limit:] if args.limit else []):
        time = datetime.fromtimestamp(at / 1000, tz=UTC).isoformat(timespec='milliseconds')
        print(f'  {time} {kind!r}, source {event_id}')
    missing = [
        item for item in _read(root / 'legacy.json')['details'].get('missing_acquisitions', [])
        if item['asset'] == group['asset'] and item['time'] <= group['timestamp_ms'] // 1000
    ]
    print(f'Legacy missing acquisitions for this asset through this event: {len(missing)}')
    for item in sorted(missing, key=itemgetter('time'), reverse=True)[:args.limit]:
        print(f'  {item!r}')


def review_summary(assessment: dict[str, Any]) -> str:
    counts = ', '.join(f'{key}={n}' for key, n in assessment['history_counts'].items())
    line = f"History against {len(assessment['groups'])} independent expectations, {counts}."
    print(line)
    return '- ' + line


def _check(
        root: Path,
        directory: Path,
        decisions: dict[GroupKey, Expectation],
        limit: int,
) -> int:
    if len(decisions) == 0:
        raise ValueError('No expectations recorded. Inspect a case with --case N --record.')
    checked = check_expectations(
        legacy=Result.load(root / 'legacy.json'),
        history=Result.load(directory / 'history.json'),
        reviews=decisions,
        tolerance=FVal(_read(directory / 'manifest.json')['tolerance']),
    )
    review_summary(checked)
    rows = sorted(checked['groups'], key=lambda row: row['history']['status'] == 'matches')
    for row in rows[:limit]:
        print(f"{row['key']!r} legacy={row['legacy']['status']} "
              f"history={row['history']['status']}")
        if row['expected'] is not None:
            print(f"  Expected {_pnl(row['expected'])}")
        print(f"  Reason: {decisions[row['key']].reason!r}")
    return checked['exit_code']


def review(args: argparse.Namespace) -> int:
    if args.prior < 0:
        raise ValueError('--prior must be nonnegative.')
    if args.record and args.case is None:
        raise ValueError('--record requires a case number.')
    if (args.check or args.case is not None) and any((
        args.asset, args.kind, args.change, args.counterparty, args.unreviewed,
    )):
        raise ValueError('Use list filters only when listing cases.')
    if (args.provisional or args.legacy_price_failures) and any((
        args.kind, args.change, args.counterparty, args.unreviewed,
    )):
        raise ValueError('Only --asset can filter price diagnostics.')
    directory = args.run.resolve()
    run_manifest = _read(directory / 'manifest.json')
    if args.provisional or args.legacy_price_failures:
        details = _report_details(directory, run_manifest, legacy=args.legacy_price_failures)
        if args.provisional:
            _show_provisional(details, args.limit, args.asset)
        else:
            _show_legacy_price_failures(details, args.limit, args.asset)
        return 0
    replay = 'baseline_files' in run_manifest
    root = directory.parent if replay else directory
    manifest = read_manifest(root)
    if root != directory:
        reviewed_revision(directory, manifest)
    decisions = load_expectations(root, manifest)
    if args.check:
        return _check(root, directory, decisions, args.limit)

    diff = _read(directory / 'legacy_vs_history.json')
    if args.case is None:
        _list_cases(args, diff['groups'], decisions)
        return 0
    if not 1 <= args.case <= len(diff['groups']):
        raise ValueError('Choose a listed case number for this run.')
    group = diff['groups'][args.case - 1]
    key = _KEY(group)
    print(f"Coverage gaps: {diff['coverage']['before']!r} -> {diff['coverage']['after']!r}")
    if diff['failures']:
        print(f"Inconclusive: {diff['failures']!r}")
    del diff
    _evidence(args, root, group)
    if previous := decisions.get(key):
        print(f'Previous review: {previous!r}')
    if args.record:
        taxable = input('Independently expected taxable PnL (? if undecided): ').strip()
        amount = None if taxable == '?' else expected_amount(
            taxable, input('Independently expected tax-free PnL: ').strip(),
        )
        reason = input('Reason and evidence, or what is missing: ').strip()
        decision = Expectation(amount=amount, reason=reason)
        record(root, manifest, key, decision)
        print('Saved a local review for this capture.')
        return _check(root, directory, {key: decision}, 1)
    return 0
