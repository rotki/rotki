"""Direct unit tests for `rotkehlchen.accounting.cost_basis.swap_lookahead`."""
from typing import TYPE_CHECKING, Final

import pytest

from rotkehlchen.accounting.cost_basis.swap_lookahead import (
    IgnoredAwarePairLookup,
    can_start_pair,
    collect_swap_fee_events,
    event_buckets,
    is_pair_receive_leg,
    pair_treatment,
    resolve_pair_lookahead,
)
from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings, TxAccountingTreatment
from rotkehlchen.constants.assets import A_BTC, A_DAI, A_ETH, A_USD, A_WETH
from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import EVMTxHash, TimestampMS

if TYPE_CHECKING:
    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

pytestmark = pytest.mark.accounting_update

BASE_TS_MS: Final = 1_700_000_000_000


class _DictRules:
    def __init__(
            self,
            rules: dict[tuple[HistoryEventType, HistoryEventSubType], BaseEventSettings],
    ) -> None:
        self._rules = rules

    def get(self, event: HistoryBaseEntry) -> BaseEventSettings | None:
        return self._rules.get((event.event_type, event.event_subtype))


def _ev(
        identifier: int,
        tx_ref: EVMTxHash,
        sequence_index: int,
        event_type: HistoryEventType,
        event_subtype: HistoryEventSubType = HistoryEventSubType.NONE,
        asset: Asset = A_ETH,
        amount: str = '1',
) -> EvmEvent:
    event = EvmEvent(
        tx_ref=tx_ref,
        sequence_index=sequence_index,
        timestamp=TimestampMS(BASE_TS_MS + sequence_index * 1000),
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        event_type=event_type,
        event_subtype=event_subtype,
        asset=asset,
        amount=FVal(amount),
    )
    event.identifier = identifier
    return event


@pytest.mark.parametrize(
    ('treatment', 'cand_type', 'cand_subtype', 'cand_asset', 'cand_amount', 'expected'),
    [
        (TxAccountingTreatment.SWAP, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_DAI, '10', True),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_DAI, '10', True),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_USD, '10', True),  # noqa: E501
        (TxAccountingTreatment.BASIS_TRANSFER, HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WETH, '1', True),  # noqa: E501
        (TxAccountingTreatment.BASIS_TRANSFER, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_WETH, '1', True),  # noqa: E501
        (TxAccountingTreatment.BASIS_TRANSFER, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_USD, '10', False),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.RECEIVE, HistoryEventSubType.AIRDROP, A_DAI, '10', False),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.RECEIVE, HistoryEventSubType.REWARD, A_DAI, '10', False),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, A_DAI, '10', False),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_DAI, '1', False),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_DAI, '1', False),  # noqa: E501
        (TxAccountingTreatment.SWAP, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_DAI, '0', False),  # noqa: E501
    ],
)
def test_is_pair_receive_leg_matches_pair_treatment(
        treatment: TxAccountingTreatment,
        cand_type: HistoryEventType,
        cand_subtype: HistoryEventSubType,
        cand_asset: Asset,
        cand_amount: str,
        expected: bool,
) -> None:
    """`is_pair_receive_leg` and `pair_treatment` agree on every receiving-leg shape."""
    tx_ref = make_evm_tx_hash()
    out_ev = _ev(1, tx_ref, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1')
    cand = _ev(2, tx_ref, 1, cand_type, cand_subtype, cand_asset, cand_amount)
    rule = BaseEventSettings(
        taxable=True,
        count_entire_amount_spend=False,
        count_cost_basis_pnl=True,
        accounting_treatment=treatment,
    )

    out_buckets = event_buckets(out_ev, treat_eth2_as_eth=False)
    cand_buckets = event_buckets(cand, treat_eth2_as_eth=False)
    assert is_pair_receive_leg(out_ev, cand, treatment, cand_buckets) is expected
    assert (
        pair_treatment(out_ev, cand, rule, out_buckets, cand_buckets)
        == (treatment if expected else None)
    )


def test_ignored_aware_lookup_selects_ignored_receive_none_and_skips_unrelated() -> None:
    """Lookahead sees ignored `RECEIVE/NONE` for `TRADE/SPEND`, skips ignored approvals/airdrops
    and other-group rows, and distinguishes `SWAP` vs `BASIS_TRANSFER` for fiat candidates."""
    tx_swap = make_evm_tx_hash()
    tx_other = make_evm_tx_hash()
    events: list[HistoryBaseEntry] = [
        _ev(1, tx_swap, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
        _ev(2, tx_swap, 1, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, A_DAI, '1'),  # noqa: E501
        _ev(3, tx_swap, 2, HistoryEventType.RECEIVE, HistoryEventSubType.AIRDROP, A_DAI, '5'),
        _ev(4, tx_other, 3, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_DAI, '5'),
        _ev(5, tx_swap, 4, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_DAI, '100'),
        _ev(6, tx_swap, 5, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_USD, '100'),
    ]
    lookup = IgnoredAwarePairLookup(
        events=events,
        ignored_asset_ids={A_DAI.identifier},
        treat_eth2_as_eth=False,
    )
    assert lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 4
    assert lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.BASIS_TRANSFER) == 4

    # Ignored fiat candidate: selected for SWAP, skipped for BASIS_TRANSFER.
    tx_wrap = make_evm_tx_hash()
    wrap_events: list[HistoryBaseEntry] = [
        _ev(10, tx_wrap, 0, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_ETH, '1'),  # noqa: E501
        _ev(11, tx_wrap, 1, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_USD, '100'),
        _ev(12, tx_wrap, 2, HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WETH, '1'),  # noqa: E501
    ]
    wrap_lookup = IgnoredAwarePairLookup(
        events=wrap_events,
        ignored_asset_ids={A_USD.identifier},
        treat_eth2_as_eth=False,
    )
    assert wrap_lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 1
    assert wrap_lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.BASIS_TRANSFER) == 2


