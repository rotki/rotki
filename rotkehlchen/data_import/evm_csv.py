"""Read address exports without deriving transaction or token data from formatted amounts."""
import csv
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from io import StringIO
from typing import Final, Literal, NamedTuple

from rotkehlchen.assets.spam_assets import make_spam_nft_transfer_filter
from rotkehlchen.chain.evm.constants import GENESIS_HASH, ZERO_ADDRESS
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.data_import.utils import SkippedCSVEntry
from rotkehlchen.db.constants import InternalTxSource
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.serialization.deserialize import (
    deserialize_evm_address,
    deserialize_timestamp_from_date,
)
from rotkehlchen.types import (
    ChainID,
    ChecksumEvmAddress,
    EVMTxHash,
    Timestamp,
    TokenKind,
    deserialize_evm_tx_hash,
)

ETHERSCAN_LIMIT: Final = 5000
BLOCKSCOUT_LIMIT: Final = 10000
MAX_ROW_ERRORS: Final = 10
HASH_RE: Final = re.compile(r'0x[0-9a-fA-F]{64}')
NATIVE_AMOUNT_RE: Final = re.compile(r'[0-9]{1,60}(?:\.[0-9]{1,18})?')
WEI_RE: Final = re.compile(r'[0-9]{1,78}')
type ExportKind = Literal['transactions', 'internal', 'tokens', 'nfts']


@dataclass(slots=True)
class FileResult:
    """Counts are per CSV row. A failed RPC lookup can affect more than one row."""
    explorer: str = ''
    kind: str = ''
    rows: int = 0
    imported: int = 0
    duplicates: int = 0
    skipped: int = 0
    invalid: int = 0
    failed: int = 0
    limit: int | None = None
    errors: list[str] = field(default_factory=list)

    def reject(self, line: int, reason: str) -> None:
        self.invalid += 1
        if len(self.errors) < MAX_ROW_ERRORS:
            self.errors.append(f'Row {line}: {reason}')


class CsvInternalTransaction(NamedTuple):
    from_address: ChecksumEvmAddress
    to_address: ChecksumEvmAddress
    value: int


class ExplorerRow(NamedTuple):
    file_index: int
    line: int
    block: int
    timestamp: Timestamp
    transfer: CsvInternalTransaction | None


class _Format(NamedTuple):
    source: InternalTxSource
    kind: ExportKind
    incoming: str = ''
    outgoing: str = ''


def _detect_format(header: list[str]) -> _Format:
    """Match stable columns only. Prices, native currency symbols and private tags vary."""
    columns = set(header)
    if len(columns) != len(header):
        raise DeserializationError('Duplicate column names. Use the original explorer CSV.')

    if 'parent transaction hash' in columns and 'amount' in columns:
        raise DeserializationError(
            'Download Page Data rounds internal amounts. Use CSV Export → Internal Transactions.',
        )

    if {'txhash', 'blocknumber', 'unixtimestamp', 'fromaddress', 'toaddress'} <= columns:
        if {'type', 'calltype', 'value', 'errcode', 'contractaddress'} <= columns:
            return _Format(InternalTxSource.BLOCKSCOUT, 'internal')
        if {'tokencontractaddress', 'tokenstransferred'} <= columns:
            return _Format(InternalTxSource.BLOCKSCOUT, 'tokens')
        if {'value', 'fee', 'status', 'contractaddress'} <= columns:
            return _Format(InternalTxSource.BLOCKSCOUT, 'transactions')

    if {'transaction hash', 'blockno', 'from'} <= columns:
        if 'unixtimestamp' in columns:
            incoming = [name for name in header if name.startswith('value_in(')]
            outgoing = [name for name in header if name.startswith('value_out(')]
            if (
                len(incoming) == len(outgoing) == 1 and
                incoming[0].removeprefix('value_in') == outgoing[0].removeprefix('value_out')
            ):
                if {'txto', 'contractaddress', 'type', 'status', 'errcode'} <= columns:
                    return _Format(
                        InternalTxSource.ETHERSCAN, 'internal', incoming[0], outgoing[0],
                    )
                if {'to', 'contractaddress', 'method'} <= columns:
                    return _Format(InternalTxSource.ETHERSCAN, 'transactions')
            if {'to', 'contractaddress', 'tokenvalue'} <= columns:
                return _Format(InternalTxSource.ETHERSCAN, 'tokens')
            if {'to', 'contractaddress'} <= columns and columns & {'token id', 'tokenid'}:
                return _Format(InternalTxSource.ETHERSCAN, 'nfts')
        elif {'datetime (utc)', 'to', 'status'} <= columns:
            # The page download is sufficient for hash discovery, even with display amounts.
            if 'txn fee' in columns:
                return _Format(InternalTxSource.ETHERSCAN, 'transactions')
            if 'token' in columns:
                return _Format(InternalTxSource.ETHERSCAN, 'tokens')
            if {'type', 'item'} <= columns:
                return _Format(InternalTxSource.ETHERSCAN, 'nfts')

    raise DeserializationError(
        'Unrecognized columns. Export transactions, internal transactions or token transfers '
        'for an address from Etherscan or Blockscout.',
    )


