import logging
from http import HTTPStatus
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any, Final, NamedTuple

import requests

from rotkehlchen.assets.utils import token_normalized_value_decimals
from rotkehlchen.constants import ZERO
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError, cause_for_status
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.externalapis.interface import ExternalServiceWithApiKey
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import (
    deserialize_int_from_str,
    deserialize_solana_address,
)
from rotkehlchen.types import ExternalService
from rotkehlchen.utils.serialization import jsonloads_list

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.fval import FVal
    from rotkehlchen.types import SolanaAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

JUPITER_API_URL: Final = 'https://api.jup.ag'
JUPITER_BORROW_POSITIONS_ENDPOINT: Final = '/lend/v1/borrow/positions'
JUPITER_BORROW_MARKETS: Final = ('main', 'ethena')


class JupiterPositionReserve(NamedTuple):
    token: SolanaAddress
    collateral_amount: FVal
    debt_amount: FVal


class JupiterPosition(NamedTuple):
    owner: SolanaAddress
    reserves: list[JupiterPositionReserve]


class Jupiter(ExternalServiceWithApiKey):

    def __init__(self, database: DBHandler) -> None:
        super().__init__(database=database, service_name=ExternalService.JUPITER)

    def get_positions(
            self,
            owner: SolanaAddress,
            market: str,
    ) -> list[JupiterPosition]:
        """Query Jupiter Lend borrow positions for the given owner and market.
        May raise RemoteError if there was a problem with the remote query.
        """
        headers = {}
        if (api_key := self._get_api_key()) is not None:
            headers['x-api-key'] = api_key

        try:
            response = requests.get(
                url=f'{JUPITER_API_URL}{JUPITER_BORROW_POSITIONS_ENDPOINT}',
                params={'users': owner, 'market': market},
                headers=headers,
                timeout=CachedSettings().get_timeout_tuple(),
            )
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Jupiter API request failed due to {e!s}',
                cause=FailureCause.NETWORK,
            ) from e

        if response.status_code == HTTPStatus.UNAUTHORIZED:
            raise RemoteError(
                'Jupiter API request failed with 401 Unauthorized',
                cause=FailureCause.AUTH,
            )

        if response.status_code != HTTPStatus.OK:
            raise RemoteError(
                f'Jupiter API request {response.url} failed with HTTP status code '
                f'{response.status_code} and text {response.text}',
                cause=cause_for_status(response.status_code),
            )

        try:
            raw_data = jsonloads_list(response.text)
        except JSONDecodeError as e:
            raise RemoteError(
                f'Jupiter API request {response.url} returned invalid JSON response: '
                f'{response.text}',
                cause=FailureCause.BAD_DATA,
            ) from e

        return [
            position for position in self._deserialize_positions(raw_data=raw_data)
            if position.owner == owner
        ]

    @staticmethod
    def _deserialize_positions(raw_data: list[dict[str, Any]]) -> list[JupiterPosition]:
        positions: list[JupiterPosition] = []
        for raw_position in raw_data:
            try:
                if not isinstance(raw_owner := raw_position['ownerAddress'], str):
                    raise DeserializationError('Invalid Jupiter position owner address')

                owner = deserialize_solana_address(raw_owner)
                vault = raw_position['vault']
                reserves: list[JupiterPositionReserve] = []
                # The API's borrow amount is already adjusted for dust and accrued interest.
                for amount_key, token_key in (
                    ('supply', 'supplyToken'),
                    ('borrow', 'borrowToken'),
                ):
                    if (amount := deserialize_int_from_str(raw_position[amount_key], 'Jupiter position amount')) == 0:  # noqa: E501
                        continue

                    raw_token = vault[token_key]
                    if (
                        amount < 0 or
                        not isinstance(decimals := raw_token['decimals'], int) or
                        not 0 <= decimals <= 255
                    ):
                        raise DeserializationError('Invalid Jupiter position amount or token decimals')  # noqa: E501

                    if not isinstance(raw_address := raw_token['address'], str):
                        raise DeserializationError('Invalid Jupiter position token address')

                    token = deserialize_solana_address(raw_address)
                    value = token_normalized_value_decimals(amount, decimals)
                    reserves.append(JupiterPositionReserve(
                        token=token,
                        collateral_amount=value if amount_key == 'supply' else ZERO,
                        debt_amount=value if amount_key == 'borrow' else ZERO,
                    ))

                if reserves:
                    positions.append(JupiterPosition(owner=owner, reserves=reserves))
            except (DeserializationError, KeyError, TypeError, ValueError) as e:
                log.error('Failed to deserialize Jupiter position due to %s. Skipping. Raw data: %s', e, raw_position)  # noqa: E501

        return positions
