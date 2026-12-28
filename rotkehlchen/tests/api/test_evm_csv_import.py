from dataclasses import replace
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_sync_response_with_result,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.types import Timestamp

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.types import ChecksumEvmAddress


@pytest.mark.parametrize('async_query', [True, False])
@pytest.mark.parametrize('have_decoders', [True])
def test_evm_csv_upload(
        rotkehlchen_api_server: APIServer,
        ethereum_accounts: list[ChecksumEvmAddress],
        async_query: bool,
) -> None:
    address = ethereum_accounts[0]
    tx = replace(
        make_ethereum_transaction(make_evm_tx_hash(), Timestamp(1740060599)),
        from_address=address, to_address=make_evm_address(), block_number=123,
    )
    receipt = {
        'transactionHash': str(tx.tx_hash), 'status': 1, 'contractAddress': None, 'logs': [],
    }
    normal = (
        'Transaction Hash,Blockno,UnixTimestamp,From,To,ContractAddress,Value_IN(ETH),'
        'Value_OUT(ETH),CurrentValue @ $2456/Eth,Status,ErrCode,Method\n'
        f'{tx.tx_hash},123,1740060599,{address},{tx.to_address},,0,1,1,,,Transfer\n'
    )
    internal = (
        'TxHash,Index,BlockNumber,TxIndex,UnixTimestamp,FromAddress,ToAddress,ContractAddress,'
        'Type,CallType,Gas,GasUsed,Value,Input,Output,ErrCode,Fee\n'
        f'{tx.tx_hash},6,123,42,2025-02-20 14:09:59.000000Z,{tx.to_address},{address},,'
        'call,call,2300,0,18183899416657803,0x,,,0\n'
    )
    manager = rotkehlchen_api_server.rest_api.rotkehlchen.chains_aggregator.ethereum
    with patch.object(manager.node_inquirer, 'get_transactions_by_hash', return_value=[(tx, receipt)]) as fetch:  # noqa: E501
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'evmtransactionsimportresource'),
            data={'evm_chain': 'ethereum', 'address': address.lower(), 'async_query': async_query},
            files=[
                ('files', ('part1.csv', normal)),
                ('files', ('part2.csv', internal)),
                ('files', ('part3.csv', 'not an export')),
            ],
        )
        result = assert_proper_sync_response_with_result(response)
        if async_query:
            result = wait_for_async_task(rotkehlchen_api_server, result['task_id'])['result']

    fetch.assert_called_once_with(tx_hashes=[tx.tx_hash])
    assert result['unique_hashes'] == result['fetched'] == 1
    assert result['failed_hashes'] == result['protected_hashes'] == []
    assert [(x['explorer'], x['kind'], x['imported']) for x in result['files']] == [
        ('etherscan', 'transactions', 1), ('blockscout', 'internal', 1), ('', '', 0),
    ]
    assert 'Unrecognized columns' in result['files'][2]['errors'][0]


@pytest.mark.parametrize('number_of_eth_accounts', [0])
def test_evm_csv_upload_validation(rotkehlchen_api_server: APIServer) -> None:
    url = api_url_for(rotkehlchen_api_server, 'evmtransactionsimportresource')
    data = {'evm_chain': 'ethereum', 'address': make_evm_address()}
    file = {'files': ('export.csv', 'unrelated')}
    for payload, uploads, error in (
        (data, file, 'not tracked'),
        (data | {'evm_chain': 'avalanche'}, file, 'evm_chain'),
        (data | {'address': 'abc'}, file, 'address'),
        (data, {'files': ('export.txt', 'x')}, '.csv'),
        (data | {'files': 'not-an-upload.csv'}, {}, 'files'),
    ):
        assert_error_response(
            response=(response := requests.post(url, data=payload, files=uploads)),
            contained_in_msg=error,
            status_code=HTTPStatus.BAD_REQUEST,
        )
        assert data['address'] not in response.json()['message']
