"""Stage Subscan rows for one annual close without changing native history."""
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from rotkehlchen.chain.substrate.ss58 import ss58_decode, ss58_encode
from rotkehlchen.chain.substrate.utils import KUSAMA_SS58_FORMAT
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_KSM
from rotkehlchen.errors.misc import InputError
from rotkehlchen.fval import FVal
from rotkehlchen.locations.constants import LOCATION_KUSAMA
from rotkehlchen.tasks.historical_balances import Bucket

from .opening import csv_rows, number
from .quantities import adjust_units
from .types import Movement

if TYPE_CHECKING:
    from collections.abc import Iterable

_STAKING: Final = {
    'Event Index', 'Era', 'Date', 'Block', 'Extrinsic Index', 'Value', 'Action', 'Stash',
}
_COLUMNS: Final = {
    'relay': _STAKING,
    'asset_hub': _STAKING,
    'extrinsics': {
        'Extrinsic ID', 'Date', 'Block', 'Extrinsic Hash', 'Result', 'Action', 'Fee', 'Earned',
    },
    'transfers': {'Extrinsic ID', 'Extrinsic Hash', 'Date', 'From', 'To', 'Amount', 'Fee'},
}
_FIELDS: Final = {'network', 'kind', 'address', 'reference', 'timestamp', 'amount'}
_ACTIVITY_FIELDS: Final = _FIELDS | {'extrinsic_index'}
_HEX: Final = re.compile(r'(?:0[xX])?([0-9a-fA-F]{64})')
_INDEX: Final = re.compile(r'([0-9]{1,20})-([0-9]{1,20})')
_REWARD_GROUP: Final = re.compile(r'ksm([0-9]+)-([0-9]+)\?event=([0-9]+)-([0-9]+)')
_DATE: Final = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}')
_TOKEN_COLUMNS: Final = {
    prefix + name for prefix in ('', 'fee', 'earned', 'amount')
    for name in ('token', 'asset', 'symbol', 'currency', 'tokensymbol', 'assetsymbol')
}
_STATUS_COLUMNS: Final = {
    prefix + name for prefix in ('', 'transfer', 'extrinsic', 'transaction', 'event', 'reward')
    for name in ('status', 'result', 'success', 'issuccess', 'successful', 'issuccessful')
}
_UNCLAIMED_COLUMNS: Final = _STATUS_COLUMNS | {
    'action', 'date', 'block', 'eventindex', 'extrinsicindex', 'value',
}


def _address(value: str) -> str:
    if match := _HEX.fullmatch(value):
        return ss58_encode(bytes.fromhex(match[1]), KUSAMA_SS58_FORMAT)

    if len(value) <= 48:
        try:
            return ss58_encode(ss58_decode(value, KUSAMA_SS58_FORMAT), KUSAMA_SS58_FORMAT)
        except ValueError:
            pass  # The decoder's exception can contain untrusted input.
    raise InputError('Expected a Kusama SS58 address or a 32-byte account ID.')


def _timestamp(value: str, line: int) -> int:
    if _DATE.fullmatch(value):
        try:
            return int(datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp())
        except ValueError:
            pass  # Report the row, never the date supplied by the user.
    raise InputError(f'Expected a UTC date in YYYY-MM-DD HH:MM:SS format in Kusama row {line}.')


def _amount(value: str, line: int, *, optional: bool = False) -> FVal:
    if optional and value in ('', '-', '--'):
        return ZERO
    amount = number(value.removesuffix(' KSM'), f'KSM amount in row {line}')
    if not optional and amount == ZERO:
        raise InputError(f'Expected a positive KSM amount in row {line}.')
    if len(canonical := str(amount)) > 160 or FVal(canonical) != amount:
        raise InputError(f'KSM amount has too many significant digits in row {line}.')
    return amount


def _column_name(name: str) -> str:
    return name.strip().casefold().replace(' ', '').replace('_', '').replace('-', '')


def _row_success(row: dict[str, str], kind: str, line: int) -> bool:
    """All supplied units and outcomes must agree. Only extrinsics can report a failed call."""
    success = None if kind == 'extrinsics' else True
    for name, value in row.items():
        column = _column_name(name)
        if column in _TOKEN_COLUMNS and value.casefold() != 'ksm':
            raise InputError(f'Expected KSM as the Kusama token in row {line}.')
        if column not in _STATUS_COLUMNS:
            continue

        result = value.casefold()
        if result in ('success', 'successful', 'succeeded', 'true', '1') or (
            kind in ('relay', 'asset_hub') and result == 'claimed'
        ):
            succeeded = True
        elif result in ('fail', 'failed', 'failure', 'false', '0'):
            succeeded = False
        else:
            raise InputError(f'Unknown Kusama result or status in row {line}.')
        if success is not None and success != succeeded:
            raise InputError(f'Conflicting or unsuccessful Kusama status in row {line}.')
        success = succeeded

    assert success is not None  # The extrinsics export requires Result.
    return success


