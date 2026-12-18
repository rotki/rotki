def test_beets_cache_and_version_mappings() -> None:
    """Beets counterparties must resolve to the Balancer v2/v3 pools cache and versions."""
    from rotkehlchen.chain.evm.decoding.balancer.constants import (
        BALANCER_CACHE_TYPE_MAPPING,
        BALANCER_VERSION_MAPPING,
        CPT_BEETS_V2,
        CPT_BEETS_V3,
    )
    from rotkehlchen.types import CacheType

    assert BALANCER_CACHE_TYPE_MAPPING[CPT_BEETS_V2] == CacheType.BALANCER_V2_POOLS
    assert BALANCER_CACHE_TYPE_MAPPING[CPT_BEETS_V3] == CacheType.BALANCER_V3_POOLS
    assert BALANCER_VERSION_MAPPING[CPT_BEETS_V2] == 2
    assert BALANCER_VERSION_MAPPING[CPT_BEETS_V3] == 3


def test_beets_counterparties() -> None:
    """The Sonic Beets decoders must surface the Beets label and icon."""
    from rotkehlchen.chain.decoding.types import CounterpartyDetails
    from rotkehlchen.chain.evm.decoding.balancer.constants import CPT_BEETS_V2, CPT_BEETS_V3
    from rotkehlchen.chain.sonic.modules.beets.v2.decoder import Beetsv2Decoder
    from rotkehlchen.chain.sonic.modules.beets.v3.decoder import Beetsv3Decoder

    assert Beetsv2Decoder.counterparties() == (CounterpartyDetails(
        identifier=CPT_BEETS_V2,
        label='Beets',
        image='beets.svg',
    ),)
    assert Beetsv3Decoder.counterparties() == (CounterpartyDetails(
        identifier=CPT_BEETS_V3,
        label='Beets',
        image='beets.svg',
    ),)
