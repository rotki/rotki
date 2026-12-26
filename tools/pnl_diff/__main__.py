"""Compare both engines locally, then replay on the same inputs after a code change."""
import argparse
import json
import os
import re
import shutil
import subprocess  # noqa: S404
import sys
import tempfile
from datetime import datetime
from importlib.util import find_spec
from io import TextIOWrapper
from pathlib import Path
from typing import Any, Final, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rotkehlchen.constants.misc import GLOBALDB_NAME, GLOBALDIR_NAME, USERDB_NAME
from rotkehlchen.fval import FVal
from rotkehlchen.logging import TRACE, add_logging_level
from rotkehlchen.types import CostBasisMethod
from tools.pnl_diff.compare import compare
from tools.pnl_diff.expectations import check_expectations, load_expectations
from tools.pnl_diff.output import publish
from tools.pnl_diff.result import Result
from tools.pnl_diff.review import add_review_options, review, review_summary
from tools.pnl_diff.snapshot import (
    FORMAT_VERSION,
    REPLAY_FILES,
    fingerprints,
    read_manifest,
    read_password,
    reviewed_revision,
    snapshot,
    write_json,
)

REPO: Final = Path(__file__).resolve().parents[2]


class _WorkerFailure(NamedTuple):
    engine: str
    status: int


def _inconclusive(output: Path, *results: Result | _WorkerFailure) -> int:
    write_json(output / 'failure.json', {
        'version': FORMAT_VERSION,
        'exit_code': 2,
        'workers': {
            run.engine: {'exit_code': run.status, 'log': f'{run.engine}.log'}
            for run in results if isinstance(run, _WorkerFailure)
        },
    })
    return 2