class _Index(NamedTuple):
    block: int
    position: int

    def __str__(self) -> str:
        return f'{self.block}-{self.position}'


def _index(value: str, line: int, name: str = 'extrinsic') -> _Index:
    if (match := _INDEX.fullmatch(value)) is None:
        raise InputError(f'Invalid Kusama {name} index in row {line}.')
    return _Index(int(match[1]), int(match[2]))


def _row_indices(row: dict[str, str], line: int, staking: bool) -> tuple[_Index, _Index | None]:
    event: _Index | None
    if staking:
        index = _index(row['Extrinsic Index'], line, 'staking')
        event = _index(row['Event Index'], line, 'staking')
    else:
        index = _index(row['Extrinsic ID'], line)
        event = _index(row['Event Index'], line, 'event') if 'Event Index' in row else None
    if (
        (event is not None and event.block != index.block) or
        ('Block' in row and (
            not re.fullmatch(r'[0-9]{1,20}', row['Block']) or int(row['Block']) != index.block
        ))
    ):
        raise InputError(f'Conflicting Kusama block in row {line}.')
    return index, event


class _Record(NamedTuple):
    network: str
    kind: str
    address: str
    reference: str
    timestamp: int
    amount: FVal
    extrinsic_index: _Index
    event: _Index | None = None

    def serialize(self) -> dict[str, Any]:
        checkpoint()
        result: dict[str, Any] = {
            'network': self.network, 'kind': self.kind, 'address': self.address,
            'reference': self.reference, 'timestamp': self.timestamp, 'amount': str(self.amount),
        }
        if self.kind != 'reward':
            result['extrinsic_index'] = str(self.extrinsic_index)
        return result

    def movement(self) -> Movement:
        checkpoint()
        account = Bucket(LOCATION_KUSAMA, self.address, None, A_KSM.identifier)
        outgoing = self.kind in ('send', 'fee')
        return Movement(
            ref=f'kusama:{self.network}:{self.kind}:{self.reference}',
            group=f'ksm{self.reference}',
            source_details=(
                () if self.kind == 'reward' else ((self.network, str(self.extrinsic_index)),)
            ),
            timestamp=self.timestamp,
            amount=self.amount,
            source=account if outgoing else None,
            destination=None if outgoing else account,
            category='staking reward' if self.kind == 'reward' else self.kind,
            treatment={'reward': 'income', 'fee': 'expense'}.get(self.kind, 'review'),
        )


def _order(record: _Record) -> tuple[int, _Index, str, bool, int, str]:
    """Keep simultaneous effects in block, extrinsic and event order with each fee last."""
    checkpoint()
    return (
        record.timestamp, record.extrinsic_index, record.network, record.kind == 'fee',
        record.event.position if record.event is not None else -1, record.kind,
    )


class _Extrinsic(NamedTuple):
    signer: str | None
    success: bool
    action: str
    fee: FVal
    earned: FVal


class _Transfer(NamedTuple):
    sender: str
    recipient: str
    amount: FVal
    fee: FVal
    event: _Index | None
    explicit_success: bool


