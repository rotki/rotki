from rotkehlchen.chain.arbitrum_one.modules.metamask.constants import (
    METAMASK_FEE_RECEIVER_ADDRESS,
    METAMASK_ROUTER,
)
from rotkehlchen.chain.evm.decoding.metamask.decoder import MetamaskCommonDecoder


class MetamaskDecoder(MetamaskCommonDecoder):
    router_address = METAMASK_ROUTER
    fee_receiver_address = METAMASK_FEE_RECEIVER_ADDRESS
