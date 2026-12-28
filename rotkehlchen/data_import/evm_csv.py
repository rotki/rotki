"""Read address exports without deriving transaction or token data from formatted amounts."""
import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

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

if TYPE_CHECKING:
    from collections.abc import Callable

ETHERSCAN_LIMIT: Final = 5000
BLOCKSCOUT_LIMIT: Final = 10000
MAX_ROW_ERRORS: Final = 10
HASH_RE: Final = re.compile(r'0x[0-9a-fA-F]{64}')
NATIVE_AMOUNT_RE: Final = re.compile(r'[0-9]{1,60}(?:\.[0-9]{1,18})?')
WEI_RE: Final = re.compile(r'[0-9]{1,78}')
type ExportKind = Literal['transactions', 'internal', 'tokens', 'nfts']
type TimestampMode = Literal['unix', 'unix_or_iso', 'etherscan_date']
type NftTokenKind = Literal[TokenKind.ERC721, TokenKind.ERC1155]

_NFT_TYPE_MAP: Final[dict[str, NftTokenKind]] = {
    '721': TokenKind.ERC721,
    'erc721': TokenKind.ERC721,
    'erc-721': TokenKind.ERC721,
    '1155': TokenKind.ERC1155,
    'erc1155': TokenKind.ERC1155,
    'erc-1155': TokenKind.ERC1155,
}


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
    kind: ExportKind
    block: int
    timestamp: Timestamp
    transfer: CsvInternalTransaction | None


class _BaseCols(NamedTuple):
    source: InternalTxSource
    tx_hash: str
    block: str
    timestamp: str
    sender: str
    recipient: str
    limit: int | None
    timestamp_mode: TimestampMode
    contract: str | None = None


class _BlockscoutInternalIdx(NamedTuple):
    type_idx: int
    call_type: int
    errcode: int
    wei: int


class _EtherscanInternalIdx(NamedTuple):
    type_idx: int
    errcode: int
    status: int
    value_in: int
    value_out: int


class _NftSpamIdx(NamedTuple):
    contract: int
    nft_type: int
    token_name: int | None
    token_symbol: int | None
    quantity: int | None


type _InternalIdx = _BlockscoutInternalIdx | _EtherscanInternalIdx
type _FormatExtra = _InternalIdx | _NftSpamIdx | None


class _CsvFormat(NamedTuple):
    base: _BaseCols
    kind: ExportKind
    required: frozenset[str]
    any_of: frozenset[str] = frozenset()
    absent: frozenset[str] = frozenset()
    trailing_empty_cell: bool = False
    has_nft_spam: bool = False


@dataclass(frozen=True, slots=True)
class _ParsedFormat:
    base: _BaseCols
    kind: ExportKind
    trailing_empty_cell: bool
    tx_hash: int
    block: int
    timestamp: int
    sender: int
    recipient: int
    contract: int | None
    extra: _FormatExtra = None


_BLOCKSCOUT_COLS: Final = _BaseCols(
    InternalTxSource.BLOCKSCOUT, 'txhash', 'blocknumber', 'unixtimestamp',
    'fromaddress', 'toaddress', BLOCKSCOUT_LIMIT, 'unix_or_iso', 'contractaddress',
)
_BLOCKSCOUT_TOKEN_COLS: Final = _BLOCKSCOUT_COLS._replace(contract=None)
_ETHERSCAN_COLS: Final = _BaseCols(
    InternalTxSource.ETHERSCAN, 'transaction hash', 'blockno', 'unixtimestamp',
    'from', 'to', ETHERSCAN_LIMIT, 'unix', 'contractaddress',
)
_ETHERSCAN_INTERNAL_COLS: Final = _ETHERSCAN_COLS._replace(recipient='txto')
_ETHERSCAN_TOKEN_COLS: Final = _ETHERSCAN_COLS._replace(contract=None)
_ETHERSCAN_PAGE_COLS: Final = _BaseCols(
    InternalTxSource.ETHERSCAN, 'transaction hash', 'blockno', 'datetime (utc)',
    'from', 'to', None, 'etherscan_date',
)