@dataclass
class _Transaction:
    """A hash can occur in both exports. Reconcile them before posting a sender fee."""
    index: _Index
    timestamp: int
    extrinsic: _Extrinsic | None = None
    transfer: _Transfer | None = None
    rewards: FVal = ZERO

    def add(self, kind: str, row: dict[str, str], line: int, event: _Index | None) -> bool:
        """Return False for a repeated source row. A batch needs a more precise identifier."""
        success = _row_success(row, kind, line)
        fee = _amount(row['Fee'], line, optional=True)
        if kind == 'extrinsics':
            signers = {
                _address(value) for name, value in row.items()
                if _column_name(name) in ('from', 'signer', 'sender', 'signeraddress') and value
            }
            if len(signers) > 1:
                raise InputError(f'Conflicting Kusama signer columns in row {line}.')
            extrinsic = _Extrinsic(
                next(iter(signers), None),
                success, row['Action'].casefold(), fee,
                _amount(row['Earned'], line, optional=True) if success else ZERO,
            )
            if self.extrinsic is None:
                self.extrinsic = extrinsic
                return True
            if self.extrinsic == extrinsic:
                return False
        else:
            transfer = _Transfer(
                _address(row['From']), _address(row['To']),
                _amount(row['Amount'], line), fee, event,
                any(_column_name(name) in _STATUS_COLUMNS for name in row),
            )
            if self.transfer is None:
                self.transfer = transfer
                return True
            if self.transfer == transfer:
                return False
        raise InputError(f'Conflicting Kusama rows for the same extrinsic in row {line}.')

    def records(self, address: str, reference: str) -> list[_Record]:
        """Only a successful payout can summarize the selected stash's distinct reward events."""
        extrinsic, transfer = self.extrinsic, self.transfer
        if self.rewards > ZERO and extrinsic is not None and not extrinsic.success:
            raise InputError('Conflicting Kusama rewards for a failed extrinsic.')
        if transfer is not None and address not in (transfer.sender, transfer.recipient):
            return []

        if extrinsic is not None and extrinsic.signer is not None:
            if transfer is None and extrinsic.signer != address:
                return []
            if transfer is not None and extrinsic.signer != transfer.sender:
                raise InputError('Conflicting Kusama signer and transfer sender.')

        fee = extrinsic.fee if extrinsic is not None else ZERO
        earned = extrinsic.earned if extrinsic is not None else ZERO
        if self.rewards > ZERO and (
            transfer is not None or earned not in (ZERO, self.rewards)
        ):
            raise InputError('Conflicting Kusama rewards and activity for the same extrinsic.')

        records = []
        if earned > ZERO and self.rewards == ZERO:
            records.append(_Record(
                'relay', 'grant', address, reference, self.timestamp, earned, self.index,
            ))
        if transfer is not None:
            if transfer.explicit_success and extrinsic is not None and not extrinsic.success:
                raise InputError('Conflicting Kusama transfer and extrinsic statuses.')
            sending = transfer.sender == address
            if sending:
                if extrinsic is not None and fee != transfer.fee:
                    raise InputError('Conflicting sender fees in Kusama exports.')
                fee = transfer.fee
            else:
                # The transfer identifies the payer even when both exports list the fee.
                fee = ZERO
            if transfer.sender != transfer.recipient and (extrinsic is None or extrinsic.success):
                if not sending and records:
                    raise InputError('A Kusama receipt and earned amount share one extrinsic.')
                records.append(_Record(
                    'relay', 'send' if sending else 'receipt', address, reference,
                    self.timestamp, transfer.amount, self.index,
                ))

        if fee > ZERO:
            records.append(_Record(
                'relay', 'fee', address, reference, self.timestamp, fee, self.index,
            ))
        return records


