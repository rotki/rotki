from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.constants.assets import A_SOL, A_WSOL
from rotkehlchen.db.filtering import HistoricalBalancesFilterQuery
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.events.structures.solana_event import SolanaEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.serialization.deserialize import deserialize_tx_signature
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tests.utils.solana import get_decoded_events_of_solana_tx
from rotkehlchen.types import SolanaAddress, Timestamp, TimestampMS
from rotkehlchen.user_messages import MessagesAggregator

if TYPE_CHECKING:
    from rotkehlchen.chain.solana.node_inquirer import SolanaInquirer


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [
    ['4DrfzUpTdNtfr7D1RBVw2WhPshasifw97mH3aj27Skp9'],
    ['3AmPaYAe6xWFxci4iCe8m2TkrQFZJPaj5AeBPTDoeFkR'],
    ['4DrfzUpTdNtfr7D1RBVw2WhPshasifw97mH3aj27Skp9', '3AmPaYAe6xWFxci4iCe8m2TkrQFZJPaj5AeBPTDoeFkR'],  # noqa: E501
])
def test_native_transfer(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Check that native transfers are decoded correctly.
    Tests three scenarios:
    * Both addresses tracked, decoded as fee event, transfer event.
    * Only sender tracked, decoded as fee event, spend event.
    * Only receiver tracked, decoded as a receive event only.
    """
    signature = deserialize_tx_signature('2RrXcP3MMgjjt46SJ34wT4pXKhCV94psPJnZgVyVRkPZpk5JSmCMgFyd1rwKuz3LMTAi3hhay11N41YPtodav81z')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    transfer_amount, spend_address, receive_address = '0.718759267', SolanaAddress('4DrfzUpTdNtfr7D1RBVw2WhPshasifw97mH3aj27Skp9'), SolanaAddress('3AmPaYAe6xWFxci4iCe8m2TkrQFZJPaj5AeBPTDoeFkR')  # noqa: E501
    fee_event = SolanaEvent(
        tx_ref=signature,
        sequence_index=0,
        timestamp=(timestamp := TimestampMS(1759436023000)),
        event_type=HistoryEventType.SPEND,
        event_subtype=HistoryEventSubType.FEE,
        asset=A_SOL,
        amount=FVal('0.000005'),
        location_label=spend_address,
        counterparty=CPT_GAS,
    )
    if len(solana_accounts) == 2:
        assert events == [fee_event, SolanaEvent(
            tx_ref=signature,
            sequence_index=1,
            timestamp=timestamp,
            event_type=HistoryEventType.TRANSFER,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_SOL,
            amount=FVal(transfer_amount),
            location_label=spend_address,
            notes=f'Transfer {transfer_amount} SOL to {receive_address}',
            address=receive_address,
        )]
    elif solana_accounts == [spend_address]:
        assert events == [fee_event, SolanaEvent(
            tx_ref=signature,
            sequence_index=1,
            timestamp=timestamp,
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_SOL,
            amount=FVal(transfer_amount),
            location_label=spend_address,
            notes=f'Send {transfer_amount} SOL to {receive_address}',
            address=receive_address,
        )]
    elif solana_accounts == [receive_address]:
        assert events == [SolanaEvent(
            tx_ref=signature,
            sequence_index=0,
            timestamp=timestamp,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_SOL,
            amount=FVal(transfer_amount),
            location_label=receive_address,
            notes=f'Receive {transfer_amount} SOL from {spend_address}',
            address=spend_address,
        )]


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [
    ['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu'],
    ['6HRgJMRmjaj2svP9GpRbUU5TPzLAHnBW3sHgYVbirWYE'],
])
def test_failed_transaction_only_emits_fee_for_fee_payer(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Failed Solana transactions revert all instruction state changes and only charge
    the transaction fee to the fee payer:
    * Fee payer tracked: emits a single FAIL/FEE event and skips reverted transfers/WSOL ops.
    * Non-fee-payer participant tracked: emits no events.
    """
    signature = deserialize_tx_signature('584RVbKjgNZ5dKvWBk59MdLjvK5oR2k5fBx9QaEz8yZdEBCqnHE6nnnnXYM5ryWPzTguBRKNvfHi7SJqPCZ8pH6T')  # noqa: E501
    events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=signature)
    fee_payer = SolanaAddress('399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu')
    if solana_accounts == [fee_payer]:
        assert events == [SolanaEvent(
            tx_ref=signature,
            sequence_index=0,
            timestamp=TimestampMS(1794413235000),
            event_type=HistoryEventType.FAIL,
            event_subtype=HistoryEventSubType.FEE,
            asset=A_SOL,
            amount=FVal('0.000133159'),
            location_label=fee_payer,
            counterparty=CPT_GAS,
        )]
        assert events[0].auto_notes() == 'Spend 0.000133159 SOL as transaction fee of a failed transaction'  # noqa: E501
    else:
        assert events == []


