import logging
from collections import defaultdict
from contextlib import suppress
from typing import TYPE_CHECKING, Final, NamedTuple

from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector, to_checksum_address

from rotkehlchen.chain.evm.contracts import EvmContract
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import A_ETH, A_ETH_POL, A_USD
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.errors.asset import UnknownAsset, WrongAssetType
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.defi import DefiPoolError
from rotkehlchen.errors.misc import (
    BlockchainQueryError,
    ContractReverted,
    NoContractCode,
    RemoteError,
)
from rotkehlchen.errors.price import NoPriceForGivenTimestamp, PriceQueryUnsupportedAsset
from rotkehlchen.fval import FVal
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.interfaces import HistoricalPriceOracleInterface
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import ChainID, ChecksumEvmAddress, Price, Timestamp, TokenKind
from rotkehlchen.utils.misc import ts_now

from .constants import (
    CHAIN_PRIMARY_USDC,
    CHAIN_USD_HUBS,
    POOL_PROBE_ABI,
    POOL_PROBE_ADDRESS,
    POOL_PROBE_DEPLOYED_BLOCKS,
    POOL_PROBE_KIND_V2,
    POOL_PROBE_KIND_V3,
    POOL_PROBE_MAX_POOL_REFS,
    POOL_PROBE_SENTINEL_DECIMALS,
    POOL_PROBE_TOKEN_CHUNK_SIZE,
    POOL_PROBE_V3_FEES,
    SINGLE_SIDE_USD_POOL_LIMIT,
    UNISWAP_ASSET_TO_EVM_ASSET,
    UNISWAP_ETH_ASSETS,
    UNISWAP_FACTORY_ADDRESSES,
    UNISWAP_ROUTING_ASSETS,
    UNISWAP_SUPPORTED_CHAINS,
)

if TYPE_CHECKING:
    from web3.types import BlockIdentifier

    from rotkehlchen.assets.asset import Asset, AssetWithOracles, EvmToken
    from rotkehlchen.chain.evm.node_inquirer import EvmNodeInquirer

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

POOL_REF_CACHE_TTL: Final = 3600  # 1 hour

SEL_GET_PAIR: Final = function_signature_to_4byte_selector('getPair(address,address)')
SEL_GET_RESERVES: Final = function_signature_to_4byte_selector('getReserves()')
SEL_GET_POOL: Final = function_signature_to_4byte_selector('getPool(address,address,uint24)')
SEL_SLOT0: Final = function_signature_to_4byte_selector('slot0()')
SEL_LIQUIDITY: Final = function_signature_to_4byte_selector('liquidity()')
SEL_BALANCE_OF: Final = function_signature_to_4byte_selector('balanceOf(address)')
SEL_DECIMALS: Final = function_signature_to_4byte_selector('decimals()')

SourceTuple = tuple[int, ChecksumEvmAddress, bytes, bool, bytes, list[int]]
PoolRefTuple = tuple[int, ChecksumEvmAddress, ChecksumEvmAddress, bytes, int]


class CachedPoolEntry(NamedTuple):
    """A discovered pool and token decimals cached for warm `read_pools()` refreshes."""

    kind: int
    pool: ChecksumEvmAddress
    hub: ChecksumEvmAddress
    state_selector: bytes
    token_decimals: int
    hub_decimals: int
    inverted: bool


class _RawHit(NamedTuple):
    token_addr: ChecksumEvmAddress
    hub_addr: ChecksumEvmAddress
    kind: int
    pool: ChecksumEvmAddress
    w0: int
    w1: int
    hub_balance: int
    state_selector: bytes
    dec_token: int
    dec_hub: int
    inverted: bool = False


def _asset_address(asset: Asset) -> ChecksumEvmAddress:
    return string_to_evm_address(asset.identifier.split(':')[-1])


def _scale_decimals(value: FVal, dec_diff: int) -> FVal:
    if dec_diff == 0:
        return value
    if dec_diff > 0:
        return value * FVal(10 ** dec_diff)
    return value / FVal(10 ** (-dec_diff))


def _compute_spot_price(
        kind: int,
        w0: int,
        w1: int,
        dec_token: int,
        dec_hub: int,
        token_addr: ChecksumEvmAddress,
        hub_addr: ChecksumEvmAddress,
) -> FVal:
    """Compute human-unit spot price of 1 `token_addr` in `hub_addr` units."""
    if w0 == 0 or w1 == 0:
        return ZERO

    token_is_0 = int(token_addr, 16) < int(hub_addr, 16)
    if kind == POOL_PROBE_KIND_V2:
        r_token, r_hub = (w0, w1) if token_is_0 else (w1, w0)
        return _scale_decimals(FVal(r_hub) / FVal(r_token), dec_token - dec_hub)

    sqrt_sq = FVal(w0 * w0)
    q192 = FVal(1 << 192)
    raw_ratio = (sqrt_sq / q192) if token_is_0 else (q192 / sqrt_sq)
    return _scale_decimals(raw_ratio, dec_token - dec_hub)


def _compute_depth_usd(
        kind: int,
        w0: int,
        w1: int,
        hub_balance: int,
        dec_token: int,
        dec_hub: int,
        token_addr: ChecksumEvmAddress,
        hub_addr: ChecksumEvmAddress,
        anchor_usd: FVal,
        target_usd: FVal | None = None,
        inverted: bool = False,
) -> FVal:
    """Compute single-side USD depth of a pool hit."""
    token_is_0 = int(token_addr, 16) < int(hub_addr, 16)
    if not inverted:
        if kind == POOL_PROBE_KIND_V2:
            hub_raw = w1 if token_is_0 else w0
        else:
            hub_raw = hub_balance
        return (FVal(hub_raw) / FVal(10 ** dec_hub)) * anchor_usd

    if kind == POOL_PROBE_KIND_V2:
        anchor_raw = w0 if token_is_0 else w1
        return (FVal(anchor_raw) / FVal(10 ** dec_token)) * anchor_usd

    if target_usd is None:
        return ZERO
    return (FVal(hub_balance) / FVal(10 ** dec_hub)) * target_usd


