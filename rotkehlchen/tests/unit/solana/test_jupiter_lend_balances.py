import json
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.assets.asset import SolanaToken
from rotkehlchen.chain.solana.modules.jupiter.balances import JupiterLendBalances
from rotkehlchen.chain.solana.modules.jupiter.constants import CPT_JUPITER
from rotkehlchen.chain.solana.rpc import Signature
from rotkehlchen.constants import ZERO
from rotkehlchen.constants.assets import A_SOL
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import NotSPLConformant, RemoteError
from rotkehlchen.externalapis.jupiter import JupiterPosition, JupiterPositionReserve
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.types import SolanaAddress, TimestampMS, TokenKind

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.externalapis.jupiter import Jupiter

OWNER: SolanaAddress = SolanaAddress('FPjx1P5RUwKGESWoksupbNexMiCzwsYhazoN268kpBvt')
USDC_SOLANA: SolanaAddress = SolanaAddress('EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')
JUPUSD_SOLANA: SolanaAddress = SolanaAddress('JuprjznTrTSp2UFa3ZBUFgwdAmtZCq4MQCwysN55USD')


@pytest.fixture(name='jupiter_api')
def fixture_jupiter_api(database: DBHandler) -> Jupiter:
    from rotkehlchen.externalapis.jupiter import Jupiter
    return Jupiter(database=database)


@pytest.fixture(name='jupiter_lend_balances')
def fixture_jupiter_lend_balances(
        database: DBHandler,
        solana_inquirer: SolanaInquirer,
        jupiter_api: Jupiter,
) -> JupiterLendBalances:
    return JupiterLendBalances(
        database=database,
        solana_inquirer=solana_inquirer,
        jupiter=jupiter_api,
    )


def _token(address: SolanaAddress, decimals: int) -> SolanaToken:
    return SolanaToken.initialize(
        address=address,
        token_kind=TokenKind.SPL_TOKEN,
        decimals=decimals,
    )


def _positions(reserves: Sequence[tuple[SolanaAddress, FVal, FVal]]) -> list[JupiterPosition]:
    return [JupiterPosition(
        owner=OWNER,
        reserves=[
            JupiterPositionReserve(
                token=token,
                collateral_amount=collateral,
                debt_amount=debt,
            ) for token, collateral, debt in reserves
        ],
    )]


def test_jupiter_lend_balance_addresses_are_narrowed_by_borrow_event_types(
        jupiter_lend_balances: JupiterLendBalances,
        database: DBHandler,
) -> None:
    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, SolanaEvent(
            tx_ref=Signature.default(),
            sequence_index=0,
            timestamp=TimestampMS(1000),
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_FOR_WRAPPED,
            asset=A_SOL,
            amount=FVal(1),
            location_label=OWNER,
            counterparty=CPT_JUPITER,
        ))

    with patch.object(jupiter_lend_balances.jupiter, 'get_positions') as get_positions:
        assert jupiter_lend_balances.query_balances([OWNER]) == {}
        get_positions.assert_not_called()

    with database.user_write() as cursor:
        DBHistoryEvents(database).add_history_event(cursor, SolanaEvent(
            tx_ref=Signature.default(),
            sequence_index=1,
            timestamp=TimestampMS(1000),
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            asset=A_SOL,
            amount=FVal(1),
            location_label=OWNER,
            counterparty=CPT_JUPITER,
        ))

    assert jupiter_lend_balances.addresses_with_jupiter_events([OWNER]) == [OWNER]


def test_jupiter_lend_balances_return_empty_without_jupiter_events(
        jupiter_lend_balances: JupiterLendBalances,
) -> None:
    with patch.object(jupiter_lend_balances.jupiter, 'get_positions') as get_positions:
        assert jupiter_lend_balances.query_balances([OWNER]) == {}

    get_positions.assert_not_called()


def test_jupiter_lend_balances_return_empty_without_positions(
        jupiter_lend_balances: JupiterLendBalances,
) -> None:
    with (
        patch.object(
            jupiter_lend_balances,
            'addresses_with_jupiter_events',
            return_value=[OWNER],
        ),
        patch.object(jupiter_lend_balances.jupiter, 'get_positions', return_value=[]),
    ):
        assert jupiter_lend_balances.query_balances([OWNER]) == {}


