import logging
from decimal import DecimalException
from typing import TYPE_CHECKING

from rotkehlchen.assets.utils import get_or_create_evm_token, token_normalized_value_decimals
from rotkehlchen.chain.evm.decoding.balancer.constants import (
    BALANCER_POOL_ABI,
    BALANCER_V1_POOL_ABI,
    BALANCER_V2_VAULT_ABI,
    BALANCER_V3_VAULT_ABI,
    CPT_BALANCER_V1,
    CPT_BALANCER_V2,
    CPT_BEETS_V2,
    ERC4626_CONVERT_ABI,
)
from rotkehlchen.chain.evm.decoding.balancer.v2.constants import VAULT_ADDRESS as V2_VAULT_ADDRESS
from rotkehlchen.chain.evm.decoding.balancer.v3.constants import VAULT_ADDRESS as V3_VAULT_ADDRESS
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.errors.misc import NotERC20Conformant, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import Price

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset, EvmToken
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer
    from rotkehlchen.fval import FVal
    from rotkehlchen.inquirer import Inquirer
    from rotkehlchen.types import ChecksumEvmAddress

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


def _query_pool_balances(
        pool_token: EvmToken,
        evm_inquirer: EvmNodeInquirer,
) -> tuple[list[ChecksumEvmAddress], list[int], int]:
    """Query the tokens a Balancer pool holds, their raw balances and the circulating
    supply of the pool token, all from the chain. Tokens the pool holds none of are
    left out, since they add nothing to its value.

    The Balancer API that used to provide pool liquidity went away with the protocol's
    wind-down, so everything here comes from the pool or vault contracts.

    May raise:
    - RemoteError
    """
    if pool_token.protocol == CPT_BALANCER_V1:  # v1 and CoW AMM pools hold their own tokens
        tokens = evm_inquirer.call_contract(
            contract_address=pool_token.evm_address,
            abi=BALANCER_V1_POOL_ABI,
            method_name='getCurrentTokens',
        )
        balances = [evm_inquirer.call_contract(
            contract_address=pool_token.evm_address,
            abi=BALANCER_V1_POOL_ABI,
            method_name='getBalance',
            arguments=[token],
        ) for token in tokens]
    elif pool_token.protocol in (CPT_BALANCER_V2, CPT_BEETS_V2):
        pool_id = evm_inquirer.call_contract(
            contract_address=pool_token.evm_address,
            abi=BALANCER_POOL_ABI,
            method_name='getPoolId',
        )
        tokens, balances, _ = evm_inquirer.call_contract(
            contract_address=V2_VAULT_ADDRESS,
            abi=BALANCER_V2_VAULT_ABI,
            method_name='getPoolTokens',
            arguments=[pool_id],
        )
    else:  # v3
        tokens, _, balances, _ = evm_inquirer.call_contract(
            contract_address=V3_VAULT_ADDRESS,
            abi=BALANCER_V3_VAULT_ABI,
            method_name='getPoolTokenInfo',
            arguments=[pool_token.evm_address],
        )

    total_supply = evm_inquirer.call_contract(
        contract_address=pool_token.evm_address,
        abi=evm_inquirer.contracts.erc20_abi,
        method_name='totalSupply',
    )
    pool_tokens, pool_balances = [], []
    for token, balance in zip(tokens, balances, strict=True):
        if token == pool_token.evm_address:
            # Composable stable pools list their own pre-minted BPT among the pool tokens.
            # That BPT sits in the vault and is not part of the circulating supply.
            total_supply -= balance
        elif balance > 0:
            pool_tokens.append(token)
            pool_balances.append(balance)

    return pool_tokens, pool_balances, total_supply