def _sources_for_chain(chain_id: ChainID) -> list[SourceTuple]:
    return [
        (
            POOL_PROBE_KIND_V2,
            UNISWAP_FACTORY_ADDRESSES[2][chain_id],
            SEL_GET_PAIR,
            False,
            SEL_GET_RESERVES,
            [],
        ),
        (
            POOL_PROBE_KIND_V3,
            UNISWAP_FACTORY_ADDRESSES[3][chain_id],
            SEL_GET_POOL,
            True,
            SEL_SLOT0,
            list(POOL_PROBE_V3_FEES),
        ),
    ]


def _resolve_chain_hubs(
        chain_id: ChainID,
) -> tuple[list[ChecksumEvmAddress], set[ChecksumEvmAddress], list[ChecksumEvmAddress], dict[ChecksumEvmAddress, int]]:  # noqa: E501
    """Return `(hubs, usd_hubs, non_usd_hubs, known_decimals)` for a supported chain."""
    hub_assets = [CHAIN_PRIMARY_USDC[chain_id], *UNISWAP_ROUTING_ASSETS[chain_id]]
    hub_addrs: list[ChecksumEvmAddress] = []
    known_decimals: dict[ChecksumEvmAddress, int] = {}
    for asset in hub_assets:
        mapped = UNISWAP_ASSET_TO_EVM_ASSET.get(asset, asset)
        addr = _asset_address(mapped)
        if addr not in hub_addrs:
            hub_addrs.append(addr)
        with suppress(UnknownAsset, WrongAssetType):
            token = mapped.resolve_to_evm_token()
            if token.decimals is not None:
                known_decimals[addr] = token.decimals

    usd_hub_addrs = {_asset_address(asset) for asset in CHAIN_USD_HUBS[chain_id]}
    non_usd_hub_addrs = [addr for addr in hub_addrs if addr not in usd_hub_addrs]
    return hub_addrs, usd_hub_addrs, non_usd_hub_addrs, known_decimals


def _pool_probe_contract(chain_id: ChainID, evm_inquirer: EvmNodeInquirer) -> EvmContract:
    if (contract := evm_inquirer.contracts.contract_by_address(POOL_PROBE_ADDRESS)) is not None:
        return contract
    return EvmContract(
        address=POOL_PROBE_ADDRESS,
        abi=POOL_PROBE_ABI,
        deployed_block=POOL_PROBE_DEPLOYED_BLOCKS[chain_id],
    )


def _decode_pool_address(success: bool, data: bytes) -> ChecksumEvmAddress | None:
    if not success or len(data) < 32:
        return None
    word = int.from_bytes(data[:32], 'big')
    if word == 0 or word >= (1 << 160):
        return None
    return to_checksum_address(data[12:32])


def _decode_uint_word(success: bool, data: bytes) -> int | None:
    if not success or len(data) < 32:
        return None
    return int.from_bytes(data[:32], 'big')


