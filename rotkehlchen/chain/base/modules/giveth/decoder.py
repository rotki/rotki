from rotkehlchen.chain.evm.decoding.giveth.decoder import GivethDonationDecoderBase

from .constants import GIVETH_DONATION_CONTRACT_ADDRESS


class GivethDecoder(GivethDonationDecoderBase):
    donation_contract_address = GIVETH_DONATION_CONTRACT_ADDRESS
