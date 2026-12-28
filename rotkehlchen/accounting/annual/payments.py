"""Match external transaction references to native receipts without retaining upload data."""
import csv
import json
import re
from hashlib import sha256
from io import StringIO
from typing import TYPE_CHECKING, Any, Final, Literal

from rotkehlchen.accounting.cost_basis.lots import serialize_quantity
from rotkehlchen.accounting.export.explorers import (
    DEFAULT_TRANSACTION_EXPLORERS,
    get_explorer_tx_base_url,
)
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.errors.misc import InputError
from rotkehlchen.locations.chains import (
    BITCOIN_LOCATIONS,
    BLOCKCHAIN_LOCATIONS,
    EVM_EVMLIKE_LOCATIONS,
)
from rotkehlchen.locations.constants import (
    LOCATION_BITCOIN,
    LOCATION_BITCOIN_CASH,
    LOCATION_SOLANA,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from .types import Movement

type _PaymentKey = tuple[str, str]  # location and canonical transaction reference

_EXPLORERS: Final = {
    **{
        url.removeprefix('https://').rstrip('/'): location
        for location in EVM_EVMLIKE_LOCATIONS
        if (url := get_explorer_tx_base_url(location, DEFAULT_TRANSACTION_EXPLORERS)) is not None
    },
    'blockstream.info/tx': LOCATION_BITCOIN,
    'mempool.space/tx': LOCATION_BITCOIN,
    'blockchain.com/explorer/transactions/btc': LOCATION_BITCOIN,
    'blockchain.com/explorer/transactions/bch': LOCATION_BITCOIN_CASH,
    'solscan.io/tx': LOCATION_SOLANA,
}
_EXPLORER_HOSTS: Final = frozenset(prefix.partition('/')[0] for prefix in _EXPLORERS)
_TX_LIKE: Final = re.compile(
    r'(?:^|[\s:/])0x|[0-9a-f]{64}|/(?:tx|transactions?)(?:[/?#]|$)', re.ASCII | re.IGNORECASE,
)
_STALE_SELECTION: Final = 'Payment selection no longer matches an eligible receipt. Preview again.'


def _transaction(location: str, tx_hash: str) -> _PaymentKey | None:
    """Bitcoin IDs are bare hex, EVM hashes include 0x and Solana signatures are case-sensitive."""
    if location == LOCATION_SOLANA:
        if not (64 <= len(tx_hash) <= 88 and tx_hash.isascii() and tx_hash.isalnum()):
            return None
        try:
            Signature.from_string(tx_hash)
        except ValueError:
            return None
        return location, tx_hash

    if (
        (location in EVM_EVMLIKE_LOCATIONS and re.fullmatch(r'0[xX][0-9a-fA-F]{64}', tx_hash)) or
        (location in BITCOIN_LOCATIONS and re.fullmatch(r'[0-9a-fA-F]{64}', tx_hash))
    ):
        return location, tx_hash.lower()
    return None


def _parse_id(value: str) -> _PaymentKey | Literal['skipped', 'invalid']:
    """Accept an exact explorer host and transaction path or an explicit location:hash."""
    prefix, colon, tx_hash = value.partition(':')
    if colon and (location := prefix.strip().lower().replace('_', ' ')) in BLOCKCHAIN_LOCATIONS:
        return _transaction(location, tx_hash.strip()) or 'invalid'

    path = value.partition('?')[0].partition('#')[0].removesuffix('/')
    if path.lower().startswith(('https://', 'http://')):
        path = path.partition('://')[2]
    base, slash, tx_hash = path.rpartition('/')
    if slash and base.isascii() and (
        network := _EXPLORERS.get(base.lower().removeprefix('www.'))
    ) is not None:
        return _transaction(network, tx_hash) or 'invalid'

    if (
        path.partition('/')[0].lower().removeprefix('www.') in _EXPLORER_HOSTS or
        _TX_LIKE.search(value)
    ):
        return 'invalid'
    return 'skipped'


def _external_ids(data: str, column: str) -> Iterator[str]:
    """Read only the selected column. Neither headers nor field values belong in errors."""
    try:
        reader = csv.reader(StringIO(data.removeprefix('\ufeff'), newline=''), strict=True)
        headers = [field.strip() for field in next(reader, [])]
        if not (column := column.strip()) or column not in headers:
            raise InputError('Payment CSV is missing the selected column.')
        if headers.count(column) > 1:
            raise InputError('Payment CSV contains duplicate columns for the selected header.')
        index = headers.index(column)
        for row in reader:
            checkpoint()
            if not row:
                continue
            if len(row) != len(headers):
                raise InputError(f'Unexpected field count in payment CSV row {reader.line_num}.')
            for value in row[index].split(';'):
                checkpoint()
                yield value.strip()
                if '?' in value or '#' in value:
                    break
    except csv.Error:
        raise InputError('Invalid payment CSV. Check the quoting and field lengths.') from None


def _receipts(legs: Iterable[Movement]) -> Iterator[tuple[_PaymentKey, Movement]]:
    """Compare native IDs to validated keys, excluding legs disqualified during pairing."""
    for leg in legs:
        checkpoint()
        if (
            leg.payment_tx and leg.destination is not None and leg.source is None and
            not leg.problem and not leg.pair and not leg.matched_ref
        ):
            location = leg.destination.location
            tx_hash = leg.payment_tx if location == LOCATION_SOLANA else leg.payment_tx.lower()
            yield (location, tx_hash), leg


def _candidate(leg: Movement) -> dict[str, str | int]:
    bucket = leg.bucket
    return {
        'source_digest': sha256(json.dumps((
            leg.source_details, leg.category, leg.treatment, leg.notes,
        )).encode()).hexdigest(),
        'ref': leg.ref,
        'asset': bucket.asset,
        'amount': serialize_quantity(leg.amount),
        'address': bucket.location_label or '',
        'timestamp': leg.timestamp,
    }


def preview_payments(
        legs: Iterable[Movement],
        data: str,
        column: str = 'External ID',
) -> dict[str, Any]:
    """Keep transaction groups in upload order and all candidates in native history order."""
    payments: dict[_PaymentKey, dict[str, Any]] = {}
    skipped = invalid = 0
    for value in _external_ids(data, column):
        if (key := _parse_id(value)) == 'skipped':
            skipped += 1
        elif key == 'invalid':
            invalid += 1
        elif key in payments:
            payments[key]['occurrences'] += 1
        else:
            payments[key] = {
                'location': key[0], 'tx_hash': key[1], 'occurrences': 1, 'candidates': [],
            }

    if payments:
        for key, leg in _receipts(legs):
            if (payment := payments.get(key)) is not None:
                payment['candidates'].append(_candidate(leg))
    return {'payments': list(payments.values()), 'skipped': skipped, 'invalid': invalid}


def confirmed_payments(legs: list[Movement], entries: list[dict[str, Any]]) -> dict[str, str]:
    """Recheck every reviewed field against current history before marking a receipt invoiced."""
    if not entries:
        return {}

    selections: dict[str, dict[str, Any]] = {}
    claimed: set[_PaymentKey] = set()
    for entry in entries:
        checkpoint()
        if (
            not isinstance(entry, dict) or not isinstance(ref := entry.get('ref'), str) or
            not isinstance(location := entry.get('location'), str) or
            not isinstance(tx_hash := entry.get('tx_hash'), str) or
            type(entry.get('timestamp')) is not int or
            (key := _transaction(location, tx_hash)) is None
        ):
            raise InputError('Invalid payment selection.')
        if ref in selections or key in claimed:
            raise InputError('Select a receipt and its payment transaction only once.')
        claimed.add(key)
        selections[ref] = {**entry, 'tx_hash': key[1]}

    reasons: dict[str, str] = {}
    for (location, tx_hash), leg in _receipts(legs):
        if (selection := selections.get(leg.ref)) is None:
            continue
        if leg.ref in reasons or selection != {
            **_candidate(leg), 'location': location, 'tx_hash': tx_hash,
        }:
            raise InputError(_STALE_SELECTION)
        reasons[leg.ref] = f'Confirmed invoiced payment from {location} transaction {tx_hash}'

    if len(reasons) != len(selections):
        raise InputError(_STALE_SELECTION)
    return reasons
