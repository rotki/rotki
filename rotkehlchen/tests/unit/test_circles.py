from rotkehlchen.chain.gnosis.circles import CIRCLES_INDEX_PATH, is_circles_wrapper
from tools.generate_circles_index import generate_index


def test_circles_index() -> None:
    """The shipped index must contain exactly the expected factory deployments."""
    assert CIRCLES_INDEX_PATH.read_bytes() == generate_index()
    assert is_circles_wrapper('eip155:100/erc20:0x6f654ff084F47A29BEa2211B967c7a1a732B4e80')
    assert is_circles_wrapper('eip155:100/erc20:0x78Bab8D5EA6B72f8375Cc21436857815210F7D02')
    assert not is_circles_wrapper('eip155:1/erc20:0x78Bab8D5EA6B72f8375Cc21436857815210F7D02')
    assert not is_circles_wrapper('eip155:100/erc20:0x')
    assert not is_circles_wrapper('eip155:100/erc20:0xinvalid')
