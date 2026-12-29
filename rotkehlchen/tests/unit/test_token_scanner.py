from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from eth_abi import encode
from web3.exceptions import InvalidAddress

from rotkehlchen.chain.evm.constants import ZERO_ADDRESS
from rotkehlchen.chain.evm.token_scanner import decode_tokens_balance, encode_tokens_balance
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import NoContractCode, RemoteError
from rotkehlchen.tests.utils.factories import make_evm_address

if TYPE_CHECKING:
    from rotkehlchen.chain.ethereum.node_inquirer import EthereumInquirer


@pytest.mark.parametrize('size', [0, 1, 460, 920])
def test_scanner_calldata(ethereum_inquirer: EthereumInquirer, size: int) -> None:
    owner = make_evm_address()
    tokens = [make_evm_address() for _ in range(size)]
    expected = ethereum_inquirer.contract_scan.encode('tokens_balance', [owner, tokens])
    assert '0x' + encode_tokens_balance(owner, tokens).hex() == expected


def test_scanner_checksum() -> None:
    address = make_evm_address()
    encode_tokens_balance(address, [address])
    invalid = '0x' + 'ab' * 20
    with pytest.raises(InvalidAddress):
        encode_tokens_balance(invalid, [address])  # type: ignore[arg-type]
    with pytest.raises(InvalidAddress):
        encode_tokens_balance(address, [invalid])  # type: ignore[list-item]


@pytest.mark.parametrize('data', [
    b'', b'bad', bytes(96), b'\xff' * 96, '0x' + 'zz' * 96, 'bad',
    '0x ' + encode(['uint256[]'], [[1]]).hex(),
    encode(['uint256[]'], [[]]),
    encode(['uint256[]'], [[0, 1]]),
    encode(['uint256[]'], [[]]) + bytes(32),
    encode(['uint256[]'], [[1]]) + bytes(32),
])
def test_scanner_rejects_malformed_balances(data: bytes | str) -> None:
    with pytest.raises(RemoteError, match='Invalid tokens_balance response') as exc:
        decode_tokens_balance(data, count=1)
    assert exc.value.cause == FailureCause.BAD_DATA


def test_scanner_block_and_indexer(ethereum_inquirer: EthereumInquirer) -> None:
    scanner = ethereum_inquirer.contract_scan
    arguments = [make_evm_address(), [make_evm_address(), ZERO_ADDRESS]]
    expected = scanner.encode('tokens_balance', arguments)
    balances = (0, 2**256 - 1)
    output = encode(['uint256[]'], [balances])
    web3 = MagicMock()
    web3.eth.call.return_value = output
    indexer = MagicMock()
    indexer.eth_call.return_value = '0x' + output.hex()

    def query(rpc: MagicMock | None) -> tuple[int, ...] | list[int]:
        return ethereum_inquirer._call_contract(
            web3=rpc,
            contract_address=scanner.address,
            abi=scanner.abi,
            method_name='tokens_balance',
            arguments=arguments,
            block_identifier=123,
        )

    assert query(web3) == list(balances)
    web3.eth.call.assert_called_once_with(
        {'to': scanner.address, 'data': bytes.fromhex(expected[2:])},
        block_identifier=123,
    )
    with patch.object(ethereum_inquirer, '_try_indexers', side_effect=lambda func: func(indexer)):
        assert query(None) == balances
    indexer.eth_call.assert_called_once_with(
        chain_id=ethereum_inquirer.chain_id,
        to_address=scanner.address,
        input_data=expected,
        block_identifier=123,
    )
    web3.eth.call.return_value = web3.eth.get_code.return_value = b''
    with pytest.raises(NoContractCode):
        query(web3)