def _native_to_wei(amount: str) -> int:
    if NATIVE_AMOUNT_RE.fullmatch(amount) is None:
        raise DeserializationError('Expected an exact native amount with up to 18 decimal places.')
    with localcontext(prec=78):
        return int(Decimal(amount) * 10**18)


def _internal_value(
        row: dict[str, str],
        fmt: _Format,
        address: ChecksumEvmAddress,
        sender: ChecksumEvmAddress,
        recipient: ChecksumEvmAddress | None,
) -> int:
    """Etherscan's numeric Status is the error flag. Blockscout exports raw wei."""
    call_type = row.get('calltype', '').lower()
    kind = row['type'].lower()
    if (
        row['errcode'] or kind in ('delegatecall', 'callcode', 'staticcall') or
        call_type in ('delegatecall', 'callcode', 'staticcall')
    ):
        raise SkippedCSVEntry

    if (
        kind not in ('call', 'create', 'create2', 'suicide', 'selfdestruct') or
        call_type not in ('', 'call')
    ):
        raise DeserializationError('Unrecognized internal call type.')

    if fmt.source == InternalTxSource.ETHERSCAN:
        status = row['status'].lower()
        if status in ('1', 'failed', 'fail', 'reverted') or status.startswith('error'):
            raise SkippedCSVEntry
        if status not in ('0', 'success', 'ok'):
            raise DeserializationError('Unknown internal call status.')
        incoming, outgoing = _native_to_wei(row[fmt.incoming]), _native_to_wei(row[fmt.outgoing])
        if (
            (incoming and outgoing) or (incoming and address != recipient) or
            (outgoing and address != sender)
        ):
            raise DeserializationError('Value_IN or Value_OUT does not match this account.')
        value = incoming or outgoing
    else:
        if WEI_RE.fullmatch(row['value']) is None:
            raise DeserializationError('Expected a whole number of wei.')
        value = int(row['value'])

    if value == 0:
        raise SkippedCSVEntry
    if value >= 2**256:
        raise DeserializationError('Native amount is out of range.')
    return value


def _address(value: str) -> ChecksumEvmAddress:
    """Keep unknown CSV contents out of the report, including when privacy mode is on."""
    try:
        return deserialize_evm_address(value)
    except DeserializationError as e:
        raise DeserializationError('Invalid EVM address.') from e


def _timestamp(row: dict[str, str], scout: bool) -> Timestamp:
    """Keep the original cell out of errors from the shared date deserializer."""
    time = row.get('unixtimestamp')
    if time is not None and time.isascii() and time.isdecimal() and len(time) <= 12:
        return Timestamp(int(time))

    try:
        if time is None:
            return deserialize_timestamp_from_date(
                row['datetime (utc)'], '%Y-%m-%d %H:%M:%S', 'Etherscan',
            )
        if scout and len(time) <= 40:
            return deserialize_timestamp_from_date(time, 'iso8601', 'Blockscout')
    except (DeserializationError, ValueError, OverflowError, OSError) as e:
        raise DeserializationError('Invalid timestamp.') from e

    raise DeserializationError('Invalid timestamp.')


