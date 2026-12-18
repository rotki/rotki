import json
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest
import requests

from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.externalapis.jupiter import Jupiter, JupiterPosition, JupiterPositionReserve
from rotkehlchen.fval import FVal
from rotkehlchen.types import SolanaAddress

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler

OWNER: SolanaAddress = SolanaAddress('FPjx1P5RUwKGESWoksupbNexMiCzwsYhazoN268kpBvt')
USDC_SOLANA: SolanaAddress = SolanaAddress('EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')
JUPUSD_SOLANA: SolanaAddress = SolanaAddress('JuprjznTrTSp2UFa3ZBUFgwdAmtZCq4MQCwysN55USD')


@pytest.fixture(name='jupiter_api')
def fixture_jupiter_api(database: DBHandler) -> Jupiter:
    return Jupiter(database=database)


def test_jupiter_deserializes_borrowlend_positions(jupiter_api: Jupiter) -> None:
    positions = jupiter_api._deserialize_positions(raw_data=[{
        'ownerAddress': OWNER,
        'supply': '10000000',
        'borrow': '5000000',
        'dustBorrow': '1000',
        'vault': {
            'supplyToken': {'address': JUPUSD_SOLANA, 'decimals': 6},
            'borrowToken': {'address': USDC_SOLANA, 'decimals': 6},
        },
    }])

    assert positions == [jupiter_position := positions[0]]
    assert jupiter_position.owner == OWNER
    assert jupiter_position.reserves[0].token == JUPUSD_SOLANA
    assert jupiter_position.reserves[0].collateral_amount == FVal(10)
    assert jupiter_position.reserves[0].debt_amount == FVal(0)
    assert jupiter_position.reserves[1].token == USDC_SOLANA
    assert jupiter_position.reserves[1].collateral_amount == FVal(0)
    assert jupiter_position.reserves[1].debt_amount == FVal(5)


def test_jupiter_skips_malformed_positions(jupiter_api: Jupiter) -> None:
    assert jupiter_api._deserialize_positions(raw_data=[
        {'missing_type': True},
        {'ownerAddress': OWNER, 'supply': '0', 'borrow': '0', 'vault': {}},
    ]) == []


@pytest.mark.vcr(filter_headers=['x-api-key'])
def test_jupiter_borrow_positions_queries_api(jupiter_api: Jupiter) -> None:
    positions = jupiter_api.get_positions(owners=[OWNER], market='main')
    assert positions == [
        JupiterPosition(owner=OWNER, reserves=[
            JupiterPositionReserve(
                token=SolanaAddress('5oVNBeEEQvYi1cX3ir8Dx5n1P7pdxydbGF2X4TxVusJm'),
                collateral_amount=FVal('356.097919423'),
                debt_amount=FVal(0),
            ),
            JupiterPositionReserve(
                token=SolanaAddress('So11111111111111111111111111111111111111112'),
                collateral_amount=FVal(0),
                debt_amount=FVal('488.282807434'),
            ),
        ]),
        JupiterPosition(owner=OWNER, reserves=[
            JupiterPositionReserve(
                token=SolanaAddress('AvZZF1YaZDziPY2RCK4oJrRVrbN3mTD9NL24hPeaZeUj'),
                collateral_amount=FVal('95879.755830'),
                debt_amount=FVal(0),
            ),
            JupiterPositionReserve(
                token=JUPUSD_SOLANA,
                collateral_amount=FVal(0),
                debt_amount=FVal('103203.197943'),
            ),
        ]),
    ]
    assert jupiter_api.get_positions(owners=[OWNER], market='ethena') == []


def test_jupiter_get_positions_batches_owners_without_warning(jupiter_api: Jupiter) -> None:
    other_owner = SolanaAddress('11111111111111111111111111111111')
    positions_data = [{
        'ownerAddress': owner,
        'supply': '5000000',
        'borrow': '0',
        'vault': {'supplyToken': {'address': USDC_SOLANA, 'decimals': 6}},
    } for owner in (OWNER, other_owner, JUPUSD_SOLANA)]
    with (
        patch('requests.get', return_value=Mock(
            status_code=HTTPStatus.OK,
            text=json.dumps(positions_data),
        )) as get,
        patch.object(jupiter_api.db.msg_aggregator, 'add_missing_key_message') as warn,
    ):
        positions = jupiter_api.get_positions(owners=[OWNER, other_owner], market='ethena')

    get.assert_called_once()
    assert get.call_args.kwargs['params'] == {
        'users': f'{OWNER},{other_owner}',
        'market': 'ethena',
    }
    assert get.call_args.kwargs['headers'] == {}
    warn.assert_not_called()
    assert [position.owner for position in positions] == [OWNER, other_owner]


def test_jupiter_get_positions_handles_unauthorized(jupiter_api: Jupiter) -> None:
    response = Mock(status_code=HTTPStatus.UNAUTHORIZED, text='Unauthorized')

    with (
        patch.object(jupiter_api, '_get_api_key', return_value='invalid_key'),
        patch('requests.get', return_value=response),
        pytest.raises(RemoteError, match='401 Unauthorized'),
    ):
        jupiter_api.get_positions(owners=[OWNER], market='main')


def test_jupiter_get_positions_handles_server_error(jupiter_api: Jupiter) -> None:
    response = Mock(status_code=HTTPStatus.INTERNAL_SERVER_ERROR, text='Internal server error')

    with (
        patch.object(jupiter_api, '_get_api_key', return_value='test_key'),
        patch('requests.get', return_value=response),
        pytest.raises(RemoteError, match='500'),
    ):
        jupiter_api.get_positions(owners=[OWNER], market='main')


def test_jupiter_get_positions_handles_network_error(jupiter_api: Jupiter) -> None:
    with (
        patch.object(jupiter_api, '_get_api_key', return_value='test_key'),
        patch('requests.get', side_effect=requests.exceptions.ConnectionError('no route')),
        pytest.raises(RemoteError, match='no route'),
    ):
        jupiter_api.get_positions(owners=[OWNER], market='main')