def _resolve_prices_from_hits(
        hits: list[_RawHit],
        target_addrs: list[ChecksumEvmAddress],
        usd_hub_addrs: set[ChecksumEvmAddress],
        non_usd_hub_addrs: list[ChecksumEvmAddress],
) -> tuple[dict[ChecksumEvmAddress, FVal], dict[tuple[ChecksumEvmAddress, ChecksumEvmAddress], CachedPoolEntry]]:  # noqa: E501
    """Resolve hub USD prices first, then select the deepest pool per target token."""
    hub_usd: dict[ChecksumEvmAddress, FVal] = dict.fromkeys(usd_hub_addrs, ONE)
    best_hub_entries: dict[tuple[ChecksumEvmAddress, ChecksumEvmAddress], CachedPoolEntry] = {}

    def evaluate_hit(
            target_addr: ChecksumEvmAddress,
            hit: _RawHit,
    ) -> tuple[FVal, FVal, ChecksumEvmAddress, bool] | None:
        if not hit.inverted and hit.token_addr == target_addr and hit.hub_addr in hub_usd:
            anchor_addr = hit.hub_addr
            anchor_usd = hub_usd[anchor_addr]
            spot = _compute_spot_price(
                kind=hit.kind,
                w0=hit.w0,
                w1=hit.w1,
                dec_token=hit.dec_token,
                dec_hub=hit.dec_hub,
                token_addr=hit.token_addr,
                hub_addr=hit.hub_addr,
            )
            if spot <= ZERO:
                return None
            price_usd = spot * anchor_usd
            depth_usd = _compute_depth_usd(
                kind=hit.kind,
                w0=hit.w0,
                w1=hit.w1,
                hub_balance=hit.hub_balance,
                dec_token=hit.dec_token,
                dec_hub=hit.dec_hub,
                token_addr=hit.token_addr,
                hub_addr=hit.hub_addr,
                anchor_usd=anchor_usd,
                inverted=False,
            )
            return price_usd, depth_usd, anchor_addr, False

        if hit.hub_addr == target_addr and hit.token_addr in hub_usd:
            anchor_addr = hit.token_addr
            anchor_usd = hub_usd[anchor_addr]
            spot = _compute_spot_price(
                kind=hit.kind,
                w0=hit.w0,
                w1=hit.w1,
                dec_token=hit.dec_token,
                dec_hub=hit.dec_hub,
                token_addr=hit.token_addr,
                hub_addr=hit.hub_addr,
            )
            if spot <= ZERO:
                return None
            price_usd = anchor_usd / spot
            depth_usd = _compute_depth_usd(
                kind=hit.kind,
                w0=hit.w0,
                w1=hit.w1,
                hub_balance=hit.hub_balance,
                dec_token=hit.dec_token,
                dec_hub=hit.dec_hub,
                token_addr=hit.token_addr,
                hub_addr=hit.hub_addr,
                anchor_usd=anchor_usd,
                target_usd=price_usd,
                inverted=True,
            )
            return price_usd, depth_usd, anchor_addr, True

        return None

    for _ in range(len(non_usd_hub_addrs)):
        progressed = False
        for non_usd_hub in non_usd_hub_addrs:
            if non_usd_hub in hub_usd:
                continue
            best_depth = ZERO
            best_price: FVal | None = None
            per_hub_best: dict[ChecksumEvmAddress, tuple[FVal, CachedPoolEntry]] = {}
            for hit in hits:
                if (evaluated := evaluate_hit(non_usd_hub, hit)) is None:
                    continue
                price_usd, depth_usd, anchor_addr, inverted = evaluated
                if depth_usd < SINGLE_SIDE_USD_POOL_LIMIT:
                    continue
                if depth_usd > best_depth:
                    best_depth = depth_usd
                    best_price = price_usd
                prev = per_hub_best.get(anchor_addr)
                if prev is None or depth_usd > prev[0]:
                    per_hub_best[anchor_addr] = (
                        depth_usd,
                        CachedPoolEntry(
                            kind=hit.kind,
                            pool=hit.pool,
                            hub=hit.hub_addr,
                            state_selector=hit.state_selector,
                            token_decimals=hit.dec_token,
                            hub_decimals=hit.dec_hub,
                            inverted=inverted,
                        ),
                    )
            if best_price is not None:
                hub_usd[non_usd_hub] = best_price
                for anchor_addr, (_, entry) in per_hub_best.items():
                    best_hub_entries[non_usd_hub, anchor_addr] = entry
                progressed = True
        if not progressed:
            break

    prices_usd: dict[ChecksumEvmAddress, FVal] = {}
    for target_addr in target_addrs:
        best_depth = ZERO
        best_price = None
        per_hub_best = {}
        for hit in hits:
            if (evaluated := evaluate_hit(target_addr, hit)) is None:
                continue
            price_usd, depth_usd, anchor_addr, inverted = evaluated
            if depth_usd < SINGLE_SIDE_USD_POOL_LIMIT:
                continue
            if depth_usd > best_depth:
                best_depth = depth_usd
                best_price = price_usd
            prev = per_hub_best.get(anchor_addr)
            if prev is None or depth_usd > prev[0]:
                per_hub_best[anchor_addr] = (
                    depth_usd,
                    CachedPoolEntry(
                        kind=hit.kind,
                        pool=hit.pool,
                        hub=hit.hub_addr,
                        state_selector=hit.state_selector,
                        token_decimals=hit.dec_token,
                        hub_decimals=hit.dec_hub,
                        inverted=inverted,
                    ),
                )
        if best_price is not None:
            prices_usd[target_addr] = best_price
            for anchor_addr, (_, entry) in per_hub_best.items():
                best_hub_entries[target_addr, anchor_addr] = entry

    return prices_usd, best_hub_entries