def _parse_row(
        row: dict[str, str],
        fmt: _Format,
        address: ChecksumEvmAddress,
) -> tuple[EVMTxHash, int, Timestamp, CsvInternalTransaction | None]:
    scout = fmt.source == InternalTxSource.BLOCKSCOUT
    raw_hash = row['txhash' if scout else 'transaction hash']
    if HASH_RE.fullmatch(raw_hash) is None or (tx_hash := deserialize_evm_tx_hash(raw_hash)) == GENESIS_HASH:  # noqa: E501
        raise DeserializationError('Expected a 32-byte transaction hash.')

    block = row['blocknumber' if scout else 'blockno']
    if not block.isascii() or not block.isdecimal() or len(block) > 19:
        raise DeserializationError('Invalid block number.')

    timestamp = _timestamp(row, scout)
    sender = _address(row['fromaddress' if scout else 'from'])
    target = row['toaddress'] if scout else row['txto' if fmt.kind == 'internal' else 'to']
    recipient = _address(target) if target else None
    if (created := row.get('contractaddress')) and (
        (fmt.kind == 'transactions' and recipient is None) or
        (fmt.kind == 'internal' and row['type'].lower() in ('create', 'create2'))
    ):
        contract = _address(created)
        if recipient not in (None, ZERO_ADDRESS, contract):
            raise DeserializationError('Conflicting contract creation addresses.')
        recipient = contract
    if address not in (sender, recipient):
        raise DeserializationError('This row does not involve the selected account.')

    transfer = None
    if fmt.kind == 'internal':
        value = _internal_value(row, fmt, address, sender, recipient)
        if recipient is None:
            raise DeserializationError('Missing internal transfer recipient or creation address.')
        transfer = CsvInternalTransaction(
            from_address=sender,
            to_address=recipient,
            value=value,
        )

    return tx_hash, int(block), timestamp, transfer


def parse_explorer_csv(
        data: bytes,
        address: ChecksumEvmAddress,
        file_index: int,
        result: FileResult,
        chain_id: ChainID,
) -> dict[EVMTxHash, list[ExplorerRow]]:
    """Read one export before writing anything. A broken CSV structure invalidates the file."""
    rows: defaultdict[EVMTxHash, list[ExplorerRow]] = defaultdict(list)
    try:
        reader = csv.reader(StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
        header = [column.strip().lower() for column in next(reader, [])]
        fmt = _detect_format(header)
        result.explorer = fmt.source.name.lower()
        result.kind = fmt.kind
        # Address NFT exports identify the standard and contract. Page downloads and
        # Blockscout's mixed token file may not, so leave those to the receipt decoder.
        nft_filters = {}
        if fmt.kind == 'nfts' and 'contractaddress' in header:
            nft_filters = {
                '721': make_spam_nft_transfer_filter(chain_id, TokenKind.ERC721),
                '1155': make_spam_nft_transfer_filter(chain_id, TokenKind.ERC1155),
            }
        for fields in reader:
            if not fields:
                continue
            result.rows += 1
            if result.rows % 500 == 0:
                checkpoint()
            # The current Etherscan and BaseScan internal export appends an unlabelled empty
            # private note even with private notes disabled.
            if (
                fmt.source == InternalTxSource.ETHERSCAN and fmt.kind == 'internal' and
                len(fields) == len(header) + 1 and fields[-1] == ''
            ):
                fields.pop()

            if len(fields) != len(header):
                result.reject(reader.line_num, 'The column count differs from the header.')
                continue

            try:
                row = dict(zip(header, (value.strip() for value in fields), strict=True))
                tx_hash, block, timestamp, transfer = _parse_row(row, fmt, address)
                if nft_filters and (
                    is_spam := nft_filters.get(row.get('type', '').lower().removeprefix('erc-'))
                ) is not None and is_spam({
                    'contractAddress': row['contractaddress'],
                    'tokenName': row.get('tokenname', ''),
                    'tokenSymbol': row.get('tokensymbol', ''),
                    'tokenValue': row.get('quantity', ''),
                }):
                    raise SkippedCSVEntry
            except SkippedCSVEntry:
                result.skipped += 1
            except (DeserializationError, ValueError, OverflowError, OSError) as e:
                result.reject(reader.line_num, str(e)[:200])
            else:
                rows[tx_hash].append(ExplorerRow(
                    file_index, reader.line_num, block, timestamp, transfer,
                ))
    except (UnicodeDecodeError, csv.Error, DeserializationError) as e:
        result.errors = [
            str(e) if isinstance(e, DeserializationError) else
            'Invalid CSV. Use the original UTF-8 export.',
        ]
        result.invalid = result.rows
        result.skipped = 0
        return {}

    limit = ETHERSCAN_LIMIT if fmt.source == InternalTxSource.ETHERSCAN else BLOCKSCOUT_LIMIT
    if result.rows >= limit:
        result.limit = limit
    if result.rows == 0:
        result.errors.append('No rows in this export. Check the address and date range.')
    return rows