def _query_erc4626_underlying(
        token: EvmToken,
        raw_amount: int,
        evm_inquirer: EvmNodeInquirer,
) -> tuple[EvmToken, FVal] | None:
    """Pool tokens are often ERC4626 wrappers (like Aave static aTokens) that no price
    oracle knows. Return their underlying token and the underlying amount that
    `raw_amount` shares are worth, or None if the token is not an ERC4626 vault."""
    try:
        underlying_address = evm_inquirer.call_contract(
            contract_address=token.evm_address,
            abi=ERC4626_CONVERT_ABI,
            method_name='asset',
        )
        underlying_amount = evm_inquirer.call_contract(
            contract_address=token.evm_address,
            abi=ERC4626_CONVERT_ABI,
            method_name='convertToAssets',
            arguments=[raw_amount],
        )
        underlying = get_or_create_evm_token(
            userdb=evm_inquirer.database,
            evm_address=underlying_address,
            chain_id=token.chain_id,
            evm_inquirer=evm_inquirer,
        )
    except (RemoteError, DeserializationError, NotERC20Conformant, ValueError):
        return None  # not an ERC4626 vault

    if underlying_amount != 0 and underlying.decimals is None:
        log.error('Could not normalize ERC4626 underlying amount for %s: missing decimals', underlying.identifier)  # noqa: E501
        return None

    return underlying, token_normalized_value_decimals(
        token_amount=underlying_amount,
        token_decimals=underlying.decimals,
    )


def get_balancer_pool_price(
        pool_token: EvmToken,
        evm_inquirer: EvmNodeInquirer,
        inquirer: Inquirer,
) -> Price:
    """Get the USD price of a Balancer pool token by valuing the tokens the pool
    holds on-chain and dividing by the circulating supply of the pool token.

    Returns ZERO_PRICE if the pool can't be queried, a component has no price, or
    decimals needed to normalize balances or supply are missing.
    """
    if pool_token.decimals is None:
        log.error('Could not normalize Balancer pool supply for %s: missing decimals', pool_token.identifier)  # noqa: E501
        return ZERO_PRICE

    try:
        token_addresses, balances, total_supply = _query_pool_balances(
            pool_token=pool_token,
            evm_inquirer=evm_inquirer,
        )
        if total_supply <= 0 or len(token_addresses) == 0:
            return ZERO_PRICE  # empty pool, as can happen for CoW AMM pools nobody funded

        tokens = [get_or_create_evm_token(
            userdb=evm_inquirer.database,
            evm_address=address,
            chain_id=pool_token.chain_id,
            evm_inquirer=evm_inquirer,
        ) for address in token_addresses]
    except (RemoteError, DeserializationError, NotERC20Conformant, ValueError) as e:
        log.error(
            'Failed to query balancer pool balances',
            pool=pool_token.evm_address,
            chain=evm_inquirer.chain_name,
            error=str(e),
        )
        return ZERO_PRICE

    amounts: list[tuple[Asset, FVal]] = []
    prices = inquirer.find_usd_prices(tokens)  # type: ignore[arg-type]  # EvmToken is an Asset
    for token, raw_balance in zip(tokens, balances, strict=True):
        if prices.get(token, ZERO_PRICE) == ZERO_PRICE and (
            underlying := _query_erc4626_underlying(
                token=token,
                raw_amount=raw_balance,
                evm_inquirer=evm_inquirer,
            )
        ) is not None:
            amounts.append(underlying)
        else:  # an unpriced token stays in, so the check below reports it
            if token.decimals is None:
                log.error('Could not normalize Balancer component balance for %s: missing decimals', token.identifier)  # noqa: E501
                return ZERO_PRICE

            amounts.append((token, token_normalized_value_decimals(
                token_amount=raw_balance,
                token_decimals=token.decimals,
            )))

    if len(missing := [asset for asset, _ in amounts if asset not in prices]) != 0:
        prices |= inquirer.find_usd_prices(missing)

    pool_value = ZERO
    for asset, amount in amounts:
        if (price := prices.get(asset, ZERO_PRICE)) == ZERO_PRICE:
            log.error(
                'Could not price a balancer pool token since one of its tokens has no price',
                pool=pool_token.evm_address,
                chain=evm_inquirer.chain_name,
                token=asset.identifier,
            )
            return ZERO_PRICE

        pool_value += amount * price

    try:
        return Price(pool_value / token_normalized_value_decimals(
            token_amount=total_supply,
            token_decimals=pool_token.decimals,
        ))
    except DecimalException:
        return ZERO_PRICE