class OnchainPriceOracle(HistoricalPriceOracleInterface):
    """Unified current & historical onchain DEX oracle powered by PoolProbe and Multicall2."""

    def __init__(self) -> None:
        super().__init__(oracle_name='Onchain')
        self._pool_cache: dict[tuple[ChainID, ChecksumEvmAddress, ChecksumEvmAddress], tuple[CachedPoolEntry, int]] = {}  # noqa: E501

    def rate_limited_in_last(
            self,
            seconds: int | None = None,  # pylint: disable=unused-argument
    ) -> bool:
        return False

    @staticmethod
    def _resolve_single_token(
            asset: Asset,
            eth_chain_id: ChainID | None = None,
    ) -> EvmToken:
        """Resolve `asset` to an ERC20 `EvmToken` on a supported chain.

        May raise:
            - PriceQueryUnsupportedAsset
        """
        if asset == A_ETH and eth_chain_id is not None and eth_chain_id in UNISWAP_ETH_ASSETS:
            mapped: Asset = UNISWAP_ETH_ASSETS[eth_chain_id]
        else:
            mapped = UNISWAP_ASSET_TO_EVM_ASSET.get(asset, asset)

        try:
            token = mapped.resolve_to_evm_token()
        except (UnknownAsset, WrongAssetType) as e:
            raise PriceQueryUnsupportedAsset(asset.identifier) from e

        if token.token_kind != TokenKind.ERC20 or token.chain_id not in UNISWAP_SUPPORTED_CHAINS:
            raise PriceQueryUnsupportedAsset(
                f'{token} is not an ERC20 token on a Uniswap-supported chain',
            )
        return token

    @staticmethod
    def _min_historical_block(chain_id: ChainID, evm_inquirer: EvmNodeInquirer) -> int:
        univ3_factory = evm_inquirer.contracts.contract(UNISWAP_FACTORY_ADDRESSES[3][chain_id])
        return max(univ3_factory.deployed_block, evm_inquirer.contract_multicall.deployed_block)

    def _get_cached_entries(
            self,
            chain_id: ChainID,
            token_addr: ChecksumEvmAddress,
            hubs: list[ChecksumEvmAddress],
            now: int,
    ) -> list[tuple[ChecksumEvmAddress, CachedPoolEntry]]:
        entries: list[tuple[ChecksumEvmAddress, CachedPoolEntry]] = []
        for hub_addr in hubs:
            key = (chain_id, token_addr, hub_addr)
            if (cached := self._pool_cache.get(key)) is None:
                continue
            entry, cached_at = cached
            if now - cached_at > POOL_REF_CACHE_TTL:
                self._pool_cache.pop(key, None)
                continue
            entries.append((hub_addr, entry))
        return entries

    def _evict_token_cache(
            self,
            chain_id: ChainID,
            token_addr: ChecksumEvmAddress,
            hubs: list[ChecksumEvmAddress],
    ) -> None:
        for hub_addr in hubs:
            self._pool_cache.pop((chain_id, token_addr, hub_addr), None)

    def _probe_chunk(
            self,
            chain_id: ChainID,
            evm_inquirer: EvmNodeInquirer,
            user_addrs: list[ChecksumEvmAddress],
            hubs: list[ChecksumEvmAddress],
            usd_hub_addrs: set[ChecksumEvmAddress],
            non_usd_hub_addrs: list[ChecksumEvmAddress],
            sources: list[SourceTuple],
            known_decimals: dict[ChecksumEvmAddress, int],
            block_identifier: BlockIdentifier,
            cache_results: bool,
    ) -> dict[ChecksumEvmAddress, FVal]:
        """Run `PoolProbe.probe()` on a chunk of user tokens, splitting on truncation."""
        probe_tokens = list(dict.fromkeys([*user_addrs, *non_usd_hub_addrs]))
        contract = _pool_probe_contract(chain_id, evm_inquirer)
        _, _, truncated, decimals_arr, raw_hits = contract.call(
            node_inquirer=evm_inquirer,
            method_name='probe',
            arguments=[probe_tokens, hubs, sources],
            block_identifier=block_identifier,
        )
        if truncated and len(user_addrs) > 1:
            mid = len(user_addrs) // 2
            left = self._probe_chunk(
                chain_id=chain_id,
                evm_inquirer=evm_inquirer,
                user_addrs=user_addrs[:mid],
                hubs=hubs,
                usd_hub_addrs=usd_hub_addrs,
                non_usd_hub_addrs=non_usd_hub_addrs,
                sources=sources,
                known_decimals=known_decimals,
                block_identifier=block_identifier,
                cache_results=cache_results,
            )
            right = self._probe_chunk(
                chain_id=chain_id,
                evm_inquirer=evm_inquirer,
                user_addrs=user_addrs[mid:],
                hubs=hubs,
                usd_hub_addrs=usd_hub_addrs,
                non_usd_hub_addrs=non_usd_hub_addrs,
                sources=sources,
                known_decimals=known_decimals,
                block_identifier=block_identifier,
                cache_results=cache_results,
            )
            return {**left, **right}

        dec_map: dict[ChecksumEvmAddress, int] = {}
        for idx, addr in enumerate([*probe_tokens, *hubs]):
            if idx < len(decimals_arr) and decimals_arr[idx] != POOL_PROBE_SENTINEL_DECIMALS:
                dec_map[addr] = decimals_arr[idx]
            elif addr in known_decimals:
                dec_map[addr] = known_decimals[addr]

        hits: list[_RawHit] = []
        for meta, pool, w0, w1, hub_balance in raw_hits:
            t_idx = meta & 0xFF
            h_idx = (meta >> 8) & 0xFF
            s_idx = (meta >> 16) & 0xFF
            if t_idx >= len(probe_tokens) or h_idx >= len(hubs) or s_idx >= len(sources):
                continue
            token_addr = probe_tokens[t_idx]
            hub_addr = hubs[h_idx]
            if (dec_token := dec_map.get(token_addr)) is None or (dec_hub := dec_map.get(hub_addr)) is None:  # noqa: E501
                continue
            source = sources[s_idx]
            hits.append(_RawHit(
                token_addr=token_addr,
                hub_addr=hub_addr,
                kind=source[0],
                pool=to_checksum_address(pool),
                w0=w0,
                w1=w1,
                hub_balance=hub_balance,
                state_selector=source[4],
                dec_token=dec_token,
                dec_hub=dec_hub,
            ))

        prices_usd, best_entries = _resolve_prices_from_hits(
            hits=hits,
            target_addrs=user_addrs,
            usd_hub_addrs=usd_hub_addrs,
            non_usd_hub_addrs=non_usd_hub_addrs,
        )
        if cache_results:
            now = ts_now()
            for (target_addr, anchor_addr), entry in best_entries.items():
                self._pool_cache[chain_id, target_addr, anchor_addr] = (entry, now)

        return prices_usd

    def _query_chain_usd_via_probe(
            self,
            chain_id: ChainID,
            token_addrs: list[ChecksumEvmAddress],
            known_decimals: dict[ChecksumEvmAddress, int],
            block_identifier: BlockIdentifier,
            use_cache: bool,
    ) -> dict[ChecksumEvmAddress, FVal]:
        """Resolve USD prices for `token_addrs` on `chain_id` using `PoolProbe`."""
        evm_inquirer = Inquirer().get_evm_manager(chain_id).node_inquirer
        hubs, usd_hub_addrs, non_usd_hub_addrs, hub_decimals = _resolve_chain_hubs(chain_id)
        merged_decimals = {**hub_decimals, **known_decimals}
        sources = _sources_for_chain(chain_id)
        prices_usd: dict[ChecksumEvmAddress, FVal] = {}
        cold_addrs: list[ChecksumEvmAddress] = []

        if use_cache and block_identifier == 'latest':
            now = ts_now()
            warm_tokens: list[ChecksumEvmAddress] = []
            hub_entries_needed: set[ChecksumEvmAddress] = set()
            candidate_warm: dict[ChecksumEvmAddress, list[tuple[ChecksumEvmAddress, CachedPoolEntry]]] = {}  # noqa: E501

            for addr in token_addrs:
                if entries := self._get_cached_entries(chain_id, addr, hubs, now):
                    candidate_warm[addr] = entries
                    for anchor_addr, _ in entries:
                        if anchor_addr in non_usd_hub_addrs:
                            hub_entries_needed.add(anchor_addr)
                else:
                    cold_addrs.append(addr)

            hub_cached: dict[ChecksumEvmAddress, list[tuple[ChecksumEvmAddress, CachedPoolEntry]]] = {}  # noqa: E501
            missing_hubs: set[ChecksumEvmAddress] = set()
            for h_addr in hub_entries_needed:
                if h_entries := self._get_cached_entries(chain_id, h_addr, hubs, now):
                    hub_cached[h_addr] = h_entries
                else:
                    missing_hubs.add(h_addr)

            seen_ref_keys: set[tuple[ChecksumEvmAddress, ChecksumEvmAddress, ChecksumEvmAddress]] = set()  # noqa: E501
            ref_records: list[tuple[ChecksumEvmAddress, ChecksumEvmAddress, CachedPoolEntry]] = []
            for h_addr, h_entries in hub_cached.items():
                for anchor_addr, entry in h_entries:
                    dedup_key = (h_addr, entry.pool, entry.hub)
                    if dedup_key not in seen_ref_keys:
                        seen_ref_keys.add(dedup_key)
                        ref_records.append((h_addr, anchor_addr, entry))

            for addr, entries in candidate_warm.items():
                usable = [
                    (anchor_addr, entry) for anchor_addr, entry in entries
                    if anchor_addr not in missing_hubs or anchor_addr in usd_hub_addrs
                ]
                if usable:
                    warm_tokens.append(addr)
                    for anchor_addr, entry in usable:
                        dedup_key = (addr, entry.pool, entry.hub)
                        if dedup_key not in seen_ref_keys:
                            seen_ref_keys.add(dedup_key)
                            ref_records.append((addr, anchor_addr, entry))
                else:
                    cold_addrs.append(addr)

            if ref_records:
                contract = _pool_probe_contract(chain_id, evm_inquirer)
                read_hits: list[_RawHit] = []
                for start in range(0, len(ref_records), POOL_PROBE_MAX_POOL_REFS):
                    batch = ref_records[start:start + POOL_PROBE_MAX_POOL_REFS]
                    refs: list[PoolRefTuple] = [
                        (entry.kind, entry.pool, entry.hub, entry.state_selector, start + idx)
                        for idx, (_, _, entry) in enumerate(batch)
                    ]
                    _, _, _, _, raw_hits = contract.call(
                        node_inquirer=evm_inquirer,
                        method_name='read_pools',
                        arguments=[refs],
                        block_identifier=block_identifier,
                    )
                    for meta, pool, w0, w1, hub_balance in raw_hits:
                        if meta >= len(ref_records):
                            continue
                        owner_addr, anchor_addr, entry = ref_records[meta]
                        read_hits.append(_RawHit(
                            token_addr=anchor_addr if entry.inverted else owner_addr,
                            hub_addr=entry.hub,
                            kind=entry.kind,
                            pool=to_checksum_address(pool),
                            w0=w0,
                            w1=w1,
                            hub_balance=hub_balance,
                            state_selector=entry.state_selector,
                            dec_token=entry.token_decimals,
                            dec_hub=entry.hub_decimals,
                            inverted=entry.inverted,
                        ))

                warm_prices, _ = _resolve_prices_from_hits(
                    hits=read_hits,
                    target_addrs=warm_tokens,
                    usd_hub_addrs=usd_hub_addrs,
                    non_usd_hub_addrs=non_usd_hub_addrs,
                )
                prices_usd.update(warm_prices)
                for addr in warm_tokens:
                    if addr not in warm_prices:
                        self._evict_token_cache(chain_id, addr, hubs)
                        cold_addrs.append(addr)
        else:
            cold_addrs = list(token_addrs)

        if cold_addrs:
            chunk_size = max(1, POOL_PROBE_TOKEN_CHUNK_SIZE - len(non_usd_hub_addrs))
            for start in range(0, len(cold_addrs), chunk_size):
                chunk = cold_addrs[start:start + chunk_size]
                prices_usd.update(self._probe_chunk(
                    chain_id=chain_id,
                    evm_inquirer=evm_inquirer,
                    user_addrs=chunk,
                    hubs=hubs,
                    usd_hub_addrs=usd_hub_addrs,
                    non_usd_hub_addrs=non_usd_hub_addrs,
                    sources=sources,
                    known_decimals=merged_decimals,
                    block_identifier=block_identifier,
                    cache_results=(block_identifier == 'latest'),
                ))

        return prices_usd

    def _query_chain_usd_via_multicall(
            self,
            chain_id: ChainID,
            token_addrs: list[ChecksumEvmAddress],
            known_decimals: dict[ChecksumEvmAddress, int],
            block_identifier: int,
    ) -> dict[ChecksumEvmAddress, FVal]:
        """Fast 2-call Multicall2.tryAggregate fallback for blocks in
        `[min_historical_block, POOL_PROBE_DEPLOYED_BLOCKS[chain_id])`.
        """
        evm_inquirer = Inquirer().get_evm_manager(chain_id).node_inquirer
        hubs, usd_hub_addrs, non_usd_hub_addrs, hub_decimals = _resolve_chain_hubs(chain_id)
        dec_map: dict[ChecksumEvmAddress, int] = {**hub_decimals, **known_decimals}
        v2_factory = UNISWAP_FACTORY_ADDRESSES[2][chain_id]
        v3_factory = UNISWAP_FACTORY_ADDRESSES[3][chain_id]

        probe_tokens = list(dict.fromkeys([*token_addrs, *non_usd_hub_addrs]))
        pair_list: list[tuple[ChecksumEvmAddress, ChecksumEvmAddress]] = []
        seen_pairs: set[tuple[ChecksumEvmAddress, ChecksumEvmAddress]] = set()
        for t_addr in probe_tokens:
            for h_addr in hubs:
                if t_addr == h_addr:
                    continue
                addr_a, addr_b = (t_addr, h_addr) if int(t_addr, 16) < int(h_addr, 16) else (h_addr, t_addr)  # noqa: E501
                if (addr_a, addr_b) not in seen_pairs:
                    seen_pairs.add((addr_a, addr_b))
                    pair_list.append((addr_a, addr_b))

        # Call 1: batch V2 getPair, V3 getPool (all 4 fee tiers), and any missing decimals()
        discovery_calls: list[tuple[ChecksumEvmAddress, str]] = []
        discovery_meta: list[tuple[int, ChecksumEvmAddress, ChecksumEvmAddress]] = []
        for addr_a, addr_b in pair_list:
            encoded_pair = abi_encode(['address', 'address'], [addr_a, addr_b]).hex()
            discovery_calls.append((v2_factory, '0x' + SEL_GET_PAIR.hex() + encoded_pair))
            discovery_meta.append((POOL_PROBE_KIND_V2, addr_a, addr_b))
            for fee in POOL_PROBE_V3_FEES:
                encoded_pool = abi_encode(['address', 'address', 'uint24'], [addr_a, addr_b, fee]).hex()  # noqa: E501
                discovery_calls.append((v3_factory, '0x' + SEL_GET_POOL.hex() + encoded_pool))
                discovery_meta.append((POOL_PROBE_KIND_V3, addr_a, addr_b))

        missing_dec_addrs = [
            addr for addr in dict.fromkeys([*probe_tokens, *hubs])
            if addr not in dec_map
        ]
        decimals_offset = len(discovery_calls)
        discovery_calls.extend((addr, '0x' + SEL_DECIMALS.hex()) for addr in missing_dec_addrs)

        def checked_multicall(
                calls: list[tuple[ChecksumEvmAddress, str]],
        ) -> list[tuple[bool, bytes]]:
            results = evm_inquirer.multicall_2(
                calls=calls,
                require_success=False,
                block_identifier=block_identifier,
            )
            if len(results) != len(calls):
                raise RemoteError(
                    f'Multicall on {chain_id} at block {block_identifier} returned '
                    f'{len(results)} results for {len(calls)} calls',
                    cause=FailureCause.BAD_DATA,
                )
            return results

        discovery_results = checked_multicall(discovery_calls)
        for idx, addr in enumerate(missing_dec_addrs):
            success, data = discovery_results[decimals_offset + idx]
            if (dec := _decode_uint_word(success, data)) is not None and 0 <= dec <= 255 and dec != POOL_PROBE_SENTINEL_DECIMALS:  # noqa: E501
                dec_map[addr] = dec

        discovered_pools: list[tuple[int, ChecksumEvmAddress, ChecksumEvmAddress, ChecksumEvmAddress, ChecksumEvmAddress]] = []  # noqa: E501
        seen_pools: set[ChecksumEvmAddress] = set()
        hub_set = set(hubs)
        for idx, (kind, addr_a, addr_b) in enumerate(discovery_meta):
            success, data = discovery_results[idx]
            if (pool_addr := _decode_pool_address(success, data)) is None or pool_addr in seen_pools:  # noqa: E501
                continue
            seen_pools.add(pool_addr)
            # Pick token_addr and hub_addr oriented cleanly for _resolve_prices_from_hits
            if addr_b in usd_hub_addrs:
                token_addr, hub_addr = addr_a, addr_b
            elif addr_a in usd_hub_addrs:
                token_addr, hub_addr = addr_b, addr_a
            elif addr_b in hub_set:
                token_addr, hub_addr = addr_a, addr_b
            else:
                token_addr, hub_addr = addr_b, addr_a
            discovered_pools.append((kind, pool_addr, token_addr, hub_addr, addr_a))

        if len(discovered_pools) == 0:
            return {}

        # Call 2: batch getReserves (V2) and slot0 + liquidity + hub.balanceOf(pool) (V3)
        state_calls: list[tuple[ChecksumEvmAddress, str]] = []
        state_specs: list[tuple[int, ChecksumEvmAddress, ChecksumEvmAddress, ChecksumEvmAddress, ChecksumEvmAddress, int]] = []  # noqa: E501
        for kind, pool_addr, token_addr, hub_addr, addr_a in discovered_pools:
            start_idx = len(state_calls)
            if kind == POOL_PROBE_KIND_V2:
                state_calls.append((pool_addr, '0x' + SEL_GET_RESERVES.hex()))
            else:
                encoded_bal = abi_encode(['address'], [pool_addr]).hex()
                state_calls.extend((
                    (pool_addr, '0x' + SEL_SLOT0.hex()),
                    (pool_addr, '0x' + SEL_LIQUIDITY.hex()),
                    (hub_addr, '0x' + SEL_BALANCE_OF.hex() + encoded_bal),
                ))
            state_specs.append((kind, pool_addr, token_addr, hub_addr, addr_a, start_idx))

        state_results = checked_multicall(state_calls)
        hits: list[_RawHit] = []
        for kind, pool_addr, token_addr, hub_addr, _addr_a, start_idx in state_specs:
            if (dec_token := dec_map.get(token_addr)) is None or (dec_hub := dec_map.get(hub_addr)) is None:  # noqa: E501
                continue
            if kind == POOL_PROBE_KIND_V2:
                success, data = state_results[start_idx]
                if not success or len(data) < 64:
                    continue
                r0 = int.from_bytes(data[0:32], 'big')
                r1 = int.from_bytes(data[32:64], 'big')
                if r0 == 0 or r1 == 0:
                    continue
                # _compute_spot_price expects canonical ordering between token_addr and hub_addr;
                # since {token_addr, hub_addr} == {addr_a, addr_b} and addr_a < addr_b, this holds.
                hits.append(_RawHit(
                    token_addr=token_addr,
                    hub_addr=hub_addr,
                    kind=kind,
                    pool=pool_addr,
                    w0=r0,
                    w1=r1,
                    hub_balance=0,
                    state_selector=SEL_GET_RESERVES,
                    dec_token=dec_token,
                    dec_hub=dec_hub,
                ))
            else:
                s0_ok, s0_data = state_results[start_idx]
                liq_ok, liq_data = state_results[start_idx + 1]
                bal_ok, bal_data = state_results[start_idx + 2]
                if (
                    (sqrt_price := _decode_uint_word(s0_ok, s0_data)) is None or sqrt_price == 0 or
                    (liq := _decode_uint_word(liq_ok, liq_data)) is None or liq == 0
                ):
                    continue
                bal = _decode_uint_word(bal_ok, bal_data) or 0
                hits.append(_RawHit(
                    token_addr=token_addr,
                    hub_addr=hub_addr,
                    kind=kind,
                    pool=pool_addr,
                    w0=sqrt_price,
                    w1=liq,
                    hub_balance=bal,
                    state_selector=SEL_SLOT0,
                    dec_token=dec_token,
                    dec_hub=dec_hub,
                ))

        prices_usd, _ = _resolve_prices_from_hits(
            hits=hits,
            target_addrs=token_addrs,
            usd_hub_addrs=usd_hub_addrs,
            non_usd_hub_addrs=non_usd_hub_addrs,
        )
        return prices_usd

    def _query_multiple_current(
            self,
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
            use_cache: bool,
    ) -> dict[AssetWithOracles, Price]:
        to_is_usd = to_asset == A_USD
        to_token = self._resolve_single_token(to_asset)

        prices: dict[AssetWithOracles, Price] = {}
        chain_to_addrs: defaultdict[ChainID, list[ChecksumEvmAddress]] = defaultdict(list)
        chain_to_decimals: defaultdict[ChainID, dict[ChecksumEvmAddress, int]] = defaultdict(dict)
        asset_to_chain_addr: dict[AssetWithOracles, tuple[ChainID, ChecksumEvmAddress]] = {}

        eth_target_chain = None if to_is_usd else to_token.chain_id
        for from_asset in from_assets:
            try:
                token = self._resolve_single_token(from_asset, eth_chain_id=eth_target_chain)
            except PriceQueryUnsupportedAsset:
                continue

            if not to_is_usd and token == to_token:
                prices[from_asset] = Price(ONE)
                continue
            if to_is_usd and token == CHAIN_PRIMARY_USDC[token.chain_id]:
                prices[from_asset] = Price(ONE)
                continue

            addr = token.evm_address
            asset_to_chain_addr[from_asset] = (token.chain_id, addr)
            if addr not in chain_to_addrs[token.chain_id]:
                chain_to_addrs[token.chain_id].append(addr)
            if token.decimals is not None:
                chain_to_decimals[token.chain_id][addr] = token.decimals

        if not to_is_usd and to_token.evm_address not in chain_to_addrs[to_token.chain_id]:
            chain_to_addrs[to_token.chain_id].append(to_token.evm_address)
            if to_token.decimals is not None:
                chain_to_decimals[to_token.chain_id][to_token.evm_address] = to_token.decimals

        usd_results: dict[tuple[ChainID, ChecksumEvmAddress], FVal] = {}
        for chain_id, addrs in chain_to_addrs.items():
            try:
                chain_usd = self._query_chain_usd_via_probe(
                    chain_id=chain_id,
                    token_addrs=addrs,
                    known_decimals=chain_to_decimals[chain_id],
                    block_identifier='latest',
                    use_cache=use_cache,
                )
            except (RemoteError, BlockchainQueryError, DefiPoolError) as e:
                log.warning('Onchain price probe failed on %s: %s', chain_id.to_name(), e)
                continue

            for addr, usd_price in chain_usd.items():
                usd_results[chain_id, addr] = usd_price

        if to_is_usd:
            to_usd: FVal | None = ONE
        else:
            to_usd = usd_results.get((to_token.chain_id, to_token.evm_address))
            if to_usd is None and to_token.evm_address in {
                _asset_address(asset) for asset in CHAIN_USD_HUBS[to_token.chain_id]
            }:
                to_usd = ONE

        if to_usd is None or to_usd <= ZERO:
            return prices

        for from_asset, (chain_id, addr) in asset_to_chain_addr.items():
            if (from_usd := usd_results.get((chain_id, addr))) is not None and from_usd > ZERO:
                prices[from_asset] = Price(from_usd / to_usd)

        return prices

    def query_current_price(
            self,
            from_asset: AssetWithOracles,
            to_asset: AssetWithOracles,
    ) -> Price:
        """Query the current onchain price of `from_asset` denominated in `to_asset`.

        May raise:
            - PriceQueryUnsupportedAsset
        """
        to_token = self._resolve_single_token(to_asset)
        self._resolve_single_token(from_asset, eth_chain_id=None if to_asset == A_USD else to_token.chain_id)  # noqa: E501
        return self.query_multiple_current_prices(
            from_assets=[from_asset],
            to_asset=to_asset,
        ).get(from_asset, ZERO_PRICE)

    def query_multiple_current_prices(
            self,
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
    ) -> dict[AssetWithOracles, Price]:
        return self._query_multiple_current(
            from_assets=from_assets,
            to_asset=to_asset,
            use_cache=True,
        )

    def query_multiple_current_prices_uncached(
            self,
            from_assets: list[AssetWithOracles],
            to_asset: AssetWithOracles,
    ) -> dict[AssetWithOracles, Price]:
        return self._query_multiple_current(
            from_assets=from_assets,
            to_asset=to_asset,
            use_cache=False,
        )

    def can_query_history(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            seconds: int | None = None,  # pylint: disable=unused-argument
    ) -> bool:
        """Return True iff assets resolve and timestamp's block >= `min_historical_block`."""
        try:
            to_token = self._resolve_single_token(to_asset)
            from_token = self._resolve_single_token(
                from_asset,
                eth_chain_id=None if to_asset == A_USD else to_token.chain_id,
            )
        except PriceQueryUnsupportedAsset:
            return False

        # Historical Polygon gas costs first try the collection main asset, Ethereum POL.
        # Before its launch only the member can have an on-chain price.
        if (
            from_token == A_ETH_POL and from_token.started is not None and
            timestamp < from_token.started
        ):
            return False

        from_inquirer = Inquirer().get_evm_manager(from_token.chain_id).node_inquirer
        from_block = from_inquirer.get_blocknumber_by_time(timestamp)
        if from_block < self._min_historical_block(from_token.chain_id, from_inquirer):
            return False

        if to_asset != A_USD and to_token.chain_id != from_token.chain_id:
            to_inquirer = Inquirer().get_evm_manager(to_token.chain_id).node_inquirer
            to_block = to_inquirer.get_blocknumber_by_time(timestamp)
            if to_block < self._min_historical_block(to_token.chain_id, to_inquirer):
                return False
        return True

    def _query_historical_chain_usd(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
            chain_id: ChainID,
            token_addrs: list[ChecksumEvmAddress],
            known_decimals: dict[ChecksumEvmAddress, int],
            *,
            cacheable_miss: bool,
    ) -> dict[ChecksumEvmAddress, FVal]:
        evm_inquirer = Inquirer().get_evm_manager(chain_id).node_inquirer
        block_number = evm_inquirer.get_blocknumber_by_time(timestamp)
        min_block = self._min_historical_block(chain_id, evm_inquirer)
        if block_number < min_block:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                cacheable_miss=cacheable_miss,
            )

        try:
            if block_number >= POOL_PROBE_DEPLOYED_BLOCKS[chain_id]:
                return self._query_chain_usd_via_probe(
                    chain_id=chain_id,
                    token_addrs=token_addrs,
                    known_decimals=known_decimals,
                    block_identifier=block_number,
                    use_cache=False,
                )
            return self._query_chain_usd_via_multicall(
                chain_id=chain_id,
                token_addrs=token_addrs,
                known_decimals=known_decimals,
                block_identifier=block_number,
            )
        except (NoContractCode, ContractReverted, BlockchainQueryError) as e:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                cacheable_miss=cacheable_miss,
            ) from e
        except RemoteError as e:
            if e.cause == FailureCause.UNSUPPORTED:
                raise NoPriceForGivenTimestamp(
                    from_asset=from_asset,
                    to_asset=to_asset,
                    time=timestamp,
                    cacheable_miss=cacheable_miss,
                ) from e
            raise

    def query_historical_price(
            self,
            from_asset: Asset,
            to_asset: Asset,
            timestamp: Timestamp,
    ) -> Price:
        """Query the historical price of `from_asset` in `to_asset` at `timestamp`.

        May raise:
            - PriceQueryUnsupportedAsset
            - NoPriceForGivenTimestamp
            - RemoteError
        """
        to_is_usd = to_asset == A_USD
        to_token = self._resolve_single_token(to_asset)
        from_token = self._resolve_single_token(
            from_asset,
            eth_chain_id=None if to_is_usd else to_token.chain_id,
        )
        if not to_is_usd and from_token == to_token:
            return Price(ONE)
        if to_is_usd and from_token == CHAIN_PRIMARY_USDC[from_token.chain_id]:
            return Price(ONE)

        known_decimals: dict[ChecksumEvmAddress, int] = {}
        if from_token.decimals is not None:
            known_decimals[from_token.evm_address] = from_token.decimals

        target_addrs = [from_token.evm_address]
        same_chain_target = not to_is_usd and to_token.chain_id == from_token.chain_id
        if same_chain_target:
            if to_token.evm_address not in target_addrs:
                target_addrs.append(to_token.evm_address)
            if to_token.decimals is not None:
                known_decimals[to_token.evm_address] = to_token.decimals

        # Misses are shared across quotes. A batch can fail because of the quote token,
        # and native ETH can resolve to a different chain for each quote.
        cacheable_miss = from_asset != A_ETH and not same_chain_target
        usd_prices = self._query_historical_chain_usd(
            from_asset=from_asset,
            to_asset=to_asset,
            timestamp=timestamp,
            chain_id=from_token.chain_id,
            token_addrs=target_addrs,
            known_decimals=known_decimals,
            cacheable_miss=cacheable_miss,
        )
        if (from_usd := usd_prices.get(from_token.evm_address)) is None or from_usd <= ZERO:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                cacheable_miss=cacheable_miss,
            )

        if to_is_usd:
            return Price(from_usd)

        if same_chain_target:
            to_usd = usd_prices.get(to_token.evm_address)
            if to_usd is None and to_token.evm_address in {
                _asset_address(asset) for asset in CHAIN_USD_HUBS[to_token.chain_id]
            }:
                to_usd = ONE
        else:
            to_known: dict[ChecksumEvmAddress, int] = {}
            if to_token.decimals is not None:
                to_known[to_token.evm_address] = to_token.decimals
            to_chain_usd = self._query_historical_chain_usd(
                from_asset=from_asset,
                to_asset=to_asset,
                timestamp=timestamp,
                chain_id=to_token.chain_id,
                token_addrs=[to_token.evm_address],
                known_decimals=to_known,
                cacheable_miss=False,
            )
            to_usd = to_chain_usd.get(to_token.evm_address)
            if to_usd is None and to_token.evm_address in {
                _asset_address(asset) for asset in CHAIN_USD_HUBS[to_token.chain_id]
            }:
                to_usd = ONE

        if to_usd is None or to_usd <= ZERO:
            # A missing quote cannot invalidate the base asset's price in other currencies.
            raise NoPriceForGivenTimestamp(from_asset, to_asset, timestamp)

        return Price(from_usd / to_usd)
