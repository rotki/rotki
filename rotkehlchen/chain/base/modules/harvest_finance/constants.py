from typing import Final

from rotkehlchen.chain.evm.types import string_to_evm_address

# Harvest's Moonwell vaults and underlying assets from harvestfi/harvest-api-v3 on Base.
HARVEST_MOONWELL_VAULTS: Final = {
    string_to_evm_address('0xc38380A706bfcD29874Bf7Bc436382017c90c255'):  # AERO
        'eip155:8453/erc20:0x940181a94A35A4569E4529A3CDfB74e38FD98631',
    string_to_evm_address('0xc5dc397B1dB51dA30dC9F3aC7084bBBA1EFbe249'):  # cbBTC
        'eip155:8453/erc20:0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf',
    string_to_evm_address('0x99946CEFb02249270373f7F2DC0bd9b085d52ae5'):  # CBETH
        'eip155:8453/erc20:0x2Ae3F1Ec7F1F5012CFEab0185bfc7aa3cf0DEc22',
    string_to_evm_address('0xC9AF79bC3D5660eA18dee22415BAfDAB08fb461B'):  # cbXRP
        'eip155:8453/erc20:0xcb585250f852C6c6bf90434AB21A00f02833a4af',
    string_to_evm_address('0x6a149EBe60f157C64cA731c1D67C2b8c547bf872'):  # DAI
        'eip155:8453/erc20:0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb',
    string_to_evm_address('0xc101921178b843fDcB6d512E4c30CF44e10FA51B'):  # EURC
        'eip155:8453/erc20:0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42',
    string_to_evm_address('0xDC8F87F7e597326C907ba8Bb341A3eD5b35a0e55'):  # LBTC
        'eip155:8453/erc20:0xecAc9C5F704e954931349Da37F60E39f515c11c1',
    string_to_evm_address('0xff232227BE3771BcaFB0C177BaC097767b0a8102'):  # MORPHO
        'eip155:8453/erc20:0xBAa5CC21fd487B8Fcc2F632f3F4E8D37262a0842',
    string_to_evm_address('0x3ef3a16367A82436cE64b25907db3dC58664A727'):  # rETH
        'eip155:8453/erc20:0xB6fe221Fe9EeF5aBa221c348bA20A1Bf5e73624c',
    string_to_evm_address('0x614D1bC8a37EB229232ae7338C6333064496c5E3'):  # tBTC
        'eip155:8453/erc20:0x236aa50979D5f3De3Bd1Eeb40E81137F22ab794b',
    string_to_evm_address('0xc4F28CAE78550b4d85d6F928805483cEE3bcB3E5'):  # USDbC
        'eip155:8453/erc20:0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA',
    string_to_evm_address('0x90613e167D42CA420942082157B42AF6fc6a8087'):  # USDC
        'eip155:8453/erc20:0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913',
    string_to_evm_address('0x2f4Ab0c54aE22bE66A1b273D11b28c001a61b871'):  # USDS
        'eip155:8453/erc20:0x820C137fa70C8691f0e44Dc420a5e53c168921Dc',
    string_to_evm_address('0x5843DE606277CD8d0B009E13d9D3a014c4c123bf'):  # VIRTUAL
        'eip155:8453/erc20:0x0b3e328455c4059EEb9e3f84b5543F74E24e7E1b',
    string_to_evm_address('0x5c5Aa1eC33BB0391D056095b0D6691BAf5A40d7e'):  # weETH
        'eip155:8453/erc20:0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A',
    string_to_evm_address('0xFe0739DdbA625C82C66F136b47F23e803705462c'):  # WELL
        'eip155:8453/erc20:0xA88594D404727625A9437C3f886C7643872296AE',
    string_to_evm_address('0x0B0193fAD49DE45F5E2B0A9f5D6Bc3BB7D281688'):  # WETH
        'eip155:8453/erc20:0x4200000000000000000000000000000000000006',
    string_to_evm_address('0x3Ed42dbbeDEED1034d0bFF04cD9544c110873238'):  # wrsETH
        'eip155:8453/erc20:0xEDfa23602D0EC14714057867A78d01e94176BEA0',
    string_to_evm_address('0x6C90F6cC42cC64d6fC110f02dE964089b6298dE7'):  # wstETH
        'eip155:8453/erc20:0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452',
}