def test_jupiter_lend_balances_include_collateral_and_debt(
        jupiter_lend_balances: JupiterLendBalances,
) -> None:
    other_owner = SolanaAddress('11111111111111111111111111111111')
    usdc_token = _token(USDC_SOLANA, 6)
    jupusd_token = _token(JUPUSD_SOLANA, 6)
    main_position = {
        'ownerAddress': OWNER,
        'supply': '6004070026',
        'borrow': '0',
        'vault': {'supplyToken': {'address': JUPUSD_SOLANA, 'decimals': 6}},
    }

    def get_token(address: SolanaAddress, **kwargs) -> SolanaToken:
        if address == USDC_SOLANA:
            return usdc_token
        if address == JUPUSD_SOLANA:
            return jupusd_token
        raise NotSPLConformant('Only USDC and JupUSD are relevant for this test')

    with (
        patch.object(
            jupiter_lend_balances,
            'addresses_with_jupiter_events',
            return_value=[OWNER, other_owner],
        ),
        patch('requests.sessions.Session.send', side_effect=[
            Mock(status_code=HTTPStatus.OK, text=json.dumps([
                main_position,
                {**main_position, 'ownerAddress': None},
                {**main_position, 'vault': {'supplyToken': {'address': None, 'decimals': 6}}},
                {**main_position, 'vault': {'supplyToken': {'address': 123, 'decimals': 6}}},
            ])),
            Mock(status_code=HTTPStatus.OK, text=json.dumps([{
                'ownerAddress': OWNER,
                'supply': '0',
                'borrow': '1219809898632',
                'vault': {'borrowToken': {'address': USDC_SOLANA, 'decimals': 6}},
            }])),
            Mock(status_code=HTTPStatus.INTERNAL_SERVER_ERROR, text='market unavailable'),
            Mock(status_code=HTTPStatus.OK, text=json.dumps([{
                'ownerAddress': other_owner,
                'supply': '10000000',
                'borrow': '0',
                'vault': {'supplyToken': {'address': USDC_SOLANA, 'decimals': 6}},
            }])),
        ]) as send,
        patch(
            'rotkehlchen.chain.solana.modules.jupiter.balances.get_or_create_solana_token',
            side_effect=get_token,
        ),
        patch(
            'rotkehlchen.inquirer.Inquirer.find_main_currency_prices',
            return_value={usdc_token: FVal('1'), jupusd_token: FVal('1')},
        ),
    ):
        result = jupiter_lend_balances.query_balances([OWNER, other_owner])

    assert [request.args[0].url for request in send.call_args_list] == [
        f'https://api.jup.ag/lend/v1/borrow/positions?users={owner}&market={market}'
        for owner in (OWNER, other_owner) for market in ('main', 'ethena')
    ]
    assert result[OWNER].assets[jupusd_token][CPT_JUPITER].amount == FVal('6004.070026')
    assert result[OWNER].assets[jupusd_token][CPT_JUPITER].value == FVal('6004.070026')
    assert result[OWNER].liabilities[usdc_token][CPT_JUPITER].amount == FVal('1219809.898632')
    assert result[OWNER].liabilities[usdc_token][CPT_JUPITER].value == FVal('1219809.898632')
    assert result[other_owner].assets[usdc_token][CPT_JUPITER].amount == FVal(10)
    assert len(result[other_owner].liabilities) == 0


def test_jupiter_lend_balances_keep_amounts_without_price(
        jupiter_lend_balances: JupiterLendBalances,
) -> None:
    usdc_token = _token(USDC_SOLANA, 6)

    with (
        patch.object(
            jupiter_lend_balances,
            'addresses_with_jupiter_events',
            return_value=[OWNER],
        ),
        patch.object(jupiter_lend_balances.jupiter, 'get_positions', side_effect=[
            _positions([(USDC_SOLANA, FVal('500'), ZERO)]),
            RemoteError('ethena unavailable', cause=FailureCause.NETWORK),
        ]),
        patch(
            'rotkehlchen.chain.solana.modules.jupiter.balances.get_or_create_solana_token',
            return_value=usdc_token,
        ),
        patch('rotkehlchen.inquirer.Inquirer.find_main_currency_prices', return_value={}),
    ):
        result = jupiter_lend_balances.query_balances([OWNER])

    assert result[OWNER].assets[usdc_token][CPT_JUPITER].amount == FVal('500')
    assert result[OWNER].assets[usdc_token][CPT_JUPITER].value == ZERO
