import logging
from collections import defaultdict
from typing import TYPE_CHECKING

from rotkehlchen.accounting.structures.balance import Balance, BalanceSheet
from rotkehlchen.assets.utils import (
    TokenEncounterInfo,
    get_or_create_solana_token,
    token_normalized_value,
)
from rotkehlchen.chain.manager import ChainManagerWithNodesMixin, ChainManagerWithTransactions
from rotkehlchen.chain.solana.rpc import Pubkey
from rotkehlchen.chain.solana.utils import (
    StakeAccountInfo,
    deserialize_token_account,
    lamports_to_sol,
)
from rotkehlchen.constants import DEFAULT_BALANCE_LABEL
from rotkehlchen.constants.assets import A_SOL
from rotkehlchen.constants.misc import ZERO
from rotkehlchen.constants.prices import ZERO_PRICE
from rotkehlchen.errors.misc import IncompleteTransactionsQuery, NotSPLConformant, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.inquirer import Inquirer
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.types import SolanaAddress, Timestamp

from .decoding.decoder import SolanaTransactionDecoder
from .decoding.tools import SolanaDecoderTools
from .modules.jupiter.balances import JupiterLendBalances
from .node_inquirer import SolanaInquirer
from .transactions import SolanaTransactions

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rotkehlchen.assets.asset import Asset
    from rotkehlchen.externalapis.jupiter import Jupiter
    from rotkehlchen.fval import FVal
    from rotkehlchen.premium.premium import Premium

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