_BS_BASE_REQ: Final = frozenset(
    {'txhash', 'blocknumber', 'unixtimestamp', 'fromaddress', 'toaddress'},
)
_ES_BASE_REQ: Final = frozenset({'transaction hash', 'blockno', 'unixtimestamp', 'from'})
_ES_PAGE_REQ: Final = frozenset({'transaction hash', 'blockno', 'datetime (utc)', 'from', 'to', 'status'})  # noqa: E501
_NO_UNIX_TS: Final = frozenset({'unixtimestamp'})

_CSV_FORMATS: Final[tuple[_CsvFormat, ...]] = (
    _CsvFormat(
        _BLOCKSCOUT_COLS, 'internal',
        _BS_BASE_REQ | {'type', 'calltype', 'value', 'errcode', 'contractaddress'},
    ),
    _CsvFormat(
        _BLOCKSCOUT_TOKEN_COLS, 'tokens',
        _BS_BASE_REQ | {'tokencontractaddress', 'tokenstransferred'},
    ),
    _CsvFormat(
        _BLOCKSCOUT_COLS, 'transactions',
        _BS_BASE_REQ | {'value', 'fee', 'status', 'contractaddress'},
    ),
    _CsvFormat(
        _ETHERSCAN_INTERNAL_COLS, 'internal',
        _ES_BASE_REQ | {'txto', 'contractaddress', 'type', 'status', 'errcode'},
        trailing_empty_cell=True,
    ),
    _CsvFormat(
        _ETHERSCAN_COLS, 'transactions',
        _ES_BASE_REQ | {'to', 'contractaddress', 'method'},
    ),
    _CsvFormat(
        _ETHERSCAN_TOKEN_COLS, 'tokens',
        _ES_BASE_REQ | {'to', 'contractaddress', 'tokenvalue'},
    ),
    _CsvFormat(
        _ETHERSCAN_COLS, 'nfts',
        _ES_BASE_REQ | {'to', 'contractaddress'},
        any_of=frozenset({'token id', 'tokenid'}),
        has_nft_spam=True,
    ),
    # Page downloads are sufficient for hash discovery, even with display amounts.
    _CsvFormat(
        _ETHERSCAN_PAGE_COLS, 'transactions', _ES_PAGE_REQ | {'txn fee'}, absent=_NO_UNIX_TS,
    ),
    _CsvFormat(_ETHERSCAN_PAGE_COLS, 'tokens', _ES_PAGE_REQ | {'token'}, absent=_NO_UNIX_TS),
    _CsvFormat(_ETHERSCAN_PAGE_COLS, 'nfts', _ES_PAGE_REQ | {'type', 'item'}, absent=_NO_UNIX_TS),
)


def _cell(fields: list[str], index: int) -> str:
    return fields[index].strip()


def _optional_cell(fields: list[str], index: int | None) -> str:
    return fields[index].strip() if index is not None else ''


def _match_native_pair(header: list[str], indices: dict[str, int]) -> tuple[int, int] | None:
    incoming = [name for name in header if name.startswith('value_in(')]
    outgoing = [name for name in header if name.startswith('value_out(')]
    if (
        len(incoming) != 1 or len(outgoing) != 1 or
        incoming[0].removeprefix('value_in') != outgoing[0].removeprefix('value_out')
    ):
        return None
    return indices[incoming[0]], indices[outgoing[0]]