def preview_kusama(
        files: list[dict[str, str]],
        start: int,
        end: int,
        address: str | None = None,
) -> dict[str, Any]:
    """Normalize claimed rewards and account activity in the UTC interval [start, end)."""
    if not isinstance(files, list) or not files:
        raise InputError('Expected at least one Kusama CSV file.')
    if address is not None:
        if not isinstance(address, str):
            raise InputError('Invalid Kusama address.')
        address = _address(address.strip())

    rewards: dict[tuple[str, _Index], _Record] = {}
    transactions: dict[str, _Transaction] = {}
    hashes: dict[_Index, str] = {}
    transfer_events: dict[_Index, _Index] = {}
    skipped = unclaimed = duplicates = 0
    for file in files:
        checkpoint()
        if (
            not isinstance(file, dict) or file.keys() != {'kind', 'csv'} or
            not isinstance(kind := file['kind'], str) or kind not in _COLUMNS or
            not isinstance(file['csv'], str)
        ):
            raise InputError('Invalid Kusama file or file type.')

        staking = kind in ('relay', 'asset_hub')
        for line, row in csv_rows(file['csv'], _COLUMNS[kind], 'Kusama'):
            if staking:
                if any(
                    value.casefold() == 'unclaimed' and _column_name(key) in _UNCLAIMED_COLUMNS
                    for key, value in row.items()
                ):
                    unclaimed += 1
                    continue
                if row['Action'].casefold() not in ('staking(rewarded)', 'staking(reward)'):
                    skipped += 1
                    continue

            if not start <= (timestamp := _timestamp(row['Date'], line)) < end:
                skipped += 1
                continue
            index, event = _row_indices(row, line, staking)
            if staking:
                _row_success(row, kind, line)
                stash = _address(row['Stash'])
                if address is not None and address != stash:
                    skipped += 1
                    continue
                assert event is not None  # Required staking column.
                reward = _Record(
                    kind, 'reward', stash, f'{index}?event={event}', timestamp,
                    _amount(row['Value'], line), index, event,
                )
                if (previous := rewards.get(key := (kind, event))) is not None:
                    if previous != reward:
                        raise InputError(f'Conflicting Kusama staking event in row {line}.')
                    duplicates += 1
                else:
                    rewards[key] = reward
                continue

            if (match := _HEX.fullmatch(row['Extrinsic Hash'])) is None:
                raise InputError(f'Invalid Kusama extrinsic hash in row {line}.')
            reference = '0x' + match[1].lower()
            transaction = transactions.setdefault(reference, _Transaction(index, timestamp))
            if (
                hashes.setdefault(index, reference) != reference or
                transaction.index != index or transaction.timestamp != timestamp
            ):
                raise InputError(f'Conflicting Kusama extrinsic identity in row {line}.')
            if (
                kind == 'transfers' and event is not None and
                transfer_events.setdefault(event, index) != index
            ):
                raise InputError(f'Conflicting Kusama transfer event in row {line}.')
            if not transaction.add(kind, row, line, event):
                duplicates += 1

    records = list(rewards.values())
    if transactions and address is None:
        if len(accounts := {record.address for record in records}) != 1:
            raise InputError('Specify one Kusama address for extrinsics and transfers.')
        address = accounts.pop()

    for reward in records:
        checkpoint()
        if reward.network != 'relay':
            continue
        if reward.event in transfer_events:
            raise InputError('Conflicting Kusama transfer and reward event.')
        if (matched_hash := hashes.get(reward.extrinsic_index)) is not None:
            transaction = transactions[matched_hash]
            transaction.rewards = adjust_units(transaction.rewards, reward.amount)

    for reference, transaction in transactions.items():
        checkpoint()
        assert address is not None
        if entries := transaction.records(address, reference):
            records.extend(entries)
        elif transaction.rewards == ZERO:
            skipped += 1

    selected = []
    senders = []
    for record in _ordered(records, transactions.values()):
        selected.append(record.serialize())
        if record.kind == 'receipt':
            transfer = transactions[record.reference].transfer
            assert transfer is not None  # Only an incoming transfer produces a receipt.
            senders.append({'reference': record.reference, 'address': transfer.sender})

    return {
        'kusama': selected,
        **({'senders': senders} if senders else {}),
        'skipped': skipped,
        'unclaimed': unclaimed,
        'duplicates': duplicates,
    }


def _confirmed(entry: dict[str, Any], start: int, end: int, line: int) -> _Record:
    checkpoint()
    if (
        not isinstance(entry, dict) or
        entry.keys() != (_FIELDS if entry.get('kind') == 'reward' else _ACTIVITY_FIELDS) or
        any(not isinstance(value, str) for key, value in entry.items() if key != 'timestamp') or
        type(timestamp := entry['timestamp']) is not int or not start <= timestamp < end or
        (network := entry['network']) not in ('relay', 'asset_hub') or
        (address := entry['address']) != _address(address)
    ):
        raise InputError(f'Invalid or out-of-period Kusama entry {line}.')
    kind, reference = entry['kind'], entry['reference']
    if kind == 'reward':
        raw_index, _, raw_event = reference.partition('?event=')
        index = _index(raw_index, line, 'staking')
        event = _index(raw_event, line, 'staking')
        if event.block != index.block or reference != f'{index}?event={event}':
            raise InputError(f'Invalid Kusama staking reference in entry {line}.')
    else:
        index = _index(entry['extrinsic_index'], line)
        event = None
        if (
            network != 'relay' or kind not in ('fee', 'grant', 'receipt', 'send') or
            entry['extrinsic_index'] != str(index) or
            not re.fullmatch(r'0x[0-9a-f]{64}', reference)
        ):
            raise InputError(f'Invalid Kusama activity or reference in entry {line}.')
    if not re.fullmatch(r'(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)', entry['amount']):
        raise InputError(f'Invalid KSM amount in entry {line}.')
    return _Record(
        network, kind, address, reference, timestamp, _amount(entry['amount'], line), index, event,
    )