class SolanaManager(ChainManagerWithTransactions[SolanaAddress], ChainManagerWithNodesMixin[SolanaInquirer]):  # noqa: E501

    def __init__(
            self,
            node_inquirer: SolanaInquirer,
            jupiter: Jupiter,
            premium: Premium | None = None,
    ) -> None:
        super().__init__(node_inquirer=node_inquirer)
        self.database = node_inquirer.database
        self.transactions = SolanaTransactions(
            node_inquirer=self.node_inquirer,
            database=node_inquirer.database,
            helius=node_inquirer.helius,
        )
        self.transactions_decoder = SolanaTransactionDecoder(
            database=node_inquirer.database,
            node_inquirer=self.node_inquirer,
            transactions=self.transactions,
            base_tools=SolanaDecoderTools(
                database=self.database,
                node_inquirer=self.node_inquirer,
            ),
            premium=premium,
        )
        self.jupiter_lend_balances = JupiterLendBalances(
            database=self.database,
            solana_inquirer=self.node_inquirer,
            jupiter=jupiter,
        )

    def get_multi_balance(self, accounts: Sequence[SolanaAddress]) -> dict[SolanaAddress, FVal]:
        """Returns a dict with keys being accounts and balances in the chain native token.

        May raise:
        - RemoteError if an external service is queried and there is a problem with its query.
        """
        result = {}
        for account, entry in self.node_inquirer.get_raw_accounts_info(
            pubkeys=[Pubkey.from_string(addr) for addr in accounts],
        ).items():
            if entry.lamports == 0:
                log.debug(f'Found no account entry in balances for solana account {account}. Skipping')  # noqa: E501
                result[account] = ZERO
            else:
                result[account] = lamports_to_sol(entry.lamports)

        return result

    def get_staked_balance(self, account: SolanaAddress) -> FVal:
        """Query the total staked SOL balance for the given account by summing
        all stake accounts where the account is the withdrawer authority.
        May raise RemoteError if there is a problem with querying the external service.
        """
        if not (stake_accounts := self.node_inquirer.get_stake_accounts(owner=account)):
            return ZERO

        total_lamports = sum(sa.lamports for sa in stake_accounts)
        staked_balance = lamports_to_sol(total_lamports)
        log.debug('Found %s stake accounts for %s with total staked balance %s SOL', len(stake_accounts), account, staked_balance)  # noqa: E501
        return staked_balance

    def get_stake_accounts_by_owner(
            self,
            accounts: Sequence[SolanaAddress],
    ) -> tuple[dict[SolanaAddress, list[StakeAccountInfo]], list[SolanaAddress]]:
        """Query the stake accounts of each of the given accounts, keeping only the
        accounts that have any.

        An account whose query fails is logged and skipped. Returns the stake accounts by
        owner and the accounts that failed. RemoteError is raised only if the query failed
        for every one of the given accounts.
        """
        result: dict[SolanaAddress, list[StakeAccountInfo]] = {}
        failed: list[SolanaAddress] = []
        for account in accounts:
            try:
                stake_accounts = self.node_inquirer.get_stake_accounts(owner=account)
            except RemoteError as e:
                log.error('Failed to query solana stake accounts of %s due to %s', account, e)
                failed.append(account)
                if len(failed) == len(accounts):
                    raise
                continue

            if stake_accounts:
                result[account] = stake_accounts

        return result, failed

    def get_token_balances(self, account: SolanaAddress) -> dict[Asset, FVal]:
        """Query the token balances of the given account.
        May raise RemoteError if there is a problem with querying the external service.
        """
        balances: defaultdict[Asset, FVal] = defaultdict(lambda: ZERO)
        log.debug(f'Querying solana token balances for {account}')
        for account_info in self.node_inquirer.query_token_accounts_by_owner(account=account):
            try:
                token_account_info = deserialize_token_account(account_info.account.data)
            except DeserializationError as e:
                log.error(f'Failed to parse solana token account data for {account} due to {e}')
                continue

            if token_account_info.amount == ZERO:
                log.debug(f'Found solana token {token_account_info.mint} with zero balance for {account}. Skipping.')  # noqa: E501
                continue

            try:
                token = get_or_create_solana_token(
                    userdb=self.database,
                    address=token_account_info.mint,
                    solana_inquirer=self.node_inquirer,
                    encounter=TokenEncounterInfo(should_notify=False),
                )
            except NotSPLConformant as e:
                log.error(f'Failed to create solana token with address {token_account_info.mint} due to {e}')  # noqa: E501
                continue

            # Add to existing balances since there may be multiple ATAs
            # (Associated Token Account) for the same token.
            balances[token] += (amount := token_normalized_value(
                token=token,
                token_amount=token_account_info.amount,
            ))
            log.debug(f'Found {token} token balance for solana account {account} with balance {amount}')  # noqa: E501

        return balances

    def query_balances(
            self,
            addresses: Sequence[SolanaAddress],
    ) -> dict[SolanaAddress, BalanceSheet]:
        """Query the balances of the given addresses.
        May raise RemoteError if there is a problem with querying the external service.
        """
        chain_balances: defaultdict[SolanaAddress, BalanceSheet] = defaultdict(BalanceSheet)
        native_balances = self.get_multi_balance(addresses)
        account_token_balances: dict[SolanaAddress, dict[Asset, FVal]] = {}
        staked_balances: dict[SolanaAddress, FVal] = {}
        assets_to_price: dict[Asset, None] = {}
        if any(balance != ZERO for balance in native_balances.values()):
            assets_to_price[A_SOL] = None

        for account in addresses:
            token_balances = self.get_token_balances(account)
            if len(token_balances) != 0:
                account_token_balances[account] = token_balances
                for token in token_balances:
                    assets_to_price[token] = None

            try:
                if (staked_balance := self.get_staked_balance(account)) != ZERO:
                    staked_balances[account] = staked_balance
                    assets_to_price[A_SOL] = None
            except RemoteError as e:
                log.error('Failed to query staked SOL balance for %s due to %s', account, e)

        prices = (
            Inquirer.find_holding_prices(list(assets_to_price))
            if len(assets_to_price) != 0 else {}
        )
        native_token_price = prices.get(A_SOL, ZERO_PRICE)
        for account, balance in native_balances.items():
            if balance != ZERO:
                chain_balances[account].assets[A_SOL][DEFAULT_BALANCE_LABEL] = Balance(
                    amount=balance,
                    value=balance * native_token_price,
                )

        for account, token_balances in account_token_balances.items():
            for token, balance in token_balances.items():
                chain_balances[account].assets[token][DEFAULT_BALANCE_LABEL] = Balance(
                    amount=balance,
                    value=balance * prices.get(token, ZERO_PRICE),
                )

        for account, staked_balance in staked_balances.items():
            chain_balances[account].assets[A_SOL]['staking'] = Balance(
                amount=staked_balance,
                value=staked_balance * native_token_price,
            )

        # Query Jupiter Lend protocol balances (collateral + debt)
        try:
            jupiter_balances = self.jupiter_lend_balances.query_balances(list(addresses))
            for address, asset_balances in jupiter_balances.items():
                chain_balances[address] += asset_balances
        except RemoteError as e:
            log.error('Failed to query Jupiter Lend balances due to %s', e)

        return dict(chain_balances)

    def query_transactions(
            self,
            addresses: list[SolanaAddress],
            from_timestamp: Timestamp,
            to_timestamp: Timestamp,
    ) -> None:
        """Query the transactions for the given addresses and save them to the DB.
        Raise IncompleteTransactionsQuery after attempting every address if any failed.
        """
        failed_addresses = []
        for address in addresses:
            try:
                self.transactions.query_transactions_for_address(address=address)
            except RemoteError as e:
                log.error('Failed to query solana transactions for %s due to %s', address, e)
                failed_addresses.append(address)

        if failed_addresses:
            raise IncompleteTransactionsQuery(
                f'Solana transaction history is incomplete for {", ".join(failed_addresses)}. '
                'Sync again to retry missing transactions.',
            )