def _detect_format(header: list[str]) -> _ParsedFormat:
    """Match stable columns only. Prices, native currency symbols and private tags vary."""
    indices = {column: idx for idx, column in enumerate(header)}
    if len(indices) != len(header):
        raise DeserializationError('Duplicate column names. Use the original explorer CSV.')

    columns = indices.keys()
    if 'parent transaction hash' in columns and 'amount' in columns:
        raise DeserializationError(
            'Download Page Data rounds internal amounts. Use CSV Export → Internal Transactions.',
        )

    for spec in _CSV_FORMATS:
        if not spec.required <= columns or not spec.absent.isdisjoint(columns):
            continue
        if spec.any_of and spec.any_of.isdisjoint(columns):
            continue

        base = spec.base
        contract_idx = indices.get(base.contract) if base.contract is not None else None
        extra: _FormatExtra = None
        if spec.kind == 'internal':
            if base.source == InternalTxSource.BLOCKSCOUT:
                extra = _BlockscoutInternalIdx(
                    type_idx=indices['type'],
                    call_type=indices['calltype'],
                    errcode=indices['errcode'],
                    wei=indices['value'],
                )
            else:
                if (native_pair := _match_native_pair(header, indices)) is None:
                    continue
                extra = _EtherscanInternalIdx(
                    type_idx=indices['type'],
                    errcode=indices['errcode'],
                    status=indices['status'],
                    value_in=native_pair[0],
                    value_out=native_pair[1],
                )
        elif spec.has_nft_spam and contract_idx is not None and (type_idx := indices.get('type')) is not None:  # noqa: E501
            extra = _NftSpamIdx(
                contract=contract_idx,
                nft_type=type_idx,
                token_name=indices.get('tokenname'),
                token_symbol=indices.get('tokensymbol'),
                quantity=indices.get('quantity'),
            )

        return _ParsedFormat(
            base=base,
            kind=spec.kind,
            trailing_empty_cell=spec.trailing_empty_cell,
            tx_hash=indices[base.tx_hash],
            block=indices[base.block],
            timestamp=indices[base.timestamp],
            sender=indices[base.sender],
            recipient=indices[base.recipient],
            contract=contract_idx,
            extra=extra,
        )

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
        fields: list[str],
        internal: _InternalIdx,
        address: ChecksumEvmAddress,
        sender: ChecksumEvmAddress,
        recipient: ChecksumEvmAddress | None,
) -> int:
    """Etherscan's numeric Status is the error flag. Blockscout exports raw wei."""
    call_type = (
        _cell(fields, internal.call_type).lower()
        if isinstance(internal, _BlockscoutInternalIdx) else ''
    )
    kind = _cell(fields, internal.type_idx).lower()
    if (
        _cell(fields, internal.errcode) or
        kind in ('delegatecall', 'callcode', 'staticcall') or
        call_type in ('delegatecall', 'callcode', 'staticcall')
    ):
        raise SkippedCSVEntry

    if (
        kind not in ('call', 'create', 'create2', 'suicide', 'selfdestruct') or
        call_type not in ('', 'call')
    ):
        raise DeserializationError('Unrecognized internal call type.')

    if isinstance(internal, _BlockscoutInternalIdx):
        raw_wei = _cell(fields, internal.wei)
        if WEI_RE.fullmatch(raw_wei) is None:
            raise DeserializationError('Expected a whole number of wei.')
        value = int(raw_wei)
    else:
        status = _cell(fields, internal.status).lower()
        if status in ('1', 'failed', 'fail', 'reverted') or status.startswith('error'):
            raise SkippedCSVEntry
        if status not in ('0', 'success', 'ok'):
            raise DeserializationError('Unknown internal call status.')
        incoming = _native_to_wei(_cell(fields, internal.value_in))
        outgoing = _native_to_wei(_cell(fields, internal.value_out))
        if (
            (incoming and outgoing) or (incoming and address != recipient) or
            (outgoing and address != sender)
        ):
            raise DeserializationError('Value_IN or Value_OUT does not match this account.')
        value = incoming or outgoing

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


def _timestamp(raw: str, mode: TimestampMode) -> Timestamp:
    """Keep the original cell out of errors from the shared date deserializer."""
    if mode != 'etherscan_date' and raw.isascii() and raw.isdecimal() and len(raw) <= 12:
        return Timestamp(int(raw))

    try:
        if mode == 'etherscan_date':
            return deserialize_timestamp_from_date(raw, '%Y-%m-%d %H:%M:%S', 'Etherscan')
        if mode == 'unix_or_iso' and len(raw) <= 40:
            return deserialize_timestamp_from_date(raw, 'iso8601', 'Blockscout')
    except (DeserializationError, ValueError, OverflowError, OSError) as e:
        raise DeserializationError('Invalid timestamp.') from e

    raise DeserializationError('Invalid timestamp.')