def _ordered(
        records: list[_Record],
        transactions: Iterable[_Transaction] = (),
) -> list[_Record]:
    """Validate block times even for preview transactions that yielded no movements."""
    timestamps: dict[str, dict[int, int]] = defaultdict(dict)

    def check_time(network: str, index: _Index, timestamp: int) -> None:
        if timestamps[network].setdefault(index.block, timestamp) != timestamp:
            raise InputError('Conflicting Kusama extrinsic timestamps within one block.')

    for transaction in transactions:
        checkpoint()
        check_time('relay', transaction.index, transaction.timestamp)

    events: set[tuple[str, _Index]] = set()
    hashes: dict[_Index, str] = {}
    indices: dict[str, _Index] = {}
    kinds: dict[_Index, set[str]] = {}
    accounts: set[str] = set()
    for line, record in enumerate(records, start=1):
        checkpoint()
        accounts.add(record.address)
        index = record.extrinsic_index
        check_time(record.network, index, record.timestamp)
        if record.event is not None:
            if (event := (record.network, record.event)) in events:
                raise InputError(f'Duplicate Kusama staking event in entry {line}.')
            events.add(event)
            if record.network == 'asset_hub':
                continue
        elif (
            hashes.setdefault(index, record.reference) != record.reference or
            indices.setdefault(record.reference, index) != index
        ):
            raise InputError(f'Conflicting Kusama extrinsic identity in entry {line}.')

        seen = kinds.setdefault(index, set())
        if record.kind in seen and record.kind != 'reward':
            raise InputError(f'Duplicate Kusama entry {line}.')
        seen.add(record.kind)
        if (
            ('receipt' in seen and len(seen) > 1) or
            ('reward' in seen and not seen <= {'reward', 'fee'})
        ):
            raise InputError(f'Conflicting Kusama activity in entry {line}.')
    if hashes and len(accounts) != 1:
        raise InputError('Conflicting accounts for Kusama activity.')
    for blocks in timestamps.values():
        for lower, higher in pairwise(sorted(blocks)):
            checkpoint()
            if blocks[lower] > blocks[higher]:
                raise InputError(
                    'Conflicting Kusama block timestamps. A higher block has an earlier time.',
                )
    return sorted(records, key=_order)


def kusama_movements(
        entries: list[dict[str, Any]],
        start: int,
        end: int,
) -> list[Movement]:
    """Revalidate the selected records independently of the ephemeral preview."""
    if not isinstance(entries, list):
        raise InputError('Expected a list of Kusama entries.')
    records = [_confirmed(entry, start, end, line) for line, entry in enumerate(entries, start=1)]
    return [record.movement() for record in _ordered(records)]


def kusama_group_key(group: str, ref: str) -> str:
    """Compare complete native indices and hashes independently of padding and hex prefixes."""
    key = group.strip().casefold()
    if not key.startswith('ksm'):
        return key
    if (match := _REWARD_GROUP.fullmatch(key)) is not None:
        # A reward is unique by network and event index, independently of the extrinsic.
        network = 'asset_hub' if ref.startswith('kusama:asset_hub:reward:') else 'relay'
        block, event = (part.lstrip('0') or '0' for part in match.groups()[2:])
        return f'ksm:{network}:event:{block}-{event}'
    if (match := _HEX.fullmatch(key[3:])) is not None:
        return f'ksm0x{match[1]}'
    return key


def check_kusama_duplicates(
        imported: list[Movement],
        existing: list[Movement],
) -> dict[str, str]:
    """Return exact correction pairs for exclusion checks after resolving overrides."""
    corrections: dict[str, str] = {}
    if not imported:
        return corrections
    groups: set[str] = set()
    signatures: dict[str, tuple[str | None, int, FVal, bool]] = {}
    for leg in imported:
        checkpoint()
        if leg.group:
            groups.add(kusama_group_key(leg.group, leg.ref))
        signatures[leg.ref] = (
            leg.bucket.location_label, leg.timestamp, leg.amount, leg.source is not None,
        )

    effects = set(signatures.values())
    for leg in existing:
        checkpoint()
        if kusama_group_key(leg.group, leg.ref) in groups or leg.ref in signatures:
            raise InputError('A Kusama reference already exists in annual history.')
        for outgoing, bucket in ((True, leg.source), (False, leg.destination)):
            if bucket is None or bucket.asset != A_KSM.identifier or not bucket.location_label:
                continue
            label = bucket.location_label
            if _HEX.fullmatch(label):
                label = _address(label)
            if (effect := (label, leg.timestamp, leg.amount, outgoing)) not in effects:
                continue
            if not leg.ref.startswith('adjustment:') or signatures.get(leg.matched_ref) != effect:
                raise InputError('A Kusama entry overlaps annual history or an adjustment.')
            corrections[leg.ref] = leg.matched_ref
    return corrections