@pytest.mark.vcr
@pytest.mark.parametrize('solana_accounts', [['399WCXP1i2V2VM5DvCz1U5jN8jE4U8cuor9W7h8ri3Wu']])
def test_failed_tx_followed_by_okx_swap_historical_balances_continuity(
        solana_inquirer: SolanaInquirer,
        solana_accounts: list[SolanaAddress],
) -> None:
    """Verify real on-chain historical balance continuity for wallet 399WCXP...:
    1. Funding transfer (+5.999 SOL)
    2. Failed OKX swap (only -0.000133159 SOL gas fee; reverted 5.85 SOL/WSOL ops ignored)
    3. Succeeding OKX swap (-0.000264218 gas, -0.000015 tip, -1.983 swap, -0.017 OKX fee,
       +9955198.065225 sexcoin)
    """
    funding_sig = deserialize_tx_signature('5JfvTfaQcBhjfKdSr8mmMXMjVKs2bS2J3iRzg2QGHQAAwbaPC3Ewoz68rh7Wt9VRAdWi32iVtKJPzRgdvfhcHJJN')  # noqa: E501
    failed_sig = deserialize_tx_signature('584RVbKjgNZ5dKvWBk59MdLjvK5oR2k5fBx9QaEz8yZdEBCqnHE6nnnnXYM5ryWPzTguBRKNvfHi7SJqPCZ8pH6T')  # noqa: E501
    swap_sig = deserialize_tx_signature('3JjSVqPqP5RLwnZaNsZzGkrcrRJGuBRuL58PTaEc6h2JRif7rmduimBVfuBbQVoZc1KuTexVpySXKCM25GXeZbGJ')  # noqa: E501

    funding_events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=funding_sig)  # noqa: E501
    failed_events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=failed_sig)  # noqa: E501
    swap_events = get_decoded_events_of_solana_tx(solana_inquirer=solana_inquirer, signature=swap_sig)  # noqa: E501

    user = solana_accounts[0]
    assert len(funding_events) == 1
    assert funding_events[0].location_label == user
    assert funding_events[0].event_type == HistoryEventType.RECEIVE
    assert funding_events[0].amount == FVal('5.999')
    assert len(failed_events) == 1
    assert failed_events[0].location_label == user
    assert failed_events[0].event_type == HistoryEventType.FAIL
    assert failed_events[0].event_subtype == HistoryEventSubType.FEE
    assert failed_events[0].amount == FVal('0.000133159')
    assert len(swap_events) == 5

    process_historical_balances(solana_inquirer.database, MessagesAggregator())
    assert DataIssuesManager(solana_inquirer.database).list_issues() == []

    processing_required, balances_by_asset = HistoricalBalancesManager(
        solana_inquirer.database,
    ).get_balances(
        filter_query=HistoricalBalancesFilterQuery.make(timestamp=Timestamp(1794413300)),
    )
    assert processing_required is False
    assert isinstance(balances_by_asset, dict)
    # 5.999 - 0.000133159 (failed gas) - 0.000264218 (swap gas) - 0.000015 (tip) - 1.983 - 0.017
    assert balances_by_asset[A_SOL] == FVal('3.998587623')
    assert balances_by_asset.get(A_WSOL, FVal('0')) == FVal('0')
    assert balances_by_asset[Asset('solana/token:HGHJCdysTaaYDJKwwQ3UmcodCw9xjpfFDvcShVVBpump')] == FVal('9955198.065225')  # noqa: E501