def _revision() -> str:
    try:
        return subprocess.check_output(
            ['git', 'describe', '--always', '--dirty', '--abbrev=40'],  # noqa: S607
            cwd=REPO, stderr=subprocess.DEVNULL, text=True,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return 'unknown'


def _period(args: argparse.Namespace) -> tuple[int, int]:
    if args.year is not None:
        if args.from_ts is not None or args.to_ts is not None:
            raise ValueError('Specify either --year or both --from-ts and --to-ts.')
        if not 1970 <= args.year <= 9998:
            raise ValueError('Expected a year between 1970 and 9998.')
        timezone = ZoneInfo(args.timezone)
        start = int(datetime(args.year, 1, 1, tzinfo=timezone).timestamp())
        end = int(datetime(args.year + 1, 1, 1, tzinfo=timezone).timestamp()) - 1
    else:
        if args.from_ts is None or args.to_ts is None:
            raise ValueError('Specify --year or both --from-ts and --to-ts.')
        start, end = args.from_ts, args.to_ts
    if start < 0 or end < start or end > 253402300799:
        raise ValueError('Expected an ordered range of nonnegative Unix seconds.')
    return start, end


def _calculate(
        engine: str,
        source: Path,
        output: Path,
        params: dict[str, Any],
        password: str,
) -> Result | _WorkerFailure:
    """Give each worker disposable copies. The password travels only over a pipe."""
    print(f'Running {engine}...', flush=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        root = Path(temp)
        for folder, name in (('user', USERDB_NAME), (GLOBALDIR_NAME, GLOBALDB_NAME)):
            (root / folder).mkdir()
            shutil.copyfile(source / name, root / folder / name)
        worker = subprocess.run(
            [sys.executable, '-m', 'tools.pnl_diff.worker'],
            input=json.dumps({**params, 'engine': engine, 'root': temp, 'password': password}),
            env=os.environ | {'ROTKI_ACCOUNTING_UPDATE': 'True'},
            capture_output=True,
            text=True,
            check=False,
        )
        if worker.returncode != 0:
            error_path = output / f'{engine}.log'
            message = worker.stderr.replace(password, '[redacted]') if password else worker.stderr
            error_path.write_text(message, encoding='utf8')
            print(f'{engine} failed. See the private log at {error_path}.', file=sys.stderr)
            return _WorkerFailure(engine, worker.returncode)
    return Result.load(output / f'{engine}.json')


def _setup(args: argparse.Namespace) -> tuple[Path, Path, Path, dict[str, Any]]:
    if args.command == 'run':
        start, end = _period(args)
        reference = source = output = args.out.resolve()
        params = {'start': start, 'end': end, 'method': args.method}
        manifest = {
            'version': FORMAT_VERSION,
            'revision': _revision(),
            'parameters': params,
            'year': args.year,
            'timezone': args.timezone if args.year is not None else None,
            'price_policy': 'cache-only',
        }
    else:
        for label in (args.label, args.against):
            if label is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', label):
                raise ValueError('Use a single directory name for --label and --against.')
        reference = source = args.run.resolve()
        manifest = read_manifest(source)
        if args.against is not None:
            reference = source / args.against
            manifest['reference_revision'] = reviewed_revision(reference, manifest)
        output = source / args.label

    if output.is_relative_to(REPO):
        raise ValueError('Choose a private output directory outside this repository.')
    if output.exists():
        raise ValueError(f'Output already exists. Choose a new directory or label. {output}')
    return source, reference, output, manifest


def _checkpoint_note(checkpoint: Result) -> str:
    """Keep local timestamps in checkpoint.json and report what the replay exercised."""
    if checkpoint.failures:
        return 'The incremental pass failed. Check checkpoint.json before comparing results.'
    available = checkpoint.details.get('checkpoint_available')
    if (used := checkpoint.details.get('checkpoint_used')) is not None:
        if available is not None and used < available:
            return 'The incremental pass restored an earlier cost basis checkpoint.'
        return 'The incremental pass restored the latest available cost basis checkpoint.'
    if available is None:
        return 'No earlier cost basis checkpoint was available for the incremental pass.'
    return 'A cost basis checkpoint was available but the incremental pass did not use one.'


def _compare_run(args: argparse.Namespace) -> int:
    source, reference, output, manifest = _setup(args)
    params = manifest['parameters']
    tolerance = FVal(
        manifest.get('tolerance', '0') if args.tolerance is None else args.tolerance,
    )
    if not tolerance.num.is_finite() or tolerance < 0:
        raise ValueError('Tolerance must be finite and nonnegative.')
    if args.command == 'run' and find_spec('rotkehlchen.accounting.accountant') is None:
        raise ValueError('Capture on a revision with both engines. Use replay here.')
    reviews = load_expectations(source, manifest) if args.command == 'replay' else {}
    password = read_password(args.password_stdin)
    output.mkdir(mode=0o700, parents=True)
    if args.command == 'run':
        user_db = args.db.resolve()
        global_db = args.global_db or user_db.parent.parent.parent / GLOBALDIR_NAME / GLOBALDB_NAME
        try:
            snapshot(user_db, global_db, password, output)
        except (ValueError, OSError, KeyboardInterrupt):
            for name in (USERDB_NAME, GLOBALDB_NAME):
                (output / name).unlink(missing_ok=True)
            output.rmdir()
            raise
        legacy = _calculate('legacy', source, output, params, password)
        baseline = None
    else:
        legacy = Result.load(source / 'legacy.json')
        baseline = Result.load(reference / 'history.json')
        shutil.copyfile(reference / 'prices.json', output / 'prices.json')
    history = _calculate('history', source, output, params, password)
    if isinstance(legacy, _WorkerFailure) or isinstance(history, _WorkerFailure):
        return _inconclusive(output, legacy, history)
    checkpoint = (
        _calculate('checkpoint', source, output, params, password) if args.check_replay else None
    )
    if isinstance(checkpoint, _WorkerFailure):
        return _inconclusive(output, checkpoint)

    revision = _revision()
    if baseline is None:
        manifest['files'] = fingerprints(source)
    else:
        manifest['baseline_files'] = manifest.pop('files')
        manifest['replay_files'] = fingerprints(output, REPLAY_FILES)
        manifest['replay_revision'] = revision
    manifest['inputs'] = history.inputs
    manifest['tolerance'] = str(tolerance)
    write_json(output / 'manifest.json', manifest)
    settings = history.inputs['settings']
    print(f"Profit currency {settings['main_currency']}, method {settings['cost_basis_method']}")
    if count := history.details['issues_before_period']:
        print(f'{count} open issues started before this period.')
    if count := legacy.details['legacy_end_boundary_events']:
        print(f'Included {count} events after the start of the ending second in both reports.')
    if legacy.details['legacy_settings'] != history.details['legacy_settings']:
        print('Legacy-only settings:', legacy.details['legacy_settings'])
    summaries = [
        '# Realized PnL verification',
        '',
        f"Base `{manifest['revision']}`, tested `{revision}`.",
        f"Period {params['start']} through {params['end']} inclusive in Unix seconds.",
        f"Method {settings['cost_basis_method']}, cache-only prices, tolerance {tolerance}.",
        '',
    ]
    if manifest.get('year') is not None:
        summaries.insert(3, f"Calendar year {manifest['year']} in {manifest['timezone']}.")
    if 'reference_revision' in manifest:
        summaries.append(f"Reviewed history reference `{manifest['reference_revision']}`.")
    failed = different = gaps = False

    def report(name: str, left: Result, right: Result, prior: Result | None = None) -> None:
        nonlocal failed, different, gaps
        diff = compare(left, right, tolerance, prior)
        summaries.append(publish(output, name, diff, args.limit))
        failed |= bool(diff['failures'])
        different |= diff['different']
        gaps |= bool(diff['coverage']['before'] or diff['coverage']['after'])

    report('legacy_vs_history', legacy, history, baseline)
    if baseline is not None:
        report('baseline_vs_history', baseline, history)
    if reviews:
        checked = check_expectations(legacy, history, reviews, tolerance)
        write_json(output / 'reviewed.json', checked)
        summaries.append(review_summary(checked))
        different |= checked['exit_code'] == 1
        gaps |= checked['exit_code'] == 2
    if checkpoint is not None:
        report('history_vs_checkpoint', history, checkpoint)
        print(note := _checkpoint_note(checkpoint))
        summaries.append(f'  {note}')

    summaries.extend([
        '', '## Explanations, fixes and follow-ups', '',
        'Pending review. Explain material changes and coverage gaps before sharing.',
        'Link synthetic reproductions or fixes for unresolved regressions.', '',
    ])
    (output / 'summary.md').write_text('\n'.join(summaries), encoding='utf8')
    print(f'Private results in {output}. Review summary.md before sharing.')
    return 2 if failed else 1 if different else 2 if gaps else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run', help='Capture and compare legacy and history-based PnL')
    run.add_argument('--db', type=Path, required=True, help='Encrypted user database')
    run.add_argument('--global-db', type=Path, help='Matching global.db (inferred for profiles)')
    run.add_argument('--out', type=Path, required=True, help='New directory outside the repo')
    run.add_argument('--year', type=int, help='Calendar year in --timezone')
    run.add_argument('--timezone', default='UTC', help='IANA timezone for --year (default UTC)')
    run.add_argument('--from-ts', type=int, help='First Unix second, inclusive')
    run.add_argument('--to-ts', type=int, help='Last Unix second, inclusive')
    run.add_argument(
        '--method', type=str.lower, choices=[m.serialize() for m in CostBasisMethod],
        help='Override the accounting method on the working copies',
    )
    replay = commands.add_parser('replay', help='Run current history code on a saved capture')
    replay.add_argument('--run', type=Path, required=True, help='Original private run directory')
    replay.add_argument('--label', default='candidate', help='New subdirectory for these results')
    replay.add_argument('--against', help='Compare with this prior replay label on the same input')
    add_review_options(commands.add_parser('review', help='Inspect and assess discrepancies'))
    for command in (run, replay):
        command.add_argument('--password-stdin', action='store_true', help='Read one stdin line')
        command.add_argument('--tolerance', help='Absolute tolerance (default 0 or saved value)')
        command.add_argument('--check-replay', action='store_true', help='Test incremental replay')
        command.add_argument('--limit', type=int, default=10, help='Maximum printed event groups')
    args = parser.parse_args()
    if args.limit < 0:
        parser.error('--limit must be nonnegative')
    try:
        if args.command == 'review':
            return review(args)
        return _compare_run(args)
    except (ValueError, OSError, EOFError, ZoneInfoNotFoundError) as e:
        parser.error(str(e))


if __name__ == '__main__':
    os.umask(0o077)
    if isinstance(sys.stdout, TextIOWrapper):
        # A redirected Windows console may not encode a user-supplied group identifier.
        sys.stdout.reconfigure(errors='backslashreplace')
    add_logging_level('TRACE', TRACE)
    sys.exit(main())