def _parse_row(
        fields: list[str],
        fmt: _ParsedFormat,
        address: ChecksumEvmAddress,
) -> tuple[EVMTxHash, int, Timestamp, CsvInternalTransaction | None]:
    raw_hash = _cell(fields, fmt.tx_hash)
    if HASH_RE.fullmatch(raw_hash) is None or (tx_hash := deserialize_evm_tx_hash(raw_hash)) == GENESIS_HASH:  # noqa: E501
        raise DeserializationError('Expected a 32-byte transaction hash.')

    block = _cell(fields, fmt.block)
    if not block.isascii() or not block.isdecimal() or len(block) > 19:
        raise DeserializationError('Invalid block number.')

    timestamp = _timestamp(_cell(fields, fmt.timestamp), fmt.base.timestamp_mode)
    sender = _address(_cell(fields, fmt.sender))
    target = _cell(fields, fmt.recipient)
    recipient = _address(target) if target else None
    if (created := _optional_cell(fields, fmt.contract)) and (
        (fmt.kind == 'transactions' and recipient in (None, ZERO_ADDRESS)) or
        (
            isinstance(fmt.extra, _BlockscoutInternalIdx | _EtherscanInternalIdx) and
            _cell(fields, fmt.extra.type_idx).lower() in ('create', 'create2')
        )
    ):
        contract = _address(created)
        if recipient not in (None, ZERO_ADDRESS, contract):
            raise DeserializationError('Conflicting contract creation addresses.')
        recipient = contract
    if address not in (sender, recipient):
        raise DeserializationError('This row does not involve the selected account.')

    transfer = None
    if isinstance(fmt.extra, _BlockscoutInternalIdx | _EtherscanInternalIdx):
        value = _internal_value(fields, fmt.extra, address, sender, recipient)
        if recipient is None:
            raise DeserializationError('Missing internal transfer recipient or creation address.')
        transfer = CsvInternalTransaction(from_address=sender, to_address=recipient, value=value)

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
    nft_filters: dict[NftTokenKind, Callable[[dict[str, Any]], bool]] = {}
    header_parsed = False
    try:
        with io.TextIOWrapper(io.BytesIO(data), encoding='utf-8-sig', newline='') as stream:
            reader = csv.reader(stream, strict=True)
            header = [column.strip().lower() for column in next(reader, [])]
            fmt = _detect_format(header)
            header_parsed = True
            result.explorer = fmt.base.source.name.lower()
            result.kind = fmt.kind
            header_len = len(header)

            for fields in reader:
                if not fields:
                    continue
                result.rows += 1
                if result.rows % 500 == 0:
                    checkpoint()
                # The current Etherscan and BaseScan internal export appends an unlabelled empty
                # private note even with private notes disabled.
                if fmt.trailing_empty_cell and len(fields) == header_len + 1 and fields[-1] == '':
                    fields.pop()

                if len(fields) != header_len:
                    result.reject(reader.line_num, 'The column count differs from the header.')
                    continue

                try:
                    tx_hash, block, timestamp, transfer = _parse_row(fields, fmt, address)
                    if (
                        isinstance(fmt.extra, _NftSpamIdx) and
                        (token_kind := _NFT_TYPE_MAP.get(
                            _cell(fields, fmt.extra.nft_type).lower(),
                        )) is not None
                    ):
                        if (is_spam := nft_filters.get(token_kind)) is None:
                            is_spam = nft_filters[token_kind] = make_spam_nft_transfer_filter(
                                chain_id, token_kind,
                            )
                        if is_spam({
                            'contractAddress': _cell(fields, fmt.extra.contract),
                            'tokenName': _optional_cell(fields, fmt.extra.token_name),
                            'tokenSymbol': _optional_cell(fields, fmt.extra.token_symbol),
                            'tokenValue': _optional_cell(fields, fmt.extra.quantity),
                        }):
                            raise SkippedCSVEntry
                except SkippedCSVEntry:
                    result.skipped += 1
                except DeserializationError as e:
                    result.reject(reader.line_num, str(e)[:200])
                except (ValueError, OverflowError, OSError):
                    result.reject(reader.line_num, 'Invalid row data.')
                else:
                    rows[tx_hash].append(ExplorerRow(
                        file_index=file_index,
                        line=reader.line_num,
                        kind=fmt.kind,
                        block=block,
                        timestamp=timestamp,
                        transfer=transfer,
                    ))
    except (UnicodeDecodeError, csv.Error, DeserializationError) as e:
        if header_parsed and isinstance(e, csv.Error):
            result.rows += 1
        result.errors = [
            str(e) if isinstance(e, DeserializationError) else
            'Invalid CSV. Use the original UTF-8 export.',
        ]
        result.invalid = result.rows
        result.skipped = 0
        return {}

    if (limit := fmt.base.limit) is not None and result.rows >= limit:
        result.limit = limit
    if result.rows == 0:
        result.errors.append('No rows in this export. Check the address and date range.')
    return rows