def test_collect_swap_fee_events_and_resolve_pair_lookahead() -> None:
    """Fee collection keeps both non-ignored and ignored swap fee legs while skipping unrelated
    ignored rows and stopping at non-fee events."""
    tx_swap = make_evm_tx_hash()
    tx_other = make_evm_tx_hash()
    rules = _DictRules({
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND): BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
            accounting_treatment=TxAccountingTreatment.SWAP,
        ),
    })
    events: list[HistoryBaseEntry] = [
        _ev(1, tx_swap, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
        _ev(2, tx_swap, 1, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_USD, '2000'),
        _ev(
            3, tx_swap, 2, HistoryEventType.INFORMATIONAL,
            HistoryEventSubType.APPROVE, A_BTC, '1',
        ),
        _ev(4, tx_other, 3, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_BTC, '0.1'),
        _ev(5, tx_swap, 4, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_BTC, '0.05'),
        _ev(6, tx_swap, 5, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_USD, '10'),
        _ev(7, tx_swap, 6, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_ETH, '0.1'),
    ]

    assert can_start_pair(events[0], rules=rules, treat_eth2_as_eth=False) == TxAccountingTreatment.SWAP  # noqa: E501
    assert can_start_pair(events[1], rules=rules, treat_eth2_as_eth=False) is None

    lookup = IgnoredAwarePairLookup(
        events=events,
        ignored_asset_ids={A_BTC.identifier},
        treat_eth2_as_eth=False,
    )
    pair_idx, pair_event, fee_events = resolve_pair_lookahead(
        events=events,
        idx=0,
        rules=rules,
        treat_eth2_as_eth=False,
        pair_lookup=lookup,
    )
    assert pair_idx == 1
    assert pair_event is events[1]
    assert [ev.identifier for ev in fee_events] == [5, 6]

    # Without ignored assets, plain `collect_swap_fee_events` stops at the first non-fee row.
    plain_events = [events[0], events[1], events[5], events[6]]
    assert [ev.identifier for ev in collect_swap_fee_events(plain_events, out_idx=0, fee_idx=2)] == [6]  # noqa: E501


def test_swap_lookahead_edge_cases_fee_barrier_invalid_receive_and_out_of_order_cache() -> None:
    """Fee collection stops on ignored same-type `NONE` legs, `resolve_pair_lookahead` skips fee
    collection on invalid receive legs, and `_pair_scan_cache` handles out-of-order queries."""
    tx_swap = make_evm_tx_hash()
    rules = _DictRules({
        (HistoryEventType.SPEND, HistoryEventSubType.NONE): BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
            accounting_treatment=TxAccountingTreatment.SWAP,
        ),
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND): BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
            accounting_treatment=TxAccountingTreatment.SWAP,
        ),
    })

    # 1. Ignored SPEND/NONE starting a second swap blocks first swap from stealing its SPEND/FEE.
    fee_barrier_events: list[HistoryBaseEntry] = [
        _ev(1, tx_swap, 0, HistoryEventType.SPEND, HistoryEventSubType.NONE, A_ETH, '1'),
        _ev(2, tx_swap, 1, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_USD, '2000'),
        _ev(3, tx_swap, 2, HistoryEventType.SPEND, HistoryEventSubType.NONE, A_DAI, '10'),
        _ev(4, tx_swap, 3, HistoryEventType.SPEND, HistoryEventSubType.FEE, A_USD, '5'),
    ]
    fee_lookup = IgnoredAwarePairLookup(
        events=fee_barrier_events,
        ignored_asset_ids={A_DAI.identifier},
        treat_eth2_as_eth=False,
    )
    assert fee_lookup.collect_swap_fee_events(out_idx=0, fee_idx=2) == []

    # 2. Invalid non-ignored receive leg (AIRDROP) does not trigger swap fee collection.
    tx_airdrop = make_evm_tx_hash()
    airdrop_events: list[HistoryBaseEntry] = [
        _ev(10, tx_airdrop, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
        _ev(11, tx_airdrop, 1, HistoryEventType.RECEIVE, HistoryEventSubType.AIRDROP, A_USD, '10'),
        _ev(12, tx_airdrop, 2, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_USD, '5'),
    ]
    _pair_idx, _pair_ev, fees = resolve_pair_lookahead(
        events=airdrop_events,
        idx=0,
        rules=rules,
        treat_eth2_as_eth=False,
        pair_lookup=None,
    )
    assert fees == ()

    # 3. Querying a later index first does not poison `_pair_scan_cache` for an earlier index.
    tx_order = make_evm_tx_hash()
    order_events: list[HistoryBaseEntry] = [
        _ev(20, tx_order, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
        _ev(21, tx_order, 1, HistoryEventType.INFORMATIONAL, HistoryEventSubType.NONE, A_DAI, '1'),
        _ev(22, tx_order, 2, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_USD, '1000'),
        _ev(23, tx_order, 3, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
        _ev(24, tx_order, 4, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_DAI, '1000'),
    ]
    order_lookup = IgnoredAwarePairLookup(
        events=order_events,
        ignored_asset_ids={A_DAI.identifier},
        treat_eth2_as_eth=False,
    )
    assert order_lookup.pair_candidate_idx(3, treatment=TxAccountingTreatment.SWAP) == 4
    assert order_lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 2


def test_pair_lookup_is_independent_of_unrelated_groups() -> None:
    """Intervening non-ignored events from other groups do not break same-group pairing or fee
    collection (both with and without ignored assets)."""
    tx_swap = make_evm_tx_hash()
    tx_other = make_evm_tx_hash()
    events: list[HistoryBaseEntry] = [
        _ev(1, tx_swap, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
        _ev(2, tx_other, 0, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_USD, '500'),
        _ev(3, tx_swap, 1, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_DAI, '2000'),
        _ev(4, tx_other, 1, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, A_ETH, '0.2'),
        _ev(5, tx_swap, 2, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_USD, '5'),
    ]

    # Ignored DAI receive is still paired across the unrelated non-ignored USD receive at idx 1.
    ignored_lookup = IgnoredAwarePairLookup(
        events=events,
        ignored_asset_ids={A_DAI.identifier},
        treat_eth2_as_eth=False,
    )
    assert ignored_lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 2
    assert [ev.identifier for ev in ignored_lookup.collect_swap_fee_events(out_idx=0, fee_idx=3)] == [5]  # noqa: E501

    # Same independence holds when no assets are ignored.
    plain_lookup = IgnoredAwarePairLookup(
        events=events,
        ignored_asset_ids=set(),
        treat_eth2_as_eth=False,
    )
    assert plain_lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 2
    assert [ev.identifier for ev in plain_lookup.collect_swap_fee_events(out_idx=0, fee_idx=3)] == [5]  # noqa: E501


@pytest.mark.parametrize('approval_amount', ['0', '10'])
@pytest.mark.parametrize('approval_ignored', [False, True])
def test_informational_approvals_are_transparent_regardless_of_ignore_status(
        approval_amount: str,
        approval_ignored: bool,
) -> None:
    """Informational approvals (zero or non-zero, ignored or non-ignored) are skipped during
    receive-leg lookahead and swap fee collection across both lookup paths."""
    tx_swap = make_evm_tx_hash()
    rules = _DictRules({
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND): BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
            accounting_treatment=TxAccountingTreatment.SWAP,
        ),
        (HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED): BaseEventSettings(
            taxable=False,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=False,
            accounting_treatment=TxAccountingTreatment.BASIS_TRANSFER,
        ),
    })

    # 1. Approval between ETH spend and ignored DAI receive, plus approvals around fees.
    events: list[HistoryBaseEntry] = [
        _ev(1, tx_swap, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
        _ev(
            2, tx_swap, 1, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE,
            A_WETH, approval_amount,
        ),
        _ev(3, tx_swap, 2, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_DAI, '2000'),
        _ev(
            4, tx_swap, 3, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE,
            A_WETH, approval_amount,
        ),
        _ev(5, tx_swap, 4, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_BTC, '0.05'),
        _ev(
            6, tx_swap, 5, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE,
            A_WETH, approval_amount,
        ),
        _ev(7, tx_swap, 6, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_USD, '10'),
    ]
    ignored_ids = {A_DAI.identifier, A_BTC.identifier}
    if approval_ignored:
        ignored_ids.add(A_WETH.identifier)

    lookup = IgnoredAwarePairLookup(
        events=events,
        ignored_asset_ids=ignored_ids,
        treat_eth2_as_eth=False,
    )
    pair_idx, pair_event, fee_events = resolve_pair_lookahead(
        events=events,
        idx=0,
        rules=rules,
        treat_eth2_as_eth=False,
        pair_lookup=lookup,
    )
    assert pair_idx == 2
    assert pair_event is events[2]
    assert [ev.identifier for ev in fee_events] == [5, 7]

    # 2. Same transparency holds when no assets are ignored and via fallback (pair_lookup=None).
    plain_lookup = IgnoredAwarePairLookup(
        events=events,
        ignored_asset_ids=set(),
        treat_eth2_as_eth=False,
    )
    assert plain_lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 2
    assert [ev.identifier for ev in plain_lookup.collect_swap_fee_events(out_idx=0, fee_idx=3)] == [5, 7]  # noqa: E501

    fallback_idx, fallback_event, fallback_fees = resolve_pair_lookahead(
        events=events,
        idx=0,
        rules=rules,
        treat_eth2_as_eth=False,
        pair_lookup=None,
    )
    assert fallback_idx == 2
    assert fallback_event is events[2]
    assert [ev.identifier for ev in fallback_fees] == [5, 7]
    assert [ev.identifier for ev in collect_swap_fee_events(events, out_idx=0, fee_idx=3)] == [5, 7]  # noqa: E501

    # 3. BASIS_TRANSFER also skips an intervening non-ignored/ignored informational approval.
    tx_wrap = make_evm_tx_hash()
    wrap_events: list[HistoryBaseEntry] = [
        _ev(10, tx_wrap, 0, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_FOR_WRAPPED, A_ETH, '1'),  # noqa: E501
        _ev(
            11, tx_wrap, 1, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE,
            A_WETH, approval_amount,
        ),
        _ev(12, tx_wrap, 2, HistoryEventType.RECEIVE, HistoryEventSubType.RECEIVE_WRAPPED, A_WETH, '1'),  # noqa: E501
    ]
    wrap_lookup = IgnoredAwarePairLookup(
        events=wrap_events,
        ignored_asset_ids={A_WETH.identifier} if approval_ignored else set(),
        treat_eth2_as_eth=False,
    )
    assert wrap_lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.BASIS_TRANSFER) == 2


def test_informational_approvals_preserve_swap_boundaries_and_non_approval_barriers() -> None:
    """Skipping informational approvals never crosses another swap's spend leg or skips
    non-approval non-ignored events such as airdrops or plain informational rows."""
    tx_multi = make_evm_tx_hash()
    rules = _DictRules({
        (HistoryEventType.TRADE, HistoryEventSubType.SPEND): BaseEventSettings(
            taxable=True,
            count_entire_amount_spend=False,
            count_cost_basis_pnl=True,
            accounting_treatment=TxAccountingTreatment.SWAP,
        ),
    })

    # 1. Unpaired spend -> approval -> second swap (spend + receive): swap 1 stops at swap 2 spend.
    for second_spend_ignored in (False, True):
        events: list[HistoryBaseEntry] = [
            _ev(1, tx_multi, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
            _ev(2, tx_multi, 1, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, A_WETH, '0'),  # noqa: E501
            _ev(3, tx_multi, 2, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_DAI, '100'),
            _ev(4, tx_multi, 3, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_USD, '100'),
        ]
        ignored_ids = {A_DAI.identifier} if second_spend_ignored else set()
        lookup = IgnoredAwarePairLookup(
            events=events,
            ignored_asset_ids=ignored_ids,
            treat_eth2_as_eth=False,
        )
        assert lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 2
        assert lookup.pair_candidate_idx(2, treatment=TxAccountingTreatment.SWAP) == 3

        if not second_spend_ignored:
            fb_idx, fb_ev, fb_fees = resolve_pair_lookahead(
                events=events,
                idx=0,
                rules=rules,
                treat_eth2_as_eth=False,
                pair_lookup=None,
            )
            assert fb_idx == 2
            assert fb_ev is events[2]
            assert fb_fees == ()

    # 2. Swap 1 -> approval -> swap 2 (spend + receive + fee): swap 1 does not steal swap 2's fee.
    for second_spend_ignored in (False, True):
        two_swaps: list[HistoryBaseEntry] = [
            _ev(10, tx_multi, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
            _ev(11, tx_multi, 1, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_USD, '2000'),  # noqa: E501
            _ev(12, tx_multi, 2, HistoryEventType.INFORMATIONAL, HistoryEventSubType.APPROVE, A_WETH, '0'),  # noqa: E501
            _ev(13, tx_multi, 3, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_DAI, '100'),
            _ev(14, tx_multi, 4, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_BTC, '0.1'),  # noqa: E501
            _ev(15, tx_multi, 5, HistoryEventType.TRADE, HistoryEventSubType.FEE, A_USD, '5'),
        ]
        ignored_ids = {A_DAI.identifier} if second_spend_ignored else set()
        lookup = IgnoredAwarePairLookup(
            events=two_swaps,
            ignored_asset_ids=ignored_ids,
            treat_eth2_as_eth=False,
        )
        assert lookup.collect_swap_fee_events(out_idx=0, fee_idx=2) == []
        assert [ev.identifier for ev in lookup.collect_swap_fee_events(out_idx=3, fee_idx=5)] == [15]  # noqa: E501
        if not second_spend_ignored:
            assert collect_swap_fee_events(two_swaps, out_idx=0, fee_idx=2) == []

    # 3. Non-ignored non-approval events (AIRDROP, INFORMATIONAL/NONE) still stop lookahead.
    for barrier_type, barrier_subtype in (
        (HistoryEventType.RECEIVE, HistoryEventSubType.AIRDROP),
        (HistoryEventType.INFORMATIONAL, HistoryEventSubType.NONE),
    ):
        barrier_events: list[HistoryBaseEntry] = [
            _ev(20, tx_multi, 0, HistoryEventType.TRADE, HistoryEventSubType.SPEND, A_ETH, '1'),
            _ev(21, tx_multi, 1, barrier_type, barrier_subtype, A_WETH, '1'),
            _ev(22, tx_multi, 2, HistoryEventType.TRADE, HistoryEventSubType.RECEIVE, A_DAI, '2000'),  # noqa: E501
        ]
        lookup = IgnoredAwarePairLookup(
            events=barrier_events,
            ignored_asset_ids={A_DAI.identifier},
            treat_eth2_as_eth=False,
        )
        assert lookup.pair_candidate_idx(0, treatment=TxAccountingTreatment.SWAP) == 1
