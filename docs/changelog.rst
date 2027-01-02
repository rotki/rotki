=========
Changelog
=========

* :bug:`-` The Data Issues inbox now hides missing prices for Circles ERC-20 wrappers on Gnosis, including s-gCRC. You can still review them by filtering for the asset or opening an affected Realized PnL report.
* :bug:`-` Newly Detected Tokens no longer asks you to review ERC-20 tokens that only moved between other addresses in a transaction, including Circles wrappers on Gnosis.
* :bug:`-` Gnosis POAPs and Circles Hub tokens no longer prompt you for review or missing prices. They remain in your history and count as zero unless you enter a price. After upgrading, rotki also skips notifications for older NFT transfers on accounts you already tracked.
* :bug:`-` Adding a transaction by hash now runs in the background. If rotki saved an EVM transaction but couldn't decode it, you can retry it from the same dialog.
* :bug:`14048` Kraken history now syncs beyond 50 ledger entries and retries interrupted queries. Refreshing history repairs incomplete swaps when the full trade is available. If you edited the swap, rotki keeps your changes and asks you to review it.
* :feature:`-` In Realized PnL, apply accounting presets for Canada, France, Germany, the United Kingdom or the United States. Keep other settings and custom rules or reset them to defaults.
* :bug:`-` Realized PnL now splits the cost of a multi-asset swap across the tokens received. If a price is missing, it keeps the quantities and flags sales that depend on the missing price. It also pairs Compound v2 liquidator repayments and DigixDAO redemptions with their payouts and respects custom DigixDAO refund rules.
* :bug:`-` Splitting a withdrawal across multiple receipts now preserves the cost of transfer fees in UK reports. Fully sold assets no longer cause missing price warnings on later French sales because of a transfer rounding error.
* :feature:`1379` Premium users can view daily net worth from tracked history on the dashboard and under Statistics → Graphs, including dates before the first saved snapshot. The chart flags incomplete estimates and lets you fetch or enter missing prices.
* :feature:`5586` In Accounting settings you can now choose France to calculate gains in EUR using the value of all your digital assets across wallets and exchanges.
* :feature:`4024` Choose Canada in the cost basis settings to pool identical assets across accounts and defer superficial losses. Realized PnL and CSV exports show how much of each loss was deferred.
* :feature:`3941` You can now select United Kingdom (HMRC) in the accounting settings. Sales match purchases on the same day, then purchases in the next 30 days, then the average cost in the Section 104 pool. Import the following 30 days of history before finalizing a report.
* :feature:`13351` You can import EVM transactions from Etherscan, BaseScan and Blockscout CSV exports without an explorer API key. Under Import Data, choose EVM transactions and upload the files for one account together. Include the internal transactions file for native transfers made by contracts.
* :feature:`-` You can search for Uniswap V3 positions on a single blockchain account even if its transaction history is incomplete.
* :bug:`14006` Bybit spot trades now use the amounts actually bought and sold, including partially filled orders that were later canceled. Fees appear separately. Re-pull Bybit events for the affected dates to correct previously imported trades. Manually edited events are preserved.
* :feature:`13784` The accounting settings now let you choose how the profit or loss of withdrawing from a liquidity pool is calculated: by value, by token amounts, or a mix of both. Realized PnL shows the method it used.
* :feature:`2438` You can now track cost basis separately for each wallet and exchange account. By default, Realized PnL pools holdings across accounts.
* :feature:`12238` The cost basis details of a disposal in the history events now show the location and account where each lot was acquired.
* :feature:`8811` Minting an NFT on Zora is now decoded as a mint on Ethereum, Optimism, Base and Arbitrum One, with the ETH you paid as the cost of the NFT.
* :feature:`3561` The NFT balances and the gallery now say when a price comes from OpenSea, and whether it is the last sale of the NFT or the floor price of its collection there, as they do for the CoinGecko collection floor. If the metadata of an NFT loses its name or image, the one from OpenSea shows again at once, instead of nothing until the next OpenSea query.
* :feature:`3560` The NFT gallery now groups your NFTs by collection. Each collection shows its value, how many NFTs you hold of it and its share of the value of all your NFTs, and opens to list its NFTs. The gallery also shows the total value of your NFTs, how many of an ERC1155 token you hold, and "No price" for an NFT without one. Without premium the gallery shows your most valuable NFTs instead of the first ones it found, and the totals and collections still count all the NFTs you hold.
* :feature:`7375` The cloud sync icon turns red when automatic premium backups have failed for more than a day while this database has changes that are in no backup. Its tooltip and menu say since when backups are failing and what to do about it. If the rotki server can't be reached or rejects your API key, rotki now also reports the failed backup instead of skipping it silently.
* :bug:`13992` Outstanding Lido withdrawals now appear in balances after your first request or when you receive a withdrawal receipt from another account.
* :bug:`-` When a smart account opens a Uniswap V3 position by calling itself, rotki can now recognize the native token deposit from the receipt even without internal transfers. Re-decode affected transactions to update their history.
* :bug:`-` Uniswap V3 position values now include the tokens you can collect, even after you remove all liquidity. These amounts can include both accrued fees and withdrawn principal.
* :bug:`-` Uniswap, QuickSwap and Slipstream liquidity positions now count toward net worth even when you exclude NFTs. Cached balances retain their liquidity values, and collection floor prices no longer replace missing position prices.
* :bug:`13993` Lido withdrawal receipts and Fluid vault NFTs no longer add extra value to your portfolio from NFT sales or collection floor prices.
* :bug:`-` The "Owned only" filter in Manage Assets now shows only assets the active profile has owned. Previously it also included assets from other profiles on the same installation.
* :bug:`-` When the Docker image runs with a session key, an account creation that fails, or one under a name that already exists, no longer leaves a session behind. A premium API secret with non-ASCII characters is now reported as invalid instead of breaking the account creation.
* :bug:`-` When the Docker image runs with a session key, both the main API and Colibri now recheck the session after receiving the request body. Colibri also checks that the open database belongs to the signed-in profile and discards the response if the session changes while it handles the request.
* :bug:`-` The temporary page the desktop app opens to import addresses from a browser wallet now only listens on this machine, so other devices on your network can no longer send addresses to it.
* :bug:`-` The wallet bridge of the desktop app now only listens on this machine and only accepts connections from the bridge page that rotki opens, so another website or another device on your network can no longer connect to it while it is open.
* :feature:`5892` Wrapped ENS names are now decoded in transaction history. Wrapping and unwrapping a .eth name, creating a wrapped subname, sending or receiving a wrapped name, burning fuses and extending the expiry of a subname all show as ENS events with the name. A name registered through the current ENS registrar is now shown as a swap of ETH for the wrapped name, and migrating a wrapped name to ENS v2 is shown as a migration like for an unwrapped name. Wrapped names are no longer checked for spam.
* :feature:`4911` An ERC721 NFT that a collection sends to more than 50 wallets in a transaction you did not send is now marked as spam and ignored, as ERC1155 tokens already were, unless you have used that collection before. You can undo this from the ignored assets.
* :bug:`-` Decoding a transaction that mints NFTs to many wallets no longer adds an asset for each NFT approval that only concerns the other wallets.
* :bug:`-` The id of an NFT in a history event note, as in "with id 1", is no longer shown as an amount such as "1.00".
* :feature:`4911` The NFT gallery and NFT balances no longer need an OpenSea API key. They show the NFTs you hold on chain, and rotki reads names and images from the metadata that each NFT links to. Data stored on chain, on IPFS or on Arweave always loads. Plain http links are never loaded. For any other https link, new users have to allow the domain first, and the setting for NFT images now also covers this metadata. Existing users keep their choice. Nothing is loaded for spam or ignored NFTs. With an OpenSea key, rotki still uses it for prices and for names and images it can't find otherwise. ENS avatars that are NFTs also work without a key.
* :feature:`4911` ERC721 NFTs that have no manual price and no price from OpenSea are now valued at the floor price of their collection on CoinGecko, which needs no API key. The NFT balances and the gallery mark these prices as the collection floor. rotki asks CoinGecko about a few collections at a time in the background, once a day for listed ones and once a week for the others. Nothing is asked for spam, ignored or excluded NFTs. If CoinGecko is not one of your current price oracles, nothing is asked and NFTs keep no floor price. ERC1155 tokens get no floor price. Deleting a manual price brings back the floor price at once.
* :feature:`4911` NFTs in your balances, net worth and snapshots now always come from the chain instead of OpenSea, with ERC1155 tokens valued by the amount you hold. The NFTs that OpenSea reports are checked on chain when you refresh them, and by token detection. Ignoring an NFT, or excluding it from valuation, also hides its token in the balances.
* :bug:`-` Google Calendar sync now tracks each rotki entry across edits and automatically links matching events on the first sync after updating. If a match is ambiguous, shared or recurring, rotki creates a separate event and leaves the original untouched.

* :bug:`-` rotki downloads the Balancer pool and gauge snapshot on first use and discovers new Beets pools and gauges on Sonic directly from the chain.
* :feature:`4911` ERC1155 tokens sent to your EVM accounts in transactions you did not make, such as airdrops, mints made for you or transfers from your other wallets, now appear in your transaction history. rotki now asks the indexers for each account's ERC1155 transfers. On the first sync after updating, it fetches them for the whole history of each account once. Transfers of zero tokens, of collections whose known tokens are all spam, and mass mints with a site in their name are skipped before they are fetched. EVM chains where your address only received ERC1155 tokens are now detected as active.
* :feature:`-` Transactions that your Safe or ERC-4337 smart accounts executed now count as yours when rotki decides if a token is spam, as transactions sent by your other accounts do.
* :feature:`4911` Transfers of ERC1155 tokens are now decoded in transaction history, with one event per token. Transactions that rotki already has are decoded again after the upgrade. A token that a contract sends to more than 50 wallets in a transaction you did not send is marked as spam and ignored, unless you have used that contract before. You can undo this from the ignored assets. Polymarket positions are not decoded yet.
* :feature:`11789` With scramble or a privacy mode on, the amounts and values in the edit forms of manual balances, history events and snapshots are now blurred until you focus the field. Prices stay visible.
* :bug:`-` Withdrawals from Balancer and Beets gauges made through the Balancer relayer, as its website does, are now decoded as withdrawals. Before, the returned pool tokens were seen as a plain receive and could count as income. Redecode the affected transactions to correct them.
* :feature:`5492` ERC1155 tokens that you hold are now shown in your balances, with the amount of each one. Token detection finds the ones that appear in your history.
* :feature:`-` The names of ERC721 and ERC1155 tokens now include the token ID, so you can tell tokens of the same collection apart.
* :feature:`-` You can now add ERC1155 tokens in the asset manager, by their contract address and collectible ID.
* :feature:`13864` The Missing prices dialog can now exclude an asset from current valuation, such as a leftover balance of a retired protocol. rotki stops looking up its current price and leaves it out of the current balances and totals, while its history, past prices and profit and loss reports stay unchanged. A note under the dashboard assets says how many assets are excluded, and lets you include them again. Each row also offers to ignore the asset, explaining that ignoring changes accounting.
* :feature:`-` Swaps settled through CoW Swap on Solana are now decoded in transaction history.
* :feature:`-` NFTs sent to your EVM accounts in transactions you did not make, such as airdrops, accepted offers or transfers from your other wallets, now appear in your transaction history. rotki also asks the indexers for each account's ERC721 transfers, which it did not before. On the first sync after updating, rotki fetches these for the whole history of each account once. Later syncs only check new blocks. Transactions that only bring spam NFTs are skipped, unless an NFT of the same collection is in your asset whitelist. Unmarking an NFT as spam is not enough if the name of its collection looks like spam.
* :feature:`-` EVM chains where your address has only received NFTs, such as POAPs on Gnosis, are now detected as active and added. Chains where it only got spam NFTs are still left out.
* :bug:`-` Premium database backups no longer fail when one part of the upload is cut off by a slow or unstable connection. rotki now waits a few seconds and sends that part again, in smaller pieces if the connection is too slow to send it in time, continuing from what the rotki server already received, instead of failing the backup and starting over from the beginning on the next sync.
* :bug:`-` The range slider under the dashboard net worth graph no longer collapses into a single handle in the middle when the selected period has no balance snapshots. It is hidden until the graph has two points to choose between.
* :bug:`13820` Using rotki from more than one browser or device at the same time no longer makes balance and history refreshes in one of them come back empty or fail with "Task with id X not found". Each browser now only receives the results of the queries it started.
* :bug:`-` The Back and Forward buttons now return to where you had scrolled on the previous page, including pages that load their content after opening. Before, every page opened at the top.
* :bug:`-` The Back button now leaves the history events page when it was opened with "Go to event", for example from the Data Issues page. Before, Back kept returning to the same page.
* :feature:`13749` History → Realized PnL replaces the saved profit and loss reports. Choose a period to see gains and losses calculated from history events, review open data issues and export the results. Notes from the previous reports page are available here. Previously generated reports are no longer listed.
* :feature:`2957` Realized PnL and CSV exports can now show short-term and long-term capital gains and losses separately. In Settings → Accounting, turn off the tax-free period, enable “Separate short-term and long-term gains” and choose a cutoff in days, months or years. When rotki matches transfers between your accounts or across bridges, it keeps the original acquisition date. Gains and losses with no known acquisition date appear as “Unclassified”.
* :bug:`13697` Gemini deposits, withdrawals and rewards are now queried through the ``/v2/transfers`` endpoint, since Gemini is retiring ``/v1/transfers``. Withdrawal fees reported by the API are now recorded, administrative debits and credits are no longer dropped, and the transfers pagination limit is sent with the correct ``limit_transfers`` parameter.
* :feature:`-` rotki no longer supports macOS 12 (Monterey). The desktop app now needs macOS 13 (Ventura) or later, since the Electron version it is built on dropped macOS 12.
* :feature:`-` Asset database updates offered at login can now be applied automatically. Tick "Apply future updates automatically" when asked, or use the new switch under Settings, Database. Updates then install at login without asking, and where you edited an asset the update also changes, the update's version is kept.
* :feature:`-` The asset database update at login now looks like the database upgrade screen. The prompt shows the versions and how many assets change, with skipping always available. After you accept, a list shows applying the update, restarting the backend and signing in until the app opens, instead of spinners and the login form flashing back. Conflicts with assets you edited are settled on the same page: use the update, keep your edits, or compare each asset field by field. A failed update stays on screen with the error and ways to copy or report it.
* :bug:`-` Logging in automatically with a saved password now shows the database upgrade screen when the profile needs an upgrade. Before, the upgrade ran behind the "Signing in" loader.
* :feature:`-` The login prompts for a premium sync conflict and for an unfinished database upgrade now say what each button does, and the sync prompt shows both modification dates side by side with the newer one marked.
* :feature:`-` The database upgrade screen shown after unlocking an older profile now shows real progress: which version of how many is being applied, the current step, elapsed time, and a list of the versions done and still to come. It names the profile, explains that a backup is taken before each version, says when the upgrade finished before the app opens, and if it fails shows the error, where the backups are kept, and ways to copy the error or report it.
* :bug:`13747` Historical prices of fiat currencies, Uniswap V2 pool tokens and Uniswap V3 or Slipstream positions are now asked for again later when the exchange rate sources or the blockchain nodes could not be reached, as other prices already are. Before, such a day was treated as having no price, and an LP token or position could even be valued at zero. A burned position is still worth zero.
* :bug:`-` When the login form remembers your username, the cursor now starts in the password field. Before, it always started in the username field.
* :feature:`2291` Premium users can now delete the database backup stored on the rotki server from the cloud backup menu. The confirmation shows which backup will be deleted and offers to turn off the automatic backup on this device, so it does not upload a new one right away.
* :bug:`-` NFT prices and images now need your own OpenSea API key. Without one, rotki asks for it once and lets you choose not to be asked again, instead of retrying for half a minute and failing.
* :bug:`-` A historical price that could not be fetched because the price source was unreachable, for example during a network error, is no longer treated as having no price. rotki now asks for it again later instead of skipping that day for the rest of the session, and the details of an asset's missing prices list such days separately. If the source stays unreachable for longer than the oracle penalty duration, rotki stops asking for that day in the background. It can still be fetched again from the asset's prices or priced by hand.
* :bug:`4031` For a main currency other than USD, the net worth graph now converts each balance snapshot at the exchange rate of its own day instead of today's rate, so it no longer moves with the exchange rate. Rates that are not known yet are fetched in the background, first one day a month across the whole history, then one a week, then every day, so a long history gets a close rate everywhere within minutes. Until they arrive, the graph shades the points shown at an estimated rate, the tooltip flags them and names the rate each one uses, the change is marked as approximate, and a day with no rate available can be filled in by hand.
* :bug:`-` Two obsolete accounting rule conflicts for adjustment events no longer appear after upgrading an older profile. They came from a duplicated remote update and asked for a choice even though the rules had not changed.
* :bug:`-` Unmapped exchange assets that rotki now recognises are cleared from the Missing CEX Mappings page and the Action Center automatically. Before, they stayed there with no way to remove them. Entries you do not care about can now also be dismissed.
* :feature:`-` Legacy Zapper.fi swaps on Ethereum are now decoded in transaction history.
* :feature:`10940` ether.fi card cashback on Scroll and Optimism, including cashback paid out after a delay, is now decoded as cashback in transaction history.
* :bug:`10937` Interest accrued on an AAVE v3 borrow is no longer reported as interest earned. When a borrow or a repay mints debt tokens for the interest accrued since the last action, that part is now shown as interest accrued on the debt, and the rest as the amount borrowed or repaid.
* :feature:`10043` Bitget is now a supported exchange for balances, spot trades, deposits, withdrawals and futures positions.
* :feature:`13623` Lido CSM node operators are now added to the Lido CSM page when a tracked account creates one or becomes its manager or reward address, and dropped once neither address is tracked. An operator you remove is not added back.
* :bug:`11062` A trade whose price was rate limited is now reported as a missing price instead of being left out of the profit and loss report silently.
* :feature:`9006` Gemini credit card rewards are now imported as rewards. Before, they were reported as an error and left out of your history. To get rewards from history that was already queried, purge the Gemini history under Settings > Database > Manage Data and query it again.
* :bug:`-` Venice DIEM collateral locks and unlocks are now informational events because the locked sVVV remains in the wallet.
* :bug:`-` With a crypto main currency such as ETH or BTC, historical fiat prices in that currency are now found by inverting the crypto price in fiat. Before, fiat received in a profit and loss report was valued at zero, fiat spent was reported as a missing price, and snapshot exports used a rate of one.
* :feature:`13672` AI agents connected through rotki's MCP server can now diagnose accounting issues (why a balance stopped, exact per-event balance traces, transaction and bridge-match explanations) and propose bounded repairs that are applied only after you approve them in your MCP client.
* :bug:`-` Bitpanda history queries now save each page as it arrives, so a failure part way through no longer throws away the history already fetched.
* :bug:`-` Refreshing exchange balances now queries each exchange once. Before, an exchange with several connected accounts was queried again for every account, so balances took longer to load the more accounts it had.
* :feature:`8019` Balances > Exchanges can now show the assets of one account at a time when an exchange has several connected accounts. Pick the account from the account menu above the table, which shows each account's value and share and marks one whose last refresh failed, or pick All accounts for the whole exchange.
* :feature:`-` Creating or restoring a profile now takes fewer steps. Your main currency is suggested from your system language, you can show the password while typing, and the form points out exactly which fields still need fixing.
* :feature:`13622` Lido CSM node operator activity is now decoded, including operator management, validator keys, bond deposits, rewards, and claims.
* :feature:`10442` Privacy Pools deposits, withdrawals and ragequits are now decoded on Ethereum, Optimism, Arbitrum One, Base, BNB Chain and Robinhood Chain.
* :feature:`11048` Ethena staking on Ethereum is now supported. Staking USDe for sUSDe and ENA for sENA, starting the cooldown to unstake them and unstaking once it has passed are decoded, including through a Safe. USDe and ENA that are in the cooldown or waiting to be unstaked now count towards balances, with the date they can be unstaked.
* :feature:`10999` Deposits into and withdrawals from the Spark Savings V2 vaults (spUSDC, spUSDT, spETH and spPYUSD) on Ethereum are now decoded in transaction history.
* :feature:`-` Swaps routed through the OKX DEX router on Solana are now decoded in transaction history.
* :feature:`12629` OKX balances now include assets in Simple Earn flexible savings and in active On-chain Earn orders, along with the earnings of those orders that are not paid out yet.
* :feature:`13144` The rotki container can now listen on IPv6 by setting the ``ROTKI_HTTP_HOST`` environment variable. ``::`` accepts both IPv6 and IPv4 connections, for example in dual-stack Kubernetes clusters, and a single address listens on that address only. The default stays ``0.0.0.0``, and the container's health check follows the address automatically.
* :bug:`12578` The backend now keeps answering health checks and reporting finished tasks while many slow requests are running at once, for example several sessions of a docker deployment or scripts using the API. Before, it could look dead until those requests finished.
* :feature:`13287` Deleting a token balance from a balance snapshot can now also mark the token as spam, so it is not queried again and does not come back in the next snapshot. The mark is applied when the snapshot is saved, and undoing the delete or discarding the changes drops it.
* :feature:`13451` A SoChain API key can now be added under API Keys > External Services, to raise the limits of Dogecoin balance queries. It is optional.
* :feature:`12596` Bitvavo is now a supported exchange. Add a Read-only API key under API Keys -> Exchanges to track your balances, including assets locked in Fixed Staking, and your history of trades, conversions, deposits, withdrawals, staking rewards and other payouts. Bitvavo history entries of a type rotki does not handle yet are kept as informational events that can be edited.
* :feature:`13070` Fluid vaults are now supported on Ethereum, Arbitrum, Base, Polygon PoS and BNB Chain. Creating and transferring vault positions, depositing and withdrawing collateral, borrowing and repaying debt, and liquidations are decoded in transaction history, including smart collateral and smart debt vaults, and active vault collateral and debt positions are tracked in balances.
* :bug:`-` Asking for the current price of an NFT no longer fails with an error.
* :bug:`-` Hide small balances no longer hides large blockchain balances when no historical price is cached for them, and a threshold change now applies at once.
* :bug:`-` Hide small balances now keeps applying to blockchain balances after they are refreshed, instead of showing the hidden balances again.
* :bug:`-` A slow read of saved blockchain balances that overlaps a balance refresh can no longer replace the refreshed balances with older ones.
* :bug:`-` Adding an EVM address to every EVM chain now also queries its balance on chains without token detection, such as Avalanche, instead of leaving it empty until the next refresh.
* :bug:`-` A failed balance query on Bitfinex, Bitstamp, KuCoin or Woo now names the account that failed and keeps the balances of your other exchange accounts, instead of failing the whole query.
* :bug:`-` Kraken, HTX and Binance balances that could only be partly read now show as a failed refresh instead of a lower balance.
* :bug:`-` An exchange balances table left empty by a failed refresh now says the refresh failed instead of showing no balances.
* :bug:`-` The browser wallet bridge page no longer reconnects by itself after you disconnect while it is still connecting, and no longer stays stuck on "Connecting" when the connection never completes. While retrying it now shows which attempt it is on, and it says so when it gives up. Reopening the bridge after it has been idle now keeps the same address, so a tab that is already open can still reach rotki.
* :bug:`13296` ERC721 and Solana NFTs are now left out of net value snapshots and live net worth when "Include NFTs in net value" is disabled.
* :feature:`-` Confirmations and errors now appear where you acted instead of in a dialog over the page. Deleting a row, logging out, purging data or resetting a database asks beside the button or inside the menu you used, and a save that fails is named inside its form, which stays open with what you typed. Bulk deletes of history events and leaving a snapshot with unsaved changes still ask in a dialog.
* :bug:`-` Cancelling a bulk delete of history events no longer leaves the table stuck deleting. Closing the "asset database updated" or "restored" dialog with Escape now switches to the new database. A failed snapshot import keeps the chosen files for a retry, and excluding events from the delete prompt reports a failure instead of claiming they were excluded.
* :feature:`-` Lido CSM 0x02 node operators can now be tracked. Pick the staking module when adding a node operator, and its bond, required bond, claimable bond, validators and pending rewards are shown next to those of the original CSM.
* :feature:`-` Blockchain addresses can now be added while balances are refreshing.
* :feature:`13552` Accounts > Exchanges now shows the value held by each connected exchange account separately.
* :feature:`13355` rotki now supports Kiln pooled staking (used by Ledger Live, Coinbase Wallet, Crypto.com DeFi Wallet and others): stakes, exit requests and claims are decoded, and staked positions and pending exit tickets appear in balances. Kiln DeFi vault deposits and withdrawals are also decoded on Ethereum, BNB Chain, Arbitrum, Polygon, Optimism and Base.
* :bug:`13421` Taproot xpubs now keep finding the new addresses your wallet starts using. Before, only the addresses in use when the xpub was added were found. A Taproot xpub with none of its addresses saved needs to be removed and added again.
* :feature:`13542` Activity exported from the Krak app can now be imported as a CSV file, including card payments, cashback, earn rewards, converts, deposits, withdrawals and transfers. Transfers between Krak and Kraken are matched with your Kraken history.
* :feature:`-` Statistics now has an address interactions graph showing which of your tracked addresses have transacted with each other, including matched bridge transfers between different addresses on different chains. Bridge connections show both chains and link to each leg's transaction.
* :feature:`-` Venice unstaking requests on Base are now decoded in transaction history.
* :feature:`-` Lido withdrawals and Venice staking withdrawals that are waiting for a claim now count towards balances. A chip next to the protocol opens each withdrawal request with its status and date, the accounts that need to claim and a link to the claim page, and turns green once a request can be claimed.
* :feature:`12889` Everything that needs your attention now lives in one place: a new action center next to the notification bell. It lists, by area, history events waiting for review, accounting rules that conflict with their remote version, missing API keys and indexers, expired Gnosis Pay and Monerium sessions, a premium key that no longer works, a Gnosis Pay Safe left untracked by its migration, Binance accounts with no market pairs selected, unmapped exchange assets, assets missing a price, Solana tokens to migrate by hand, and how long ago history was last synced. Each row opens the place to fix it from any page, or acts in place, such as syncing history or decoding transactions, and goes away once its cause is fixed. The badge counts only what is new since you last opened it. A row can be snoozed for a week, or until it grows, or muted until you unmute it, and both stay hidden unless you show them with the filters next to Re-scan. The history sync bar moves from the dashboard into the action center, dismissing it lasts until your history changes, and the "Dismissal threshold" setting under Settings -> Interface is removed. These items no longer pile up as notifications, the bell only shows a dot for new messages, and a failed asset search is shown where you typed.
* :feature:`10259` Dogecoin addresses can now be tracked under Accounts, with their DOGE balances. The balances are queried from SoChain, or from Dogechain when SoChain can't answer. Neither needs an API key.
* :bug:`13247` The asset amount and value graph now shows liabilities. Debt is drawn as a dashed line below zero next to your holdings.
* :bug:`-` Exporting accounting rules in the browser no longer downloads a file containing only ``false`` when the export fails.
* :bug:`-` Logging out no longer resets preferences kept on this device. The login screen now stays in your language instead of switching to English, the pinned panel keeps its width, the remembered WalletConnect wallet is kept, and newly detected tokens your own limits keep are no longer deleted.
* :bug:`-` Going back (Alt+Left, or Cmd+Left on macOS) while a dialog, the action center or the navigation drawer is open now closes it instead of leaving the page underneath. Before, it skipped every open dialog at once and landed on whatever page was visited earlier.
* :feature:`13289` The asset amount and value graph on the statistics page now says it shows your own holdings: the picker lists "Your assets" and the tooltip reads "Your ETH holdings" and "Value of your holdings". The footer gives the date the asset's data starts on and a toggle between snapshots and historical events as the data source, with a hint on getting more history and a link to the history events.
* :feature:`-` The transaction decoding status dialog is removed from the history page menu, since the task centre already shows decoding progress by chain. Redecoding everything stays available from the redecode button above the events table.
* :feature:`-` Premium database backups now show up in the task centre, including the automatic ones rotki runs in the background, so their progress and the reason a backup failed sit with the rest of the background work. The sync menu's buttons are now called Back up and Restore, and confirming either one happens inside the menu.
* :bug:`-` When the selected month has no upcoming events, the calendar's upcoming events list now keeps to the selected accounts instead of showing events for every account.
* :bug:`-` The dates under the dashboard net value graph no longer draw on top of each other. Every date now names its month, for example "Jul 17" instead of "17".
* :feature:`-` rotki is now available in Turkish. Pick Türkçe in the language selector on the login screen or under Settings > Interface-only.
* :bug:`-` When the asset database update fails during login, the login screen now shows the reason the backend gave instead of a generic sentence. Failures such as a backup that could not be created, RPC nodes that could not connect or history mappings that could not load are now filed as errors in the notification area instead of as information.
* :feature:`-` Backend errors and warnings are now grouped in the notification area by what went wrong and where, for example every unreadable kucoin balance in one entry with a count, and titled accordingly. Rejected API keys now pop up with a link to the keys that need replacing.
* :bug:`-` rotki now reconnects to the backend after the backend closes a connection that fell too far behind. Before, the window stayed disconnected for the rest of the session and missed live progress.
* :feature:`-` Messages the backend sends while no rotki window is connected, such as the result of a CSV import or a newly detected token, now show up once a window connects, dated when they happened. Before, most of them were lost. A failure that keeps repeating is kept once with a count, so it can no longer push out the rest.
* :feature:`7719` rotki can now log you out after a period of inactivity, so your data is not left open on an unattended machine. Turn it on and pick the number of minutes under Settings > Account > Security. It is off by default. Logging out stops everything rotki runs in the background until you log in again, and a password saved for auto-login is removed so that rotki cannot unlock the profile again by itself.
* :feature:`-` On all desktop platforms, the tray menu now shows the rotki version, adds links to sponsor rotki, join Discord and follow rotki on X, and labels the quit action "Quit rotki".
* :feature:`-` The staking page now has Solana and Hyperliquid sections. Each shows the staked amount, split into stake accounts for Solana and into delegated, undelegated and pending withdrawal HYPE for Hyperliquid, together with its staking events.
* :bug:`-` On macOS, left-clicking the tray icon now only toggles the window instead of also opening the tray menu.
* :bug:`13182` Bitcoin transaction refreshes no longer skip transactions when a new block arrives while addresses are still being queried.
* :bug:`-` Deleting an xpub now only removes that xpub from the accounts table. Before, the same xpub added with another derivation path, and the addresses derived from it, also disappeared until the next reload.
* :bug:`-` Deleting a Bitcoin address tracked on both Bitcoin and Bitcoin Cash from every chain at once now works. Before, the delete failed and the address stayed on both chains.
* :feature:`-` Detecting EVM accounts no longer raises a notification for every chain an address was added on. The accounts table instead rings the chains detection added and marks the row "New", with a tooltip naming those chains; clicking the mark dismisses it, and it also clears when you log out. After a run, the Detect EVM accounts button briefly says how many chains it added, or that it found none.
* :bug:`-` Looking up a historic or daily price no longer disables the price refresh buttons and puts every price on the balances pages and the dashboard in a loading state. Only an actual refresh of current prices does that now.
* :bug:`-` A failed premium database sync now says why it failed. Before, the error notification had an empty description.
* :feature:`13203` Adding accounts now reports its outcome in the task centre instead of a toast per address. Adding one address or many shows one row per address, with the chains it is now tracked on, and a bulk add or a CSV import groups them under one row. An address with no activity on any EVM chain, which rotki does not track, is marked as needing attention and stays until dismissed, with a button that opens the add dialog to track it on a chain of your choice. Rows of an import that are already tracked are listed as such, and the import's progress bar and completion message are gone.
* :bug:`-` The full-value tooltip of an amount now shows at most 27 decimals, ending in "…" when the value has more, instead of dozens of digits for values such as fiat totals. Clicking still copies the exact value.
* :bug:`13181` Mining rewards paid directly to your Bitcoin and Bitcoin Cash addresses are now decoded from coinbase transactions. Before, the coinbase input could not be deserialized and the whole transaction was skipped, so freshly synced rewards never showed up in your history.
* :bug:`-` The history events page now reloads its table once when a history refresh finishes. Before, it reloaded it up to three times in a row, along with the list of locations.
* :feature:`13316` HYPE you stake on Hyperliquid now counts towards your balances, including HYPE waiting to be unstaked. Your staking rewards, delegations and moves between spot and staking also appear in your history.
* :feature:`-` Resolving several internal transaction conflicts at once now shows its progress in the task centre, with each transaction listed under it, instead of updating a notification after every conflict. Closing the conflicts dialog no longer hides how far it got, and a run where some conflicts failed is marked as such in the task centre.
* :bug:`-` Refreshing your blockchain balances while a history sync is running now starts right away. Before, the refresh waited for the whole sync to finish.
* :feature:`-` Tables across the app are easier to read. Rows keep an even height whatever they hold, the sorted column stands out in the header, and the pagination reads as "1–10 of 13". A table that is refreshing dims its rows until the new ones arrive, and an expanded row holding a wide table no longer pushes the whole page sideways.
* :feature:`-` A new task centre in the corner of the window shows what rotki is working on, such as balance refreshes, history syncs, decoding and reports, and why queued work is still waiting. It opens when you start a job and folds away once the work is done, staying open if something failed. A failed query shows what went wrong in its row, with a retry button when trying again can help, or a link to the page where a rejected key is fixed, instead of a popup. The summary shown when work finishes can be turned off under Settings -> Interface.
* :feature:`10972` Bitcoin transactions are now also queried from a custom mempool API endpoint, so users running their own mempool instance get their transaction history without sharing their addresses with a third-party explorer.
* :feature:`13164` Aztec staking activity is now shown clearly in your history, including provider stakes, governance registration and delegation changes, and staking rewards. Staked AZTEC and undistributed rewards are also included in your portfolio balances.
* :feature:`-` The dashboard tables are easier to scan. Titles show how many rows each table holds, column headers are smaller and quieter, and a table short enough to fit on one page at any rows-per-page setting shows no pagination. A table that fits on one page only because rows per page was raised keeps its pagination, so the setting can be lowered again. The search field appears once a table has more than ten rows. NFTs and liquidity pools can now be refreshed from the "Refresh one source" menu next to the total, which replaces their separate refresh buttons. LP tokens show their pair above the pool type, and an asset whose name only repeats its symbol, such as ETH, shows it once.
* :feature:`-` The dashboard now shows where your net worth is held. Next to the total, a bar and legend split it between blockchain accounts, exchanges, banks, manual balances and NFTs, with liabilities underneath, and a strip of location tiles replaces the per-category summary cards. Picking a source in the legend narrows the tiles to it, and a place you hold through several sources, such as an exchange with manual balances recorded against it, shows as one tile. On a new account, an "Add a source" button there leads to adding an address, an exchange, a bank or a manual balance. A single Refresh button next to the total now queries every source and then prices, and its menu can redetect tokens first, refresh only prices, or refresh one source.
* :bug:`-` Refreshing balances from the dashboard now works in every language. Before, the refresh button on the exchange summary card did nothing in French, Chinese and Russian, and the one on the blockchain card did nothing in Chinese and Russian.
* :feature:`13142` Docker users can now keep health checks from trusted external monitoring services out of access logs.
* :feature:`13141` Docker users can now view rotki logs through ``docker logs`` or ``kubectl logs`` without managing separate log files. File logging remains the default.
* :feature:`-` Qonto business accounts can now be connected to rotki under API Keys -> Banks, using an API key. Balances are pulled directly from Qonto into your net worth and the full transaction history into your history.
* :feature:`13104` Birdeye can now be used as a current and historical price oracle. It prices Solana and EVM tokens by address, which helps with meme coins the other oracles do not know, and needs a Birdeye API key set under API Keys -> External Services.
* :bug:`-` Pressing save in a form now moves the cursor to the first field that needs fixing. In a long form that field is often off screen, or inside a collapsed section, so a save the form rejected could look like a save that did nothing at all.
* :feature:`12640` An Infura, Alchemy or QuickNode key can now be put on every chain the provider serves in one go. Add an RPC node as usual, and when the endpoint is one of theirs rotki offers to add the same key to the other chains: it works out each chain's address for it, connects them one by one and keeps those that answer, telling you per chain what happened. Chains the provider does not serve, and those already using the key, are named and left alone, and the nodes added this way can be removed again in one action. Where a provider needs the network switched on for the key, as Infura and QuickNode do, you are told before anything is added.
* :bug:`-` Adding an RPC node, or reconnecting one, now tells you when the node could not be connected. The failure was dropped silently, so a node that never answered looked like it had been added and simply went unused.
* :bug:`13071` Database backups can now be deleted immediately after downloading on Windows, and temporary export files are cleaned up after downloads finish.
* :feature:`13121` 0x router is now supported in Robinhood chain.
* :feature:`13033` You can now stop rotki querying an account from the accounts table itself, on one of its chains or on all of them, instead of having to remember the address and find it again in the chain settings. The chains that are skipped are marked on the account's row.
* :feature:`-` Ink is now a supported EVM chain. Balances and transactions can be tracked on it.
* :feature:`13050` Robinhood Chain is now a supported EVM chain. Balances and transactions can be tracked on it. Transaction history on it needs a Blockscout API key.
* :feature:`9106` Ink Chain is now a supported EVM chain. Balances and transactions can be tracked on it. Transaction history on it needs a Blockscout API key.
* :feature:`1981` Deposits to and withdrawals from the 1inch Liquidity Protocol and Mooniswap pools are now decoded.
* :feature:`1988` Transactions going through the zerion SDK router are now understood properly.
* :feature:`-` Flying Tulip activity is now decoded on Ethereum: ftUSD mints and redemptions, sftUSD staking with its FT reward claims, lending deposits, withdrawals, borrows and repayments, and ftPUT invests, divests and FT withdrawals. Open lending positions, outstanding debt and claimable staking rewards are also included in your on-chain balances. The lending market is also supported on BNB Smart Chain.
* :feature:`6206` A deposit or withdrawal on an exchange whose counterpart is not tracked can now be marked as income or payment.
* :feature:`12914` Beets pool joins and exits on Sonic are now decoded, and gauge balances for Beets v2 and v3 pools are queried.
* :feature:`9110` Sonic is now a fully supported EVM chain. Transactions and balances can be tracked on it.
* :feature:`13089` Venice.ai is now supported. VVV, sVVV and DIEM balances will be queried and events involving VVV and DIEM are now decoded.
* :bug:`13939` Balance snapshots now use the global NFT setting so the snapshot list and graph no longer subtract NFT values twice. If you saved a snapshot in rotki 1.44.0 through 1.44.3 with "Exclude NFTs from net worth" checked, open it under Statistics > Snapshots and save the proposed correction. If the editor reports a mismatch, reconcile the location totals before saving.
* :bug:`-` Balancer and Aura pool tokens are now priced from the pools' on-chain balances, since the Balancer API stopped working after the protocol's wind-down. Before, they showed no value and every balance refresh waited for the API to time out.
* :bug:`-` Jupiter Lend collateral and debt balances are queried through the current Borrow API, and users who only hold Earn vault tokens no longer get a misleading missing API key notification.
* :bug:`13907` Balance snapshots that rotki takes on its schedule now show up in the dashboard graph and the snapshot list while the app is open. Before, they only appeared after a restart.
* :bug:`13509` The history sync panel no longer shows the chains count and the rows of failed chains in green when some chains failed to be queried.
* :bug:`-` Marking a token as spam no longer fails for tokens of chains that rotki does not track accounts in, such as Linea.
* :bug:`-` When the rotki server rejects a premium API key, rotki now shows the reason the server gave instead of "Failed to contact rotki server", which read like a network problem.
* :bug:`-` Debug logs no longer contain premium API keys, exchange and external service API keys, Monerium tokens, API keys in the URLs of RPC nodes or the password given when changing it. These are now redacted in logged requests and responses, as the login password already was.
* :bug:`-` Hyperliquid transaction queries no longer try the discontinued Hyperscan (Blockscout) API. Etherscan is now the only Hyperliquid indexer, existing Hyperliquid indexer settings are migrated automatically, and Hyperliquid explorer links now open on HyperEVMScan (hyperevmscan.io).
* :bug:`-` Newly detected NFTs now link to the block explorer for their contract address and for the transaction they were seen in. Before, both only offered a copy button.
* :bug:`13818` Bybit EU (bybit.eu) accounts can now be connected by choosing the EEA region when adding or editing a Bybit API key.
* :bug:`-` Transactions containing Lido stETH and wstETH withdrawal request and claims are now properly decoded in rotki.
* :bug:`-` Bridging xDAI from Gnosis chain to Ethereum is now decoded as a bridge transfer and matched with the DAI that arrives on Ethereum. Before, such transfers were shown as a plain spend.
* :bug:`-` Several exchange deposits or withdrawals matched with events of the same transaction are now each shown with their own matched onchain event. Before, one of them was shown with all the onchain events and the others were missing from the history view.
* :bug:`-` ParaSwap swaps from 2021, which use an older version of the swap event, are now decoded properly instead of being missed or only partly decoded.
* :bug:`-` In the desktop app, a website open in your browser can no longer read or change your rotki data by addressing the backend services directly, receive the app's notifications, or log the asset service out. A page served by another program on your computer can no longer use the backend either. Uploaded icons and imports are now always saved inside rotki's temporary folder.
* :bug:`-` Renaming an EVM account that is tracked on a single chain will now show the new name in the accounts table, even if the account previously had a name applying to all EVM chains.
* :bug:`13779` Uphold CSV imports now skip transactions that did not complete. Crypto sent out of Uphold as a different asset, such as BAT sent as LTC, is now also recorded as a withdrawal.
* :bug:`-` When editing a history event, deposits and withdrawals are now offered as CEX deposit or CEX withdrawal for exchange locations and as account deposit or withdrawal elsewhere, matching how the event is shown. Before, picking CEX deposit or CEX withdrawal was ignored.
* :bug:`13758` When editing a history event, you can now pick the exact type and subtype of actions that cover several, such as a receive versus a wrapped-token receive. The stored type and subtype are shown in the edit dialog. Picking Receive now stores a plain receive instead of a wrapped-token receive.
* :bug:`-` Velora (ParaSwap) swaps from delegated wallets are now decoded when the wallet sends the input token directly to the swap executor.
* :bug:`-` Ethereum balances no longer fail to load for accounts with a leveraged crvUSD loan that used ETH as collateral. Curve loan collateral is also no longer queried as a Curve gauge.
* :bug:`-` NFT balances no longer spend half a minute retrying and then fail when no OpenSea API key is set. OpenSea now needs your own key, which can be added in the API keys settings.
* :bug:`-` The ETH staking page no longer takes minutes to load while querying block productions.
* :bug:`-` Redecoding transactions on one EVM chain no longer marks already decoded transactions on other EVM chains as undecoded.
* :bug:`-` In the desktop app, a website open in your browser can no longer make rotki delete files from the system temp directory, or write a balance snapshot or PnL report export into a folder of its choosing.
* :bug:`-` Polkadot and Kusama balances no longer come out wrong or fail to load when both chains are queried at the same time.
* :bug:`-` Curve CryptoSwap v1 (Tricrypto) pool deposits, withdrawals (including via zap contracts), and swaps, as well as 3-asset and Stableswap-NG imbalanced withdrawals, are now properly decoded.
* :bug:`-` Historical prices of asset collection members, such as MATIC, now use the member's own price when the collection's main asset has no price at that time, instead of treating the member as unpriced.
* :bug:`13691` Re-importing a rotki generic events CSV no longer duplicates events, and identical rows in one generic CSV are no longer merged.
* :bug:`-` GnosisDAO treasury redemption deposits are now shown as leaving the wallet and the claimed treasury payouts as entering it.
* :bug:`-` Hop bridge transfers sent from an L2 now record the amount that actually left the wallet and a correctly sized bonder fee. Before, a 6-decimal token such as USDC got a near-zero fee, and transfers through the Hop AMM wrapper recorded the bridged hToken amount instead of the wallet debit.
* :bug:`-` Jupiter Lend collateral deposits on Solana are now counted as moving from the wallet into Jupiter, and collateral withdrawals as moving back.
* :bug:`-`  Aave withdrawals sent to a different tracked address are now shown as received transfers for the recipient instead of withdrawals from the recipient's Aave position.
* :bug:`-` The history sync banner no longer reports that synchronization is complete while long-running work such as refreshing Ethereum block production is still running.
* :bug:`-` Saving a custom indexer order for one chain no longer makes the other chains ignore their own default order. Scroll and Gnosis use Blockscout first again, so account detection and transaction queries no longer fail an Etherscan request for Scroll, which Etherscan does not support. If Etherscan does not support a chain at all, rotki no longer asks for a paid Etherscan API key for it.
* :bug:`-` API keys of Etherscan, Blockscout, Routescan, Cryptocompare and Helius are no longer written to the logs or included in error messages, so logs can be shared when reporting an issue without leaking them.
* :release:`1.44.3 <2026-11-11>`
* :bug:`-` Restoring a premium backup while creating an account now keeps the settings chosen at account creation, such as the usage analytics choice, instead of replacing them with the ones in the backup.
* :bug:`13640` Compound v3 liquidations are now properly decoded, showing the seized collateral and the repaid debt.
* :bug:`-` Fiat exchange rates will be queried properly again. Frankfurter (ECB rates) is now used as a fallback source for fiat exchange rates.
* :bug:`13643` Curve lend repay events should no longer decode borrowed-token refunds as protocol withdrawals.
* :bug:`13640` Native ETH and POL collateral deposits into and withdrawals from Compound v3 through the bulker now show the wrapping to WETH/WPOL. Existing transactions are redecoded automatically.
* :bug:`13642` CoW Swap trades no longer get a duplicate fee event when the same settlement contains an identical trade of an untracked address.
* :bug:`13513` When premium is turned off because the plan's device limit is reached, rotki now points to where you can remove devices you no longer use, both on login and in the notification shown while running.
* :bug:`-` Morpho Blue collateral, lending positions and debt are now shown on every supported chain and include accrued interest. Previously, Morpho Blue balances were only queried on Base and were reconstructed from historical principal amounts.
* :bug:`-` Transactions involving a token whose contract fails every details query, such as some spam tokens, are now decoded again instead of staying undecoded forever.
* :bug:`13418` Logging out now waits for a running premium database restore to finish instead of risking interruption while the local database is being replaced.
* :bug:`-` Uniswap on-chain prices for tokens that need a route through three pools are no longer wrong when the middle pool lists its tokens in the opposite order.
* :bug:`-` The accounting rule status of history events is now updated right after the rules change. Before, an event could keep showing a missing rule after adding a rule without a counterparty that applies to it, or after resetting the rules, solving rule conflicts or receiving rule updates from the data repo, until rotki was restarted.
* :bug:`-` A failed accounting rules import no longer leaves rules that were processed before the error partially imported.
* :bug:`13562` Pending Lido CSM rewards no longer drop out of the balance when an unrelated metrics call fails, and a balance query downloads the rewards tree only once.
* :bug:`13354` Generating a PnL report while another one is running is now refused instead of corrupting both, and a cancelled report no longer stays in the reports list as an empty entry. The report progress no longer goes past 100%.
* :bug:`13530` The desktop app's local API now only answers requests addressed to ``localhost``, ``127.0.0.1`` or ``[::1]``, so a web page cannot reach it through DNS rebinding. Docker is unchanged.
* :bug:`-` Lido CSM node operator metrics refresh again after the CSM v3 upgrade, and pending rewards are no longer shown as zero. Operators on the new Identified DVT Cluster curve are labelled as such, and permissionless and early adopter operators are no longer labelled as each other.
* :bug:`13531` Web pages on other sites can no longer import files or change data in an unlocked account by sending forms to the local API. Requests that change data are now refused unless they come from the rotki app itself or a configured CORS origin. Docker users behind a reverse proxy need it to forward the original ``Host`` header (for nginx, ``proxy_set_header Host $http_host;``, which keeps the port), otherwise logging in and saving changes are refused.
* :bug:`-` The backend API now only accepts cross-origin requests from origins that fully match its configured CORS patterns. Lookalike domains such as ``localhost.example.com`` and pages of other desktop apps are no longer allowed to read API responses. ``--api-cors`` entries are plain patterns where only ``*`` is a wildcard, so an entry written as a regular expression needs to be rewritten (a warning is logged for it).
* :bug:`13546` Reverting contract calls now stop after confirmation from two distinct RPC endpoints instead of retrying every node. Rate limits and missing chain data still fall back to other nodes or indexers, and known gas-limit errors still allow multicalls to retry with smaller chunks.
* :bug:`13442` A failed premium database backup upload no longer leaves an unencrypted copy of the database in the temporary directory.
* :bug:`13561` Lido CSM rewards now load more reliably and keep their last known value when unavailable. You can also set a custom IPFS gateway in general settings.
* :bug:`13443` With premium sync enabled, the server backup is now replaced at the next automatic upload after a password change.
* :bug:`-` Fixed missing profile images for ENS names migrated to v2.
* :bug:`13520` Disabling balance queries for a chain now removes its stale last refresh time even when a refresh is already running. Excluding individual Ethereum staking validators preserves enabled validators' cached balances. API balance reads no longer trigger repeated refreshes when Ethereum staking queries are fully disabled.
* :bug:`13514` Profit and loss reports no longer crash while refreshing Kraken history containing two receive or two spend ledger entries with the same transaction reference.
* :bug:`13463` Repeated current price queries no longer ask DeFiLlama again for assets it has just confirmed it cannot price.
* :bug:`13508` Solana v1 transactions are now included in transaction history. Previously skipped transactions are recovered during the next Solana transaction refresh.
* :feature:`-` ENS v2 account creation and the migration of ENS names from v1 to v2 are now properly decoded.

* :release:`1.44.2 <2026-10-22>`
* :bug:`-` rotki now uses updated certificate trust lists that no longer trust the eMudhra certificate authorities affected by the key compromise announced on 20 October 2026, so certificates issued with those keys are no longer accepted.
* :bug:`-` When restoring the premium database backup fails while creating an account, for example because of a wrong password, this device is no longer left registered to your premium account, where it took up one of the devices your plan allows. The error now says that the password cannot unlock the backup, instead of pointing at the API keys.
* :bug:`-` The folders rotki sets aside after a failed login or account creation are no longer listed as profiles on the login screen. New profile names cannot start with ``auto_backup_``.
* :bug:`13288` The asset picker of the statistics graph now opens on the assets you own, largest holdings first, and filters them as you type. Before, it stayed empty until you typed, and an asset you own, such as USDC, could be missing from the results.
* :bug:`-` Re-pulling Hyperliquid Core history now says how many events were re-pulled. Before, it said that no transactions were re-pulled even when events were found.
* :bug:`-` Balance queries no longer ask the price oracles for the same token several times at once, and no longer spend Alchemy requests on NFT prices that Alchemy cannot provide, so balances load faster and hit rate limits less often.
* :bug:`-` Refreshing transactions now needs about half as many block lookups through the indexers, so rate limits are hit less often.
* :bug:`-` ENS avatars are now looked up through your connected nodes first. Before, every lookup went through Etherscan, using up its rate limit.
* :bug:`-` A failed manual upload or download of the premium database backup now says why it failed, for example that the database is bigger than your plan allows, that your plan does not include backups or that there is no backup on the server. Before, an empty error dialog was shown. A database that is too big for your plan is now detected while it is compressed, instead of after uploading it.
* :bug:`13399` Fixed NFTs appearing twice in balances or remaining after being sold or transferred.
* :bug:`13340` After you disable the NFT module, the NFTs that token detection found for your accounts show up in balances and snapshots again, and an NFT you gave a manual price in the module keeps that price. Before, disabling the module hid them until it was turned back on.
* :feature:`-` Calendar reminders are now created for SafeNet staking withdrawals that have been initiated but not claimed yet, set to the moment they can be claimed. The reminder is removed once the withdrawal is claimed.
* :feature:`-` Initiating a withdrawal from SafeNet staking is now decoded as an informational event. Before, the transaction only showed the gas spend. Redecode your SafeNet transactions to pick up the withdrawals you already initiated.
* :bug:`-` The date format help now says that ``%I`` shows the 12-hour clock hour with a leading zero and ``%-I`` without one. Before, the two descriptions were swapped.
* :feature:`-` Bonds, ETFs and Collectibles are now available as locations, for manual balances, balance snapshots and manually added history events.
* :bug:`13345` ZKSync Lite transaction history is now fully fetched for every tracked address. Before, an address could be skipped when another tracked address had a newer transaction, leaving its older transactions and events missing.
* :bug:`13295` NFTs that the NFT module does not report now show up in balances and snapshots when another NFT of the same collection is reported.
* :bug:`-` Spot sends between Hyperliquid accounts are now included in the history, together with the fee paid by the sender. A send between two of your tracked accounts is shown as a transfer.
* :bug:`-` Account detection now also checks Hyperliquid Core, both in the daily autodetection and when adding an address to all EVM chains. Before, only HyperEVM activity was checked, so accounts active only on Hyperliquid Core were not detected.
* :bug:`-` When checking an address for activity on a chain fails due to a temporary error such as a rate limit or a timeout, only the failed checks are retried after an hour. Before, they were only checked again in the next daily detection.
* :bug:`13329` Jupiter swaps from native SOL that fund the temporary wrapped SOL account in a single transfer no longer count the swapped SOL twice. Before, the funding transfer was kept as an extra SOL spend next to the swap.
* :bug:`-` Forcing a download of the premium database backup no longer leaves a corrupted database that fails to open at the next login. Once a download starts it always ends by logging you out, also when it fails before the local database was replaced, for example when there is no backup on the server or it was made with a different password.
* :bug:`-` Loading Ethereum withdrawals through Blockscout works again with Blockscout v12 instances. Before, the changed pagination of v12 made the withdrawals query fail.
* :bug:`13285` Token transfers seen while the nodes could not be reached are no longer lost. Their transactions are left undecoded and decoded again automatically once the token details can be queried. Tokens that were saved with their identifier as name, because their details could not be queried, now get their details fetched again in the background. If the decimals turn out to be different, you are asked to redecode the token's transactions.
* :bug:`-` Hyperliquid Core history is no longer cut off after the first page of entries, and all funding payments are now saved instead of just one. History is refetched once after upgrading to recover what was missing.
* :bug:`-` NFTs of a collection with no floor price on OpenSea now show up in the NFT gallery and NFT balances. Before, every NFT of such a collection was skipped, and an account that only held such NFTs did not appear at all.
* :bug:`-` Leveraged Curve crvUSD loans on markets with WETH collateral no longer fail to decode.
* :bug:`13393` Premium backups now use stronger encryption. Upgrade every device that syncs: older versions cannot restore backups made by this version.
* :bug:`13356` Redecoding Monerium or Gnosis Pay transactions while signed out now asks you to sign in, or to sign in again if your session expired, instead of showing a misleading missing API key warning. It is only shown when there are events that signing in would add details to.
* :bug:`13278` Choosing Email in the Report an Issue dialog now opens your mail client in the desktop app. Before, the dialog closed without opening anything and the title and description you typed were lost. If an option cannot be opened, the dialog now stays open with your report and says so.
* :release:`1.44.1 <2026-10-02>`
* :bug:`-` Asset icons that were downloaded after an earlier failed lookup are shown again. Before, the empty file left by the failed lookup could hide the downloaded icon, and a lookup that failed only due to rate limiting marked the icon as missing for 12 hours.
* :bug:`-` Logging out while balances are still loading after login, then logging back in, no longer leaves "All balances" running with no end. Before, the new session never queried all balances, so that day's balance snapshot was not saved.
* :bug:`-` Logging out while prices are still loading no longer shows "Fetching prices" errors after logging back in, and no longer leaves price refreshes stuck in the new session.
* :bug:`-` BitMEX API support is removed since the exchange has shut down and its API is no longer available. Existing BitMEX history is kept and BitMEX wallet history CSV files can still be imported.
* :bug:`-` A snapshot whose locations and net value were lowered by hand while a mispriced token stayed in its balances can now be fixed in one step: the "Totals do not match" warning names the token and offers to remove it. Before, every balance stayed locked until the value was put back into a location, and for a spam token the graph plotted that snapshot far below zero. The snapshot editor's line about excluded ignored assets can now also show them.
* :bug:`-` Percentages in the snapshot editor now stop at 1,000,000% instead of printing thirty digits or exponent notation.
* :bug:`-` Splitting a balance's removal across locations in the snapshot editor now offers a Fill action per location, so a mispriced value spread over several locations no longer has to be typed out digit by digit. Reconciling a snapshot's totals no longer offers a location the difference would push below zero.
* :bug:`-` A failed purge, image cache clear or protocol data refresh under Settings > Database > Manage Data now says that it failed and why. Before, Purge Data reported "Data was successfully deleted" even though nothing was removed, Refresh protocol data said "Protocol data was successfully cleared" while a separate notification reported the failure, and Purge Images Cache stopped at "failed:".
* :bug:`-` A snapshot's change since the previous one, and the warning about a large change, now compare both snapshots the same way. Before, an ignored spam token could turn a small change into a warning of over 1,900%.
* :bug:`-` The snapshot editor's net worth now matches the snapshot list and the graph, which leave out ignored assets (and NFTs when your NFT settings exclude them), and says how much it excludes. Before, a snapshot with an ignored spam token could read 60,000 in the list and 1,313,200 once opened.
* :bug:`-` In the snapshot editor, "Show spam" alone now reveals spam balances. Before, they also needed "Show ignored". The hidden-rows chip now says why rows are hidden and reveals them when clicked, and the balances total says when it includes hidden rows.
* :bug:`-` The snapshot editor no longer preselects the largest location under "Absorb difference into", and "Reconcile locations" stays disabled until you pick one. With a high-value spam token the largest location is usually the one where the difference does not belong.
* :bug:`-` The snapshot editor's "Totals do not match" warning no longer suggests setting the total to the balances sum, an action it does not offer.
* :bug:`-` Moving to another snapshot in the editor no longer keeps the location picked on the previous one to absorb a totals difference.
* :bug:`-` A snapshot whose stored total no longer matches its balances, while its location totals still add up to them, now opens with the corrected total as an unsaved change, so it can be saved. Before, the editor showed the corrected value with Save disabled, and the snapshot list, the graph and the next snapshot's change kept the old total.
* :bug:`-` The history events table now refreshes after a change made while it was already reloading, such as matching an event. Before, that change was not shown until the next refresh.
* :bug:`-` The transaction decoding status no longer clears its list of undecoded transactions when a decode finishes, which made it read as though everything had been decoded.
* :bug:`-` Starting a profit and loss report or a debug export while one is already running no longer leaves a progress check running afterwards.
* :bug:`-` Adding an account on a chain queried from Blockscout first (by default Optimism, Base, Gnosis and Scroll) now warns when no Blockscout API key is set. The Optimism, Base and Gnosis indexer settings say they need a Blockscout key or a paid Etherscan key.
* :bug:`-` Optimism transaction queries no longer try Routescan after the service dropped support for the chain. When free indexers cannot serve Optimism, Base or Gnosis, rotki now offers a free Blockscout API key before suggesting paid Etherscan access.
* :bug:`13216` rotki starts again on macOS 12 (Monterey) and 13 (Ventura). Since 1.44.0 the backend failed to start there with a numpy "Symbol not found" error.
* :bug:`13220` When etherscan asks rotki to split a long transaction query into smaller ones, the progress of each part is now saved. Before, only the first part was recorded, so an interrupted first sync of a busy address downloaded most of its history again, and the logs showed "Gap detected" errors.
* :bug:`-` A configured beacon node that does not answer no longer blocks login for minutes. The connection check is now a single attempt, so rotki falls back to beaconcha.in quickly.
* :bug:`13226` Tokens received in older transactions that are decoded later, such as Uniswap v4 positions, now show up in balances right after decoding, without needing to re-detect tokens. To avoid caching spam, this covers tokens received from protocols or in transactions sent by your own accounts. NFTs are only added if you still own them.
* :bug:`-` Deleting every event of a transaction now offers Cancel, Exclude from Accounting and Delete Transaction as separate choices. Before, the button meant to exclude the transaction read "Cancel", so cancelling, or pressing Escape, led to the exclusion prompt instead of closing. The rotki Premium device limit warning now reads "Dismiss" instead of "Cancel".
* :bug:`-` Adding an account on a chain that queries Etherscan first no longer claims a Blockscout API key is needed when an Etherscan key is already set.
* :bug:`-` Velo/Aero gauges will now be refreshed properly.
* :bug:`-` All rows of a snapshot's Locations drawer and every entry of the Help & Support sidebar can be reached again on smaller windows. The transaction decoding status, protocol cache updates status and Select Matching Event dialogs now scroll only their table, keeping their buttons in view, and the accounting rule and asset update conflict dialogs keep their "Keep All Local" and "Keep All Remote" buttons visible while the list scrolls.
* :bug:`-` The internal transaction conflicts table scrolls again when pinned to the sidebar, where rows below the bottom of the panel could not be reached. In its dialog only the table scrolls now, so the tabs, filter and Close button stay in view.
* :bug:`-` All cases of Hedgey vesting claims should now be decoded properly.
* :bug:`-` Using lowercase EVM address in the history event address filter should now work properly.
* :bug:`-` Optimism internal transaction queries spanning the Bedrock upgrade now fetch post-Bedrock transactions even when pre-Bedrock data is unavailable.
* :bug:`-` When deleting ETH staking validators fails, they now stay in the validators table instead of disappearing from it while rotki still tracks them.
* :bug:`-` Detecting tokens no longer causes native asset balances, such as ETH, to disappear from cached balances.
* :bug:`-` Turning syncing back on for one exchange under API Keys -> Exchanges no longer turns it back on for every exchange you paused after it.
* :bug:`-` Updates to the default RPC node lists now take effect immediately, so newly added nodes can be used without logging out and back in.
* :bug:`-` Failed remote data updates no longer block other updates and are retried.
* :bug:`13218` Refreshing transaction history on Optimism, Base and Scroll now avoids redundant L1 fee requests when receipts already contain the fee.
* :bug:`-` Pasting a date into a date and time field, such as the one in the add event form, now works when the text leaves out the seconds or milliseconds, uses ISO format, carries a timezone, or is a unix timestamp. Text that is not a date shows a message instead of doing nothing.
* :bug:`-` Profit and loss reports no longer show a misleading missing accounting rule warning for trade receive events when the spent asset is ignored.
* :bug:`-` Clicking an amount to copy it now copies the full decimal number, such as ``0.000000001``, instead of scientific notation like ``1e-9`` for very small or very large amounts.
* :bug:`-` Correctly decode temporary SOL wrapping and unwrapping in Jupiter swaps, avoiding duplicate transfers and reporting the swap and fees in SOL instead of WSOL.
* :bug:`-` The description of the Spam action in the event form's action picker no longer claims such events are ignored in accounting. They are counted like any other receive.
* :bug:`-` Undelegating, withdrawing and bridging GRT back to Ethereum through a The Graph vesting contract on Arbitrum One are now decoded for the tracked beneficiary instead of showing up as gas-only transactions.
* :feature:`-` rotki now tells you when a chain's transactions can not be queried because a paid Etherscan API key is required, and queries Etherscan first on such chains when a paid key is configured.
* :bug:`13090` Aerodrome and Velodrome liquidity additions and removals made with ETH are now properly decoded, and Aerodrome/Velodrome Slipstream concentrated liquidity swaps and positions are now supported and gauge and staking and CL position balances are recognized
* :bug:`-` The chain picker now lists the chains alphabetically instead of in the order the backend happens to return them, so a chain can be found by scrolling to where its name belongs. "All Supported Chains" stays at the top, and it can now be found by typing any part of its name, where before only "all" matched it.
* :bug:`-` A price source that stops answering is now set aside after its first timeout and checked with a quick probe before it is used again.
* :bug:`-` Hovering the time in the dashboard's "The last event query completed ..." message no longer turns the cursor into a question mark.
* :bug:`-` Coinbase conversions no longer get a made-up fee consisting of the difference between the two legs' fiat valuations.
* :bug:`-` Removing a Coinbase, Bitstamp or Binance connection now forgets how far its history had been queried, renaming one carries that progress over to the new name, and a connection added under the name of a previously removed one starts querying from scratch.
* :bug:`-` Swaps through any newer 0x Settler deployment are now decoded, including any future ones.
* :bug:`12795` When every RPC node of one chain fails, blockchain balances of the other chains are no longer discarded from balance snapshot.
* :bug:`13034` Withdrawals from a validator whose withdrawal address you do not track no longer show up in your history or count as staking income.
* :bug:`-` Across and CCTP bridges involving Solana are now decoded, and their Solana and EVM history events are matched as the two sides of the same bridge transfer.
* :bug:`-` Claiming your Safenet staking rewards is now recorded as a staking reward.
* :bug:`13027` Adding an ETH2 validator by index or public key works again. Since 1.44.0 the Add Account button on the validators tab opened the generic blockchain account form instead of the validator form, and saving from it did nothing, so a validator that was not picked up automatically from its deposit could not be added at all.
* :bug:`-` A Kraken trade fill so small that its fiat side rounds to zero is now shown against the pair's real quote asset.
* :bug:`-` Historical prices of a token that exists on several chains now come from the main asset it is grouped with, so WETH on Arbitrum, Optimism and Base is priced as ETH. They used to be priced on their own and could come back at roughly half of ETH's value.
* :bug:`8107` A 1inch swap in which the sender also receives a second transfer no longer turns that extra transfer into a second swap receive
* :bug:`-` Refreshing protocol data no longer gets stuck showing a pending pool cache update when there are no new pools to add or a pool cannot be queried.
* :bug:`-` Changing the asset or chain in the send form while a gas estimate is still loading no longer ends the loading state early. It stopped as soon as the request you moved away from unwound, which re-enabled the amount field and the Send button while the Max amount still used the previous fee estimate.
* :bug:`-` When a history refresh skips an online source you have switched off or not connected, the reason shown in the pending tasks list of the notification sidebar now names that source the way the rest of rotki does. It read as the raw internal name, so a skipped block production query was explained as "block_productions is not available".
* :bug:`-` The pending tasks list in the notification sidebar now scrambles the addresses it shows while "Scramble data" or privacy mode is on. Rows such as "Retrieving transactions for 0x... on Ethereum" and account additions printed the real address, so scrambling, which is meant to make rotki safe to screen-share or screenshot, did not cover the list that is open while you work.
* :bug:`-` Scrambled amounts no longer all read as zero when the scramble multiplier is set to 0, which looked like rotki losing your balances rather than concealing them. A multiplier of 0 or below is now treated as 1, a multiplier between 0 and 1 is used as given and scrambles amounts downwards, and randomly generated multipliers now always start at 1.
* :bug:`-` Cancelling a running sync from the pending tasks list in the notification sidebar no longer leaves the Syncing History panel of the history events page reading "Sync Complete". It now reads "Sync Cancelled", and its grouped rows say "9 chains finished" instead of "9 chains complete" when anything inside them was cancelled or, for chains, failed. Before, those rows reported a clean completion that contradicted the rows they contained.
* :bug:`-` The Help menu's logs directory entry now opens the directory rotki is actually logging to. If you had set a custom log directory it opened the default one instead, so being told to check the logs sent you to a folder with nothing in it.
* :bug:`-` When a balance snapshot is due by your balance save frequency, logging in takes it again once all chains have refreshed, so your net worth graph gets its next point. Since 1.44.0 that snapshot was only taken if you left rotki open for ten minutes or synced your history, so opening rotki for a quick look and closing it left a gap in the graph.
* :bug:`-` The buttons that ignore or unignore the selected assets are labelled "Ignore" and "Unignore" again, with the tooltips "Ignore the selected assets" and "Stop ignoring the selected assets". This covers the Assets list in Manage Assets, NFT Balances, and the asset selection on the accounts pages, which only has Ignore. They read "Exclude" and "Include" and claimed to add or remove actions from the profit and loss report, which is not what they do to an asset.
* :bug:`13132` Refreshing Frankencoin savings balances will now work properly when one address holds savings while others do not.
* :feature:`13152` A matched pair of bridge events can now be unlinked from the history events list with "Unlink matched events", the same way a matched deposit or withdrawal already could. Both legs are restored and then ignored, so automatic matching does not link them straight back, and they can be restored or matched by hand from the Ignored tab of Match Bridge Transactions. A counterpart event that was created to complete the match is removed with it.
* :bug:`-` "Unlink matched events" is now offered directly on a matched event whose accounting rule is missing, where the missing rule warning replaced the menu holding it and the action could only be reached by expanding the pair. The "Events affected by the accounting rule" dialog no longer offers to unlink matched events, which it carried out for real even though nothing else in that dialog changes your data.
* :bug:`-` Unlinking a matched asset movement now ignores it as well, so automatic matching no longer links it straight back. It can be restored or matched by hand from the Ignored tab of Match Asset Movements, where an ignored row now offers "Find Match" next to "Restore". The same applies to the Ignored tab of Match Bridge Transactions.

* :release:`1.44.0 <2026-08-21>`
* :feature:`12171` rotki now includes a local Model Context Protocol server that lets compatible AI assistants run read only analysis over your history events and balances, look up asset details and cached historical prices, and use rotki's event taxonomy.
* :feature:`12317` rotki is ready to resolve ENS v2 names.
* :feature:`-` You can now find an asset on the dashboard or in blockchain balances by pasting its contract address, which is the quickest way to pin down a token whose name you do not know or that shares a symbol with others. An asset whose symbol or name is exactly what you typed is also shown first, so searching for ``eth`` no longer buries ETH under every token that merely contains those letters.
* :bug:`-` Searching your assets on the dashboard or in blockchain balances now shows the matches as soon as you type. The first search after opening a page used to say there were no results for a second or two, making an asset you hold look like one you do not.
* :feature:`-` Frankencoin Savings deposits, withdrawals, interest and balances are now supported on Ethereum, Arbitrum One, Base, Gnosis, Optimism and Polygon PoS.
* :feature:`-` The Help menu can now open the data directory, next to the entry that opens the logs directory. It stays disabled until the backend is running, since that is when the directory in use is known.
* :bug:`-` Single-asset deposits in StakeDAO are now decoded correctly.
* :bug:`-` Swaps in Gnosis chain that paraswap routes through a curve pool are properly decoded again.
* :bug:`-` Bridging DAI from Ethereum to Gnosis chain is again seen as a bridge, instead of being mistaken for a DAI to USDS migration.
* :feature:`-` Filtering the address book now uses the same filter bar as the rest of rotki. The chain selector and the strict-chain checkbox that sat beside it are now pills in that one bar, so there is a single place to filter from, and a chain is shown with its logo and name.
* :feature:`-` Filtering manual balances now uses the same filter bar as the rest of rotki, and the tag selector beside it is now a tag pill in the same bar, drawn in the colours you gave each tag. Locations are shown with their icon and name, and assets with their icon and symbol.
* :bug:`12764` Ignored assets should now be ignored from the snapshot values shown in the dashboard.
* :feature:`12735` KittenSwap swaps on HyperEVM are now properly decoded.
* :feature:`12735` Project X swaps and liquidity position activity on HyperEVM are now properly decoded.
* :feature:`-` Filtering the assets in the asset manager now uses the same filter bar as history events and blockchain accounts: each filter is a pill showing what it filters, chains and asset types are picked from a list rather than typed, and typing in the bar narrows across every filter at once. The status dropdown that sat beside the bar is gone: showing only owned or only whitelisted assets, and showing or hiding ignored ones, are now pills in the same bar, so there is one place to filter from. A saved link to a filtered asset manager still works unchanged.
* :feature:`-` Filtering accounting rules now uses the same filter bar as the rest of rotki: each filter is a pill, event types and subtypes are picked from a list and read as words rather than as their raw values, and counterparties are shown with their protocol icon and name.
* :feature:`-` Filtering internal transaction conflicts now uses the same filter bar as the rest of rotki, chains are shown with their logo, and the separate start and end date filters are now one date filter with a picker for each end.
* :feature:`-` Filtering custom assets now uses the same filter bar as the rest of the asset manager.
* :feature:`-` Filtering oracle prices now uses the same filter bar as the rest of rotki, and its two separate start and end date filters are now one period filter with a date picker for each end. Assets are shown with their icon and symbol, and each oracle by the name the table itself uses, instead of the raw identifier.
* :bug:`-` Changing the date filter on the Kraken staking page while an earlier query is still running no longer risks the table settling on the results of the filter you moved away from.
* :feature:`-` The date filter on the Kraken staking page now uses the same filter bar as the rest of rotki, and its two separate start and end date filters are now one date filter with a picker for each end.
* :feature:`-` Filtering blockchain accounts now uses the same filter bar as history events: each filter is a pill, the tag selector that sat beside the bar is a tag pill inside it, and a set of filters can be saved as a named view. Filters you had already saved for this table are carried over the first time you open the views menu. Accounts are now picked from a list that shows each one's avatar, name and address, and several accounts can be filtered at once, where before you typed part of an address or label and could filter by only one account at a time. A saved link to the accounts page that carried an account filter needs to be taken again, since the filters are written into the address differently now.
* :feature:`12657` Filtering history events has been redesigned. Each filter is now a pill in one filter bar, showing what it filters and how, with the icon of the asset, account, protocol or location it names, so a whole set of filters can be read at a glance instead of being spelled out as text. Typing in the bar narrows across every filter at once: type part of a protocol or location name, an asset symbol, an amount such as ``>100`` or ``10-50``, or a date, and apply what you meant in a single step. Values you have filtered by before are offered again, so a long address or transaction hash need not be pasted twice. The account, state, action and show-ignored filters that used to sit beside the bar are now pills inside it, so there is one place to filter from, and the whole bar can be driven from the keyboard.
* :feature:`12657` A set of filters can now be saved as a named view and applied again later, from the star button in the history events filter bar. Views are stored with your account, so they follow you to your other machines, and any filters you had already saved are carried over the first time you open the views menu.
* :feature:`11019` History events can now be filtered by everything *except* a value: switch a filter to "is not" and it excludes what it names instead of including it.
* :bug:`-` Binance CSV imports now correctly recognize legacy NEO and ONT rewards and airdrops, asset recovery balance adjustments, and token swap distributions.
* :bug:`-` The chain picker for redecoding history events now offers every chain whose transactions can be redecoded, including evm-like chains and solana, rather than only the EVM ones. Those chains were already covered by Redecode All, but there was no way to redecode just one of them on its own. The button also reads "Redecode 1 chain" rather than "Recode 1 chains".
* :bug:`-` A misbehaving RPC node that replies with an error no longer kills whatever was querying it.
* :bug:`-` Activating or deactivating an RPC node from the settings no longer fails with "Unknown field".
* :feature:`-` Background operations such as balance queries and transaction decoding are now noticed as soon as they finish, instead of up to four seconds later. The difference adds up wherever many of them run one after another: the balance refresh after you log in used to pad every single step with that wait.
* :bug:`-` An address whose transaction query fails is now shown as failed in the sync progress panel instead of claiming to still be querying for the rest of the session. A chain whose addresses all failed no longer disappears from the panel, so the panel no longer reports every chain complete while some of them failed.
* :bug:`-` Bitcoin transactions that send to an external address and return the remainder to one of your own addresses (a change output) are now decoded correctly.
* :feature:`-` You can now silence notification popups from the notification area, so rotki stops interrupting you while you work. Nothing is lost: every notification still arrives in the notification area with its actions. The setting stays as you left it the next time you log in.
* :bug:`-` The "No indexers available" and missing API key warnings no longer pop up at every login. Each one now goes quiet for a day, then two days, then a week, and finally stops interrupting you. It stays in the notification sidebar with its action so you can still deal with it, and starts over if you change that chain's indexer order or that service's key. Chains and services are also tracked separately now, so one no longer replaces or silences another.
* :feature:`-` The "Actions needed" button in history events is now a single actions center. It counts the categories needing attention rather than every item, and lists each as a row with its own count and action, including categories with nothing to do so you can re-check them at any time. The duplicate "Check ..." entries in the overflow menu are gone.
* :feature:`-` If you had picked your own Gnosis indexer order and have Gnosis events, the recommended-settings dialog shown after upgrading now asks you to choose that order. It explains that Etherscan no longer serves Gnosis for free, shows which of the two keys you already have, and preselects the order matching them.
* :feature:`-` Gnosis chain transactions are now queried through Blockscout by default, since Etherscan only serves Gnosis to paid API keys. Gnosis now needs an API key for one of the two: either a Blockscout key or a paid Etherscan plan is enough on its own, and if you only have one of them the other indexer steps aside instead of wasting a doomed request. If neither key is set up, rotki tells you which one to add the first time it queries Gnosis.
* :feature:`-` Yearn vesting escrows are now supported. All related transactions are understood and decoded and balances in escrow automatically detected. Calendar entries with reminders are also created for the cliff and full vesting dates of your escrows.
* :bug:`-` Monerium v1-to-v2 migration transactions are no longer repeatedly processed as undecoded, allowing history decoding to finish normally.
* :bug:`-` Automatically removing a calendar entry, like an airdrop claim deadline after the airdrop is claimed, no longer also deletes the reminder of an unrelated calendar entry.
* :bug:`10625` Incomplete exchange history queries no longer advance their saved progress and lose events. Completed Binance trade pairs are retained when a later pair is rate limited.
* :feature:`-` Solana native staking program events should now be properly decoded and appear under rotki's events.
* :bug:`-` Without a premium subscription, the asset movement matching actions (Ignore Selected, Ignore All Fiat and Restore Selected) no longer appear available. Previously these buttons looked clickable but did nothing, since asset movement matching is a premium feature.
* :bug:`-` Searching for zksync lite assets should now show you ethereum mainnet assets and you should be able to easily select relevant assets when adding/editing events.
* :bug:`-` Omnibridge events containing fee payments will now be properly decoded.
* :bug:`12526` EVM transactions discovered through more than one tracked address now remain associated with every relevant address, even when the transaction was already cached.
* :feature:`-` The rotki Docker image is now smaller, shuts down cleanly and immediately on ``docker stop`` instead of risking a forced kill in the middle of a database write, and can be run fully locked down as a read-only, unprivileged container. Internally a single supervisor now starts rotki and colibri, serves the frontend and proxies to them, replacing the previous nginx and Python entrypoint. Your existing setup keeps working unchanged: the published port, the ``/data``, ``/logs`` and ``/config`` volumes and every environment variable behave exactly as before.
* :bug:`-` The Docker image now ships without a shell, package manager or coreutils (it is built on a distroless base), so there is far less inside it for an attacker to use and the image is smaller. The only thing that changes for you is that ``docker exec <container> sh`` no longer works; inspect a running container with ``docker exec <container> /opt/rotki/starling ctl status`` (also ``health`` and ``restart``) instead.
* :feature:`5055` You can now run the rotki container on a port other than 80 by setting the ``ROTKI_HTTP_PORT`` environment variable. This unblocks setups where rotki shares a network namespace with another container that already uses port 80, such as behind a VPN container, where remapping only the published port is not enough. The container's health check follows the same port automatically.
* :feature:`-` Docker access logs are now in the standard combined format, so you can point tools such as goaccess or awstats straight at them, and they record the real visitor IP rather than your reverse proxy's own address. Forwarded IPs are trusted only from private or loopback peers; if your proxy reaches rotki from a public address, list it with ``--trusted-proxy``. rotki's own health check no longer clutters the log.
* :bug:`-` The rotki and colibri backends inside the Docker container now listen only within the container, so only the rotki port you publish is reachable and the internal APIs are no longer exposed on the network. With the default bridge networking nothing changes for you; only if you run with ``--network host`` and connected straight to ports 4242 or 4343 do you now need to go through the published port instead.
* :bug:`-` A mistake in ``/config/rotki_config.json`` now stops the Docker container with a clear error that names the problem, instead of being silently ignored. Previously the error was only logged and rotki carried on with default settings, so a typo could leave you running a configuration you believed you had applied.
* :feature:`-` The GnosisDAO one-time pro-rata treasury redemption (GIP-151) is now decoded: GNO/osGNO deposits into the redemption contract and the subsequent claim of your share of the treasury are properly shown.
* :bug:`-` EigenLayer withdrawals queued or completed after the protocol's slashing upgrade (ELIP-002, April 2025) are now decoded again, including withdrawals of natively restaked ETH sent by an eigenpod. Queued and completed withdrawals of the EIGEN strategy are now also shown as EIGEN instead of its wrapped bEIGEN underlying token.
* :feature:`2922` The Docker version of rotki can now require authentication. When set up with the session key environment variable it issues a secure, HttpOnly session cookie on login and rejects unauthenticated API and websocket access, so a rotki instance reachable on your network is no longer open to anyone who can reach its port.
* :feature:`5176` The warning shown when rotki runs in Docker now says what is actually wrong and how to fix it: that anyone who can reach the instance can use the API and read your data, and what to set to stop that. The ``ROTKI_ACCEPT_DOCKER_RISK`` environment variable is retired and no longer read. If you had set it, you will see the new warning once. Set ``ROTKI_SESSION_KEY`` to require authentication, which is the recommended fix, or ``ROTKI_ACCEPT_UNAUTHENTICATED_API`` to keep the instance open and silence the warning as before.
* :feature:`3156` When rotki runs in a browser (Docker), only one session can be active at a time. Logging in from another browser or window takes over the session and signs the previous one out, and opening rotki in a second tab of the same browser now pauses the older tab with a prompt to continue in whichever tab you choose, so two frontends no longer compete over one backend.
* :feature:`-` Kinetiq liquid staking on HyperEVM is now supported. Staking, withdrawals (queued and instant) are decoded, and the HYPE value of pending withdrawals is detected in your balances. Also Kinetiq earn vaults are supported.
* :feature:`12559` History events can now be filtered by an amount range. Two new filters, minimum and maximum amount, are available in the history events view and can be combined with the asset filter to e.g. find all EURe payments between 25 and 30 EURe.
* :feature:`-` Add support for CoinEx exchange.
* :feature:`-` The Gwei Name Service (.gwei names) is now supported. Registrations, renewals, subdomains, primary names and record changes are decoded, .gwei names resolve in address inputs, a new opt-in "GNS names" source in the address name priority setting shows gwei names for your addresses configurable relative to ENS, avatars of gwei names are displayed following the same priority setting, and calendar entries with reminders are created for upcoming gwei name expiries just like for ENS.
* :feature:`12002` You can now jump straight from a history event to the accounting rule that governs it, and from an accounting rule to the events it matches, with the event type, subtype and counterparty filter applied automatically.
* :feature:`12002` The history event editor and the accounting rules settings now link out to documentation explaining each event type, subtype and accounting rule option, so it is clearer what options like "Count cost basis PnL" or the Swap and Basis transfer treatments do.
* :feature:`-` Calendar reminders are always checked after the initial balance query to ensure notifications are sent.
* :feature:`12505` If Gnosis Pay replaced your Safe during its security migration, rotki now detects when you track only the previous or new Safe and offers to add the missing address.
* :feature:`12277` The balance snapshot manager has been redesigned: snapshots now open in a dedicated editor reached from the net worth chart, with a clearer balances table, a locations drawer, sum-mismatch reconciliation, per-date exchange-rate overrides and undoable edits.
* :feature:`4963` Across Protocol activity is now decoded, including bridging, liquidity deposits and withdrawals, and LP staking. Staked Across LP deposits on Ethereum are also included in your on-chain balances.
* :feature:`-` Add support for Bit2me exchange.
* :feature:`7618` Li.fi activity in the supported EVM chains is now properly decoded.
* :feature:`9316` Searching for an asset in the asset manager now shows the closest matches first, so the asset you are looking for appears at the top instead of being buried under similarly-named or spam tokens.
* :feature:`12219` Add Moralis as a price Oracle.
* :feature:`-` Hyperliquid Core native tokens can now be managed as first class assets: add or edit their metadata in the asset manager, search for them by name, symbol, or token ID, and use them in asset mappings.
* :bug:`12277` If your main currency is not USD, editing a balance snapshot now shows and saves each value converted at the exchange rate from that snapshot's own date. Previously it used today's exchange rate, so the values you saw and saved were off, especially for assets pegged to a fiat currency such as EUR stablecoins.
* :bug:`12306` Chain locations (e.g. ``ethereum``, ``optimism``) with on-chain balances are now reachable via global search, even when no manual balance is tagged with that label.
* :bug:`12304` Opening a location breakdown page for a blockchain (e.g. ``/locations/ethereum``) now shows that chain's on-chain assets and total — previously the page rendered as 0 value with an empty/loading table whenever the location identifier was a chain alias.
* :feature:`12049` rotki now runs a DB integrity check before uploading a cloud backup or replacing the local DB with a downloaded copy
* :feature:`3668` Gate exchange is now supported, including Global, Europe, and US regions.
* :feature:`12250` You can now reach every RPC endpoint, including the ETH Beacon Node, Polkadot, Kusama and Bitcoin Mempool, without horizontal scrolling on the RPC settings page. Endpoints are listed in a grouped vertical rail (EVM chains and other endpoints) that scales as new chains are added.
* :feature:`12254` The EVM "Skip Token Detection" setting has been renamed to "Skip Account Activity Detection" to accurately describe its behavior — it controls cross-chain account activity scanning, not ERC-20 token discovery.
* :feature:`12756` Binance API keys now default history syncing to immediately after the latest imported Binance CSV entry, or to when the key is added if no CSV was imported. The start date can be adjusted before saving the key, avoiding impractical full-history API queries and their strict rate limits.
* :feature:`12094` You can now have rotki automatically scan for new tokens each time you log in (opt-in, disabled by default), and tune how often that on-login scan should actually run via a configurable cooldown between 1 hour and 7 days.
* :feature:`12241` You can now silence the "No indexers available" notification for individual chains you don't plan to configure an indexer for, and re-enable notifications later from the EVM settings page.
* :bug:`12113` Switching the dashboard timeframe now resets the net worth chart back to the full range instead of carrying over the previous zoom selection.
* :bug:`12112` The dashboard's net worth percentage and trend indicator now follow the chart's data-zoom selection.
* :feature:`11988` rotki now has a setting to selectively enable/disable chain / address query for transaction history. That means you can skip history querying for specific chains or chain/address combinations.
* :feature:`12111` Free-text typed in the History events filter without a key=value prefix is now applied as a notes search on Enter, so you can quickly find events by any word in their notes instead of having to remember the notes= prefix.
* :feature:`3216` Trades made using clipper will now be decoded correctly.
* :feature:`-` Jupiter Lend Earn balances on Solana are now detected and included in portfolio balances.
* :bug:`12088` Cancelling the create-account wizard on a fresh install no longer drops you on an empty Unlock screen; the wizard's "Already have an account? Log in" shortcut is also hidden when no profiles exist.
* :bug:`-` Typing into the login form's username field while the page is still loading no longer gets wiped by the remembered-profile pre-fill.
* :bug:`-` The login screen no longer pre-fills the username field with a remembered account that no longer exists.
* :feature:`12002` Adding or editing a history event now uses a plain-language "Action" picker grouped by intent (Trade, Transfer, DeFi, Staking, etc.) with search and keyboard navigation, replacing the raw event-type and subtype dropdowns.
* :feature:`12086` The "Create account" flow now starts with a mode chooser so creating a new local profile and restoring a database synced from rotki cloud are separate, focused paths.
* :bug:`12503` Transactions shared by multiple tracked EVM addresses are now decoded again when a newly added address is discovered in them, preventing events involving that address from being omitted.
* :bug:`12564` Kraken tokenized asset (xStocks) trades are now imported with the correct fiat receive side, instead of a zero-amount receive, by ignoring Kraken's internal USD settlement legs that cancel each other out.
* :bug:`-` fix order of aave v3 token interest earnings for a specific subset of events.
* :feature:`12499` Additional crypto.com CSV import transaction kinds such as van purchases, fiat wallet limit orders, and extra earn interest payments will now be properly imported.
* :bug:`12507` The documented ``LOGFROMOTHERMODULES`` Docker environment variable is now honored again (it was misspelled internally) and accepts truthy string values such as ``true``, ``1``, ``yes`` and ``on``.
* :bug:`-` The rate-limit hint in the PnL report's missing prices dialog is now a warning icon next to the refresh button, so its tooltip no longer covers the price input or the buttons of nearby rows.
* :bug:`-` The pending task shown while balances are queried now makes clear that a balance snapshot is being saved for statistics, and notes when query errors are being ignored.
* :bug:`-` The "history out of sync" warning shown before generating a PnL report now lets you start the history sync right there, instead of only sending you to the history page.
* :bug:`-` Trying to add an ETH staking validator on a plan that doesn't include staking now shows a clear message saying your plan has no staking access, instead of a confusing "ETH staking limit of 0 ETH" error.
* :bug:`12463` Querying price for custom asset under certain conditions no longer fails the task.
* :bug:`-` Tables shown inside dialogs (such as the PnL report "issues found" dialog with missing acquisitions/prices, and the snapshot editor) are scrollable again, so rows past the visible area are no longer cut off.
* :bug:`-` The desktop app no longer accesses the OS keyring (triggering a keychain/keyring unlock prompt) when you create or open an account, unless you have chosen to save your password.
* :bug:`-` PnL reports no longer fail for accounts with a very very large history.
* :bug:`-` Adding or removing a blockchain account (or removing a spam token) now correctly invalidates the cached balances, so you no longer briefly see stale balances afterwards.
* :bug:`-` Odos swaps now show the received amount before the router fee, so the fee no longer makes that asset go negative.
* :bug:`-` rotki now notifies you when Blockscout is queried without an API key instead of silently skipping it.
* :feature:`-` Loopring tracking has been removed since the Loopring API has shut down. Existing historical Loopring data is preserved.

* :release:`1.43.2 <2026-06-18>`
* :bug:`-` Manually refetching Hyperliquid transactions now also refetches Hyperliquid Core history, so missed Core events can be recovered.
* :bug:`-` EUR pegged assets are now valued correctly for users whose main currency is BTC, instead of causing balance queries to fail.
* :feature:`-` SafeNet staking deposit and withdrawal events are now properly decoded.
* :bug:`-` The block number shown in a MEV reward transaction event's note is now a clickable link, like it already is for the related block production event.
* :bug:`-` The net worth graph on the dashboard no longer smooths the line between points, so it now reflects your actual balance changes instead of curving past them.
* :bug:`-` 1inch v5 Fusion limit orders will now be properly decoded.
* :bug:`-` Clicking a dialog's save button several times while it is still saving (for example when editing a history event that is slow to save) no longer sends the same change repeatedly, so you no longer risk creating duplicate entries by double-clicking.
* :feature:`12420` ZKsync Lite sunset claims are now decoded and balances are shown correctly.
* :bug:`-` The asset and history-events export download endpoints now validate that the requested file lives in the export directory before serving it.
* :bug:`-` Sorting on the filter endpoints now only accepts plain column names for the ``order_by_attributes`` parameter.
* :feature:`-` Bitcoin transactions, addresses and blocks now open in the mempool.space explorer instead of blockchain.com.
* :bug:`12426` Airdrops in Hyperliquid core are now seen as receive events.
* :bug:`12416` Binance Simple Earn rewards history no longer fails to sync when the last successful sync was more than a month ago.
* :bug:`-` Kraken trades where the bought and sold amounts happen to be equal are no longer skipped as failed transfers.
* :bug:`-` Adding an EVM token no longer leaves the name, symbol and decimals fields disabled indefinitely when the token detail lookup cannot reach a working RPC node; the lookup now times out so you can fill in the details manually.
* :bug:`-` Balance snapshots taken automatically when opening the app are no longer occasionally saved with a zero (or too-low) total while the blockchain balances are still being refreshed.
* :bug:`-` Login no longer fails if the configured beacon node RPC endpoint returns an unexpected response.
* :bug:`-` Removing an EVM account no longer fails while a transactions refresh of all accounts is running.
* :bug:`-` Two quick successive login attempts can no longer run the account unlock logic concurrently.
* :bug:`-` Editing a history event no longer silently erases internal metadata such as its link to a matched asset movement.
* :bug:`-` A failed Coinbase history query no longer permanently loses the events of already queried accounts.
* :bug:`-` A temporary premium server error no longer permanently stops all background tasks (balance snapshots, transaction querying and decoding, database sync) until the application is restarted.
* :bug:`-` Cached blockchain balances now use your manual current prices when recalculating values, instead of falling back to older historical prices.
* :bug:`-` A failed Binance history query no longer marks the time range as queried, which permanently skipped the deposits and withdrawals of that range.
* :bug:`-` Coinbase crypto-to-crypto conversions are no longer sometimes recorded as sales to fiat with the received asset missing.
* :bug:`-` Solana events with a counterparty are no longer silently excluded from PnL reports.
* :bug:`-` Refreshing the balances of a single blockchain account no longer makes other accounts' wallet balances disappear from the dashboard and net worth totals when those accounts have DeFi protocol positions on the same chain.
* :feature:`12301` You can now reset all accounting rules back to rotki's defaults from the accounting rules settings, undoing any customizations in a single action.
* :bug:`-` Gnosis Pay card payments made through the new post-hack contract are now decoded correctly as payments instead of plain token spends.
* :bug:`-` Older Gnosis Pay safes frozen by Gnosis Pay's post-hack migration can now be re-authenticated again, instead of failing with "No Gnosis Pay safe accounts are registered in rotki".
* :bug:`12348` User exchange balance queries should no longer hit the Unsupportedasset errors.
* :bug:`-` A deposit or withdrawal manually matched to multiple on-chain transactions is no longer duplicated in the history view when filtering by chain.
* :bug:`-` LP, wrapped and vault tokens are now reported as unpriced instead of at a too-low value when one of their underlying assets has no price.
* :bug:`-` Merging assets now correctly combines their historical balances with exact precision, instead of failing or double-counting when both had a balance at the same timestamp.
* :bug:`-` OKX withdrawal history is now queried correctly for accounts with more than 100 withdrawals, instead of failing and aborting the whole OKX history sync.
* :bug:`-` When you unignore an asset from a history event, its group no longer keeps flagging hidden ignored assets, so you are not misled into thinking events are still hidden when there is nothing left to reveal.
* :bug:`-` In an expanded linked movement, each leg now shows its own location icon: the exchange icon on the exchange deposit/withdrawal and the chain icon on the on-chain transfer leg, instead of the exchange icon incorrectly appearing on the on-chain leg.
* :bug:`-` Tags on manually tracked balances are no longer dropped (or shown on the wrong balance) after updating, for users who had previously deleted a manual balance. The faulty cleanup that orphaned those tags is also reverted.
* :bug:`-` A temporary node/indexer failure during token detection no longer wipes the previously detected tokens for an address. The cached token list is now kept intact until a successful detection can replace it, so balances no longer silently go missing after a transient RPC error.
* :bug:`-` HTX balances are no longer under-reported. Funds locked in open orders (and balances of an asset held across multiple HTX account types) are now summed instead of overwriting each other.
* :bug:`-` Hyperliquid balances with open perp positions no longer count the reserved USDC margin twice, so your account value should match Hyperliquid more closely.
* :bug:`12329` ENS domain extensions made through the renewal wrapper are now decoded as renewal events.
* :bug:`12323` rotki no longer hijacks the system's default browser for HTML files on Linux (GNOME with older xdg-utils) when registering its ``rotki://`` link handler, and restores the association for users already affected by a previous version.
* :bug:`-` Special-cased asset prices are no longer shown in USD by mistake for non-USD main currencies when the exchange rate is temporarily unavailable.
* :bug:`-` Tags of an address tracked on multiple chains are now kept when you remove the address from only one of those chains.
* :bug:`-` Changing the selected trade pairs of a Binance or Binance US exchange now correctly fetches the history of the newly added pairs.
* :bug:`-` HTX deposit and withdrawal history is now queried correctly for accounts with more than 500 transfers, instead of getting stuck re-fetching the same first page.
* :bug:`-` Coinbase Advanced Trade buys are no longer sometimes imported as sells when the trade direction is missing from the API.
* :bug:`12319` Hyperliquid Valantis staked HYPE balances will no longer be shown twice as both stHYPE and wstHYPE.
* :bug:`-` Swaps through a newer zeroxsettler will now be properly decoded by rotki.
* :bug:`-` Poloniex history should now be properly queried again.
* :bug:`-` Dismissing a calendar reminder (such as an L2 bridge claim) now sticks, instead of popping up again days later as if you had never acknowledged it.

* :release:`1.43.1 <2026-05-18>`
* :feature:`12215` Cryptocompare is now removed from the default list of oracles if no API key is set.
* :bug:`12233` Importing a custom CSV that contains an asset which is unsupported on the given exchange (e.g. GLD on Bittrex) no longer crashes the import task. The offending row is reported as an error and the rest of the file is imported normally.
* :bug:`-` Hyperliquid history pagination no longer skips entries when many fills share the same millisecond at a page boundary.
* :bug:`-` Reviewing newly detected Monad and Hyperliquid tokens now shows the chain icon and a working block-explorer link next to the address, so you can confirm what was detected without leaving the page.
* :bug:`-` The chain icon on an asset no longer flickers behind the asset image while it loads, so you can tell which chain a token belongs to from the moment it appears.
* :bug:`-` Searching Monad and Hyperliquid assets should now work properly.
* :bug:`-` Multi-eth donations in giveth should now be properly decoded.
* :feature:`12179` Blocks produced by validators will be queried in the case of missing beaconcha.in API keys.
* :bug:`-` Pressing Enter while searching in an autocomplete field no longer accidentally submits the form when there are no matches.
* :bug:`-` There should no longer be any errors when exporting CSV from PnL report containing an event with notes being Null.
* :bug:`-` 1inch swaps settling through a balancer pool should now be properly decoded.
* :bug:`12173` Beaconcha.in queries with legacy API keys will work correctly again.
* :bug:`-` Monerium credentials should now persist correctly when a redecoding of the history events happen.
* :bug:`-` Newer zerox swaps in base will now be properly decoded.
* :bug:`12178` Users can now fix a rejected Kusama, Polkadot, beacon chain, or BTC mempool endpoint by editing the URL in place. The error message clears as soon as you start typing.
* :bug:`-` Typing dates and times by keyboard now produces the value you intended, instead of occasionally picking up stray digits from the previous segment.
* :bug:`-` Creating a new account now updates the remembered username so the login screen pre-fills with the new account on next launch.

* :release:`1.43.0 <2026-05-08>`
* :bug:`-` Docker users can once again import data, snapshots, and asset icons larger than 1 MiB; the bundled nginx no longer rejects them with a 413 before they reach rotki.
* :feature:`12143` CSV imports now accept an optional timezone so files whose dates lack timezone information can be interpreted in the correct local time instead of defaulting to UTC.
* :feature:`-` After a rotki update, a friendly prompt will walk you through any new recommended settings. You can accept the ones you like, keep what you have for the rest.
* :feature:`12102` New giveth donation events will now be properly decoded on all supported chains.
* :feature:`10654` HyperEVM and Hyperliquid Core are now supported in rotki.
* :feature:`11812` Monad is now supported in rotki.
* :bug:`-` Morpho V2 vaults will now be tracked correctly.
* :bug:`-` Clicking an applied table filter chip to edit it now reliably reopens the suggestions dropdown, instead of showing nothing after the first edit.
* :bug:`12079` Log level changes now take effect immediately without restarting rotki — including switching to debug on packaged builds after resetting to defaults.
* :bug:`-` The PnL report's Custom range quick-options (Last 12 hours, Last 7 days, etc.) no longer leave a stale "Date cannot be after …" error on the Start field when switching from a past year/quarter to Custom.
* :feature:`-` You can now update the historical price of an asset for a specific event directly from the event row's asset menu, either by patching the existing oracle entry or saving a manual override.
* :feature:`12032` Added a dedicated oracle prices management page with paginated filtering, inline editing, and deletion of cached oracle price entries, plus CryptoCompare cache management in the same place.
* :feature:`-` The address selector in EVM history event forms now shows resolved address-book and ENS names, and lets you filter by either name or address.
* :feature:`-` The internal transaction conflicts dialog now shows the action type (re-pull or re-decode) in the resolve button's tooltip instead of a separate column.
* :feature:`11152` Morpho Blue deposits, liabilities, and interactions are now tracked.
* :bug:`-` Quickswap v2 swaps for native token (ETH, POL etc.) will now be decoded properly.
* :bug:`-` External swap events (manual trades) can now be deleted from the history events view.
* :bug:`-` Invalid Solana addresses will now be properly rejected when adding blockchain accounts.
* :feature:`12028` "Ignore/Unignore in accounting" labels are now "Exclude/Include from accounting (PnL)" for clarity.
* :feature:`11068` rotki now also counts staked solana balances.
* :feature:`11982` Blockscout users can add their PRO API key.
* :feature:`7492` Added an event direction column (in/out/neutral) to the PnL CSV export.
* :feature:`11816` Support importing events from Coinledger CSV.
* :feature:`1706` Blockchain balances are now cached and will display faster when opening rotki again.
* :feature:`-` Crosscurve events will now be properly decoded.
* :feature:`-` 0x swaps through the latest settler  will now be properly decoded.
* :feature:`-` Transactions involving stkGHO will now be decoded properly.
* :feature:`8145` WOOFi swaps, staking, and vault transactions will now be properly decoded on all supported EVM chains with associated balances properly detected.
* :feature:`11693` Bitcoin wallet addition is now simplified with single-field auto-detection of xpub type from the key prefix.
* :feature:`11639` Users can now search for settings across all settings pages and navigate directly to a specific setting.
* :feature:`11621` users can now selectively purge exchange history by event category.
* :feature:`-` rotki can now resolve non .eth ENS names
* :feature:`-` Balancer v3 Gauge reward claims should now be properly decoded.
* :feature:`-` Sky PSM direct swaps should now be properly decoded.
* :feature:`10868` Farcaster Pro Purchases will now be properly understood by rotki.
* :feature:`10712` bitcoin events can now be filtered by address.
* :feature:`10542` StakeDAO v2 votemarket events will now be properly decoded.
* :feature:`12030` Historical prices from cache are now filtered to your enabled oracles.
* :feature:`12087` rotki now shows clearer premium activation errors, including explicit device limit messages.
* :bug:`11976` Bybit deposits and withdrawals older than 30 days will now be correctly imported.
* :bug:`11964` Resolving many internal transaction conflicts at once will no longer flood the frontend with duplicate refresh requests, reducing unnecessary network calls and improving responsiveness.
* :bug:`-` rotki no longer gets stuck when querying Routescan transactions with more than 100 internal transactions.
* :feature:`-` CCTP v2 events will now be properly decoded.
* :bug:`-` rotki will now recover more reliably when an exchange closes idle API connections, reducing failed requests after the app has been left open for a while.
* :bug:`-` WalletConnect staking reward claims will now be properly decoded.
* :bug:`11317` Beefy legacy boost exit events will now be properly decoded.

* :release:`1.42.1 <2025-03-26>`
* :bug:`-` Asset icons in the Docker deployment will no longer fail to load due to an invalid base URL when constructing icon URLs.
* :bug:`11935` Editing a manual balance to have duplicate names should no longer be possible.
* :feature:`-` Added an accounting rule to transfer cost basis between assets and applied it as a default for actions such as wrapping/unwrapping ETH, depositing to DeFi etc.
* :bug:`-` Upgrading an older rotki database won't cause data migration 20 to fail.
* :bug:`11908` Individual pending task items now show a static icon instead of an indeterminate spinner, reducing visual noise when many tasks are running.
* :bug:`11902` The redecode option is now available for exchange withdrawals with a linked on-chain transaction.
* :feature:`11896` Indexer limitation warnings are now shown in the EVM Indexer Order settings for Optimism (Blockscout pre-Bedrock gaps) and Base (Blockscout as only free indexer).
* :bug:`11901` The event_subtype filter (e.g. subtype=None) is no longer lost when navigating away from the history events page and back.
* :bug:`-` Assets in the same collection now share cost basis, preventing false missing acquisition errors when the same asset is tracked under different identifiers.
* :feature:`-` Sushiswap swaps should now be decoded on all EVM chains
* :bug:`11854` Users can now unmark assets as spam or unignore them directly from the history events context menu, instead of having to navigate to the asset manager.
* :bug:`-` Curve withdrawals with dynamic amount of assets will now be properly decoded.
* :bug:`-` Morpho bundles deposits of ETH in multiple pools won't get mixed with WETH and appear multiple times or with negative values.
* :bug:`11784` Users can now delete extra spend, receive, or fee sub-events from multi-asset swaps directly from the event list without opening the full edit form.
* :feature:`11817` ETH staking validator limits are now checked before submission in the add validator dialog, showing user-friendly messages with upgrade prompts instead of raw backend errors.
* :bug:`-` Certain cases of ENS registrations with a specific refund ordering will now also be properly understood by rotki.
* :bug:`-` Gearbox withdrawals should now always have the correct order of events.
* :bug:`-` Gearbox deposit through some wrapper routes will now be properly decoded.
* :feature:`9024` rotki now supports yearn in all EVM chains.
* :bug:`11798` Sync progress panel will no longer appear during idle periods when backend background tasks send WebSocket status messages.
* :bug:`11797` Adding an ETH account on a fresh instance will no longer trigger unnecessary ETH2 and Uniswap balance queries when no validators exist and no events have been decoded.
* :bug:`11783` Matched withdrawal from exchange to account will now correctly show the destination address instead of displaying the exchange name for both from and to labels.
* :bug:`11782` Adding a new EVM account will no longer trigger a redundant initial balance fetch before token detection. Balances are now fetched only once after tokens are detected.
* :feature:`-` Claiming Degen airdrop 1 will now be properly decoded by rotki.
* :bug:`11788` Removing a sub-event from a multi-trade event group will no longer fail with a sequence index conflict error.
* :bug:`11885` Blockscout will not be used to query internal transactions in OP for transactions before the bedrock upgrade.
* :bug:`-` Claiming Pendle rewards from old pools, or claiming multiple rewards in one transaction should now be decoded properly by rotki.
* :bug:`-` ETH staking historyMEV/proposer payout rewards are combined more reliably with block proposal even when beaconcha.in relay data is unavailable.
* :bug:`11766` Value distribution graphs will now work correctly by fixing the schema types to match the backend response.
* :feature:`-` SAFE claims from GnosisDAO Safe Token distribution are now decoded properly by rotki.
* :bug:`-` Beefy Finance harvest call rewards will now be properly decoded as part of the beefy side of a transaction.
* :bug:`-` Beefy Finance staking and unstaking of vault tokens will now be properly decoded by rotki along with any potential rewards.
* :bug:`-` Depositing via Pendle v3 router should be now properly decoded by rotki.
* :bug:`-` Repulling wrong data from indexers won't delete local data.
* :bug:`-` Bridging ETH from mainnet to Optimism will no longer duplicate the event under some weird circumstances.
* :bug:`-` Historic event values will no longer incorrectly fallback to the current price when the historic price is not available.
* :bug:`-` Curve deposits with add liquidity + stake will now be properly decoded.
* :bug:`-` Curve deposits via intermediate pools will now be properly decoded.
* :bug:`-` cowswap swaps using both versions of the monerium tokens will now be properly decoded.
* :bug:`-` Repulling EVM transactions should not duplicate ETH events under specific conditions.
* :bug:`11777` Redecoding a single EVM transaction will no longer remove existing transaction data if indexers are temporarily unavailable.
* :bug:`11708` Users can now mark Solana tokens as spam in addition to EVM tokens.
* :bug:`11709` History events page will now properly refresh after marking an asset as spam or ignoring it from the context menu.
* :bug:`-` Registering a new device is now more reliable when rotki runs in container environments.
* :bug:`11714` Registering a new device is now more reliable on Unraid based Docker setups by correctly detecting container IDs.
* :bug:`-` Depositing native token + wrapped native token in Aaave v3 in the same transaction will now be properly decoded.
* :bug:`-` Misdecoded cowswap swaps should no longer happen due to errors querying cowswap API.
* :feature:`11702` Zerox Base Swaps through the latest settler  will now be properly decoded.
* :bug:`-` ZKSynclite batch withdrawal on the ethereum side should now be properly decoded.
* :bug:`-` Claiming AAVE rewards and immediately restaking them will now be properly decoded.
* :bug:`-` Kyberswap swaps containing refunds will now be processed properly and deduct refund from original swap amount.
* :bug:`-` Specific cases of rainbow swaps with fees will now also be properly decoded.
* :feature:`-` Added a spam subtype event so you can manually tag and differentiate spam / phishing / address poisoning transactions.
* :bug:`-` WETH Unwrapping in base will now be properly decoded.
* :bug:`-` The rare case of balancer v2 swaps with repeated swap logs for a single events is now decoded properly.
* :feature:`-` ERC4337 fee payments will now be properly understood by rotki
* :bug:`-` 1inch swaps using Trader Joe Liquidity Book swap should now be properly decoded by rotki.
* :bug:`-` Transactions routed through ERC-4337 bundlers and other smart contract wallet intermediaries should now be  properly understood.
* :feature:`-` ERC-4337 fee detection should now work on all EVM chains, not just Ethereum.

* :release:`1.42.0 <2025-02-20>`
* :feature:`-` Octant v2 migration is now supported and GLM locked in v2 detected.
* :feature:`-` Monerium transactions on Base will now be decoded properly.
* :feature:`10873` Users can now track Lido CSM node-operator bond balances by linking the accounting contract to their addresses.
* :bug:`-` Clicking on non-snapshot data points in the net worth graph will no longer open the snapshot export dialog.
* :bug:`-` 1inch v5 swaps routed through wombat router will now be decoded properly
* :feature:`11583` Users can now re-pull missing ETH staking withdrawal events for specific validators or addresses within a chosen time range.
* :feature:`11582` Users can now re-pull missing ETH staking block production events for specific validators or addresses within a chosen time range.
* :bug:`-` The Kraken staking page will no longer get stuck on the loading screen when the backend is unresponsive.
* :feature:`-` Users can now export CSV reports for any PnL report, including the old ones.
* :bug:`11551` Unrelated ENS events should no longer appear in your events if bundled in a transaction affecting you.
* :bug:`-` More Gearbox reward claims will now be automatically decoded in the history view.
* :bug:`11483` Coinbase swaps where the spend/receive asset and amount are identical will no longer be shown.
* :bug:`-` Additional base 0x swaps will now be automatically decoded in the history view.
* :bug:`11440` Users will no longer get stuck after pressing the submit button when creating history events.
* :feature:`11334` Users can now detect and fix duplicate events that occur when customized events are re-pulled from the blockchain.
* :feature:`11385` When authenticating for monerium on linux AppImage the cookie will no longer be shared between different accounts.
* :feature:`11397` Users will now be able to trigger token detection for EVM address groups with multiple chains.
* :feature:`-` Users can now suppress missing API key notifications for specific services in Settings > General > External Service Settings.
* :feature:`11332` Users can now view the newly retrieved transactions directly from the notification after repulling transactions.
* :feature:`11332` Users can now re-pull transactions for all chains at once.
* :feature:`-` Users will now see a redesigned history sync progress panel that provides detailed real-time progress for chain queries, decoding, exchange syncing, and protocol cache updates.
* :bug:`11259` rotki will now properly query Aerodrome fee addresses to ensure claim fees are decoded correctly.
* :feature:`-` Users will now see a warning when viewing event groups that have some events hidden because they contain ignored assets.
* :feature:`-` Users will now see the protocol icon on assets that belong to a specific protocol (e.g., Aave, Compound).
* :bug:`11245` Users will now be able to select February in the date picker when the current date's day is greater than 28.
* :bug:`-` Tags will no longer be duplicated in the assets view for EVM accounts.
* :feature:`-` rotki is now available in Russian.
* :feature:`-` Users can now add smart contract addresses to all EVM chains at once. Contracts are automatically detected and tagged with a reserved "Contract" system tag. If users previously had a custom "Contract" tag, it will be updated to "Contract (Custom)".
* :feature:`1606` Users can now query their Kraken Futures balances by providing Futures API keys in the exchange settings.
* :feature:`11225` Transactions you send to your own address are now shown as neutral self-transactions.
* :bug:`11240` Failed backend startups will now surface a clear error in the UI without showing raw errors.
* :feature:`11231` Users can now click a location in the blockchain balance summary on the dashboard to filter by that chain.
* :feature:`10467` Users are now able to manually match asset movements with corresponding on-chain transactions.
* :feature:`11198` Users are now able to see the type of merchant icon for Gnosis Pay transactions.
* :feature:`11021` Users are now able to edit the name of a tag.
* :feature:`10890` rotki will now properly handle Safe upgrades.
* :feature:`11116` Safe{Pass} vesting claims on Ethereum are now decoded.
* :feature:`4609` rotki will now properly handle Superfluid stream transactions and balances.
* :feature:`10980` Users will now be able to report events if they see any issue with them through the history events page.
* :feature:`6642` Users will now be able to provide feedback directly though the applications help & support sidebar.
* :feature:`10854` rotki will now be faster to load assets.
* :feature:`10869` MintClub claims on Base will now be decoded automatically.
* :bug:`11099` rotki will now allow to create events manually with location Avalanche.
* :bug:`11002` Liquity V2 proxy detection will now work correctly and proxy deployment transactions will be decoded properly.
* :feature:`-` StakeDAO V2 Curve strategy transactions will be correctly decoded with vault balances properly detected.
* :feature:`-` Morpho support is now extended to all chains rotki supports in which it is deployed including Arbitrum One, Polygon PoS, Optimism, etc.
* :feature:`-` Jito tip payment events on Solana will now be properly decoded.
* :feature:`-` rotki will now be able to decode Sushiswap RedSnwap router transactions.
* :feature:`10599` Users will now be able to bulk ignore assets, or mark assets as spam, from the account page.
* :bug:`11208` Users will now be able to use contract addresses to filter assets in asset selection fields.
* :bug:`11396` The ignore asset switch will now be properly disabled when an asset is whitelisted and show proper loading indicators during actions.
* :bug:`11395` The table filter input will now respond to the numpad Enter key when editing an filter.
* :bug:`11381` Users will no longer see a non-working edit button when viewing accounts filtered by a specific chain.
* :bug:`11380` Tags will no longer appear duplicated in the asset location breakdown view.
* :bug:`11339` Restoring the DB while background tasks that modify the DB are running will no longer result in malformed DB disk image errors.
* :bug:`11258` 1inch v6 limit order swaps will now be understood properly.
* :feature:`-` Users can now search blockchain accounts by either address or label using a single unified filter.
* :bug:`11267` PnL report generation will no longer crash when a fiat asset's price is unavailable for a swap event.
* :bug:`11197` rotki will now group the notifications for Beaconcha.in rate-limited messages to avoid annoying users.
* :bug:`-` Deposits in Curve's TwoCrypto and Tricrypto pools are now decoded properly.

* :release:`1.41.3 <2025-12-19>`
* :bug:`11166` Date time picker quick options will now work cumulatively, allowing users to go further back in time with multiple clicks.
* :bug:`11168` The history event forms will now automatically scroll to the first error and expand any collapsed sections containing errors.
* :feature:`-` The swap, asset movement and online events forms will now automatically generate a unique identifier if one is not provided.
* :feature:`-` Input fields will now display a required indicator when validation requires a value.
* :bug:`-` The calendar year navigation will no longer be limited to a 12-year range.
* :bug:`-` The calendar will now preserve the selected date when switching months or years.
* :bug:`-` rotki will now properly fall back to other indexers when Blockscout has incomplete data.
* :bug:`-` Sushiswap LP balances will now have correct balances in the LP tokens view.
* :feature:`-` Users will now be able to customize the indexer order when redecoding EVM transactions.
* :bug:`-` Swap event creation form now correctly handles user notes for multiple fee assets.
* :bug:`11146` Accumulating validators with multiple deposits will now show correct rewards and APR when exiting.
* :bug:`-` Clicking the "more years" menu in the PnL report range selector will no longer cause an error during login.
* :bug:`-` Gnosis Pay users will now be able to authenticate using Zeal Wallet.
* :bug:`-` The WalletConnect modal should now be visible under all circumstances.
* :bug:`11147` rotki will now properly detect staked GRT balances on Arbitrum after The Graph's Horizon upgrade.
* :bug:`11149` rotki will now properly pull all new Coinbase events.
* :bug:`-` Asset selection fields will now properly display ignored assets if they are already selected as the value.
* :bug:`11113` An invalid Coinbase API key in the DB will no longer prevent logging into the app.
* :bug:`-` Gas events will be editable again.
* :bug:`11108` rotki will now correctly count the number of events allowed for the tier during the PnL report
* :feature:`10832` rotki will now query and store Binance Convert trades (not supported for Binance US).
* :feature:`11086` rotki will now properly handle Kraken margin profit, loss, fee, and any other so far unsupported event.
* :bug:`11084` Indexer related backend query task will no longer randomly die.
* :bug:`11094` rotki should now process correctly all the RPCs responses from Binance SC nodes.
* :bug:`11148` Locked Curve CRV balances in the vote escrow contract will now show up correctly.
* :bug:`-` Google calendar sync should no longer overwrite event reminder with the same title.

* :release:`1.41.2 <2025-12-05>`
* :feature:`11063` rotki has now improved the date/time range selector in the PnL report generation menu.
* :bug:`-` Fix the issue that prevented pressing Enter from submitting most forms.
* :feature:`-` Users will now see an indicator at the top if page-specific notes exist for that page.
* :bug:`` Users will be given address options when filtering by address in the accounts table.
* :bug:`-` More StakeDAO withdrawals are now decoded properly.
* :bug:`-` Transaction decoding will no longer crash when a remote error occurs.
* :bug:`-` Proper status notifications will be shown while the StakeDAO decoder cache is being queried.
* :feature:`11039` rotki will now support Coinbase's new ED25519 API key format.
* :bug:`11032` Deleted or missed Binance, Bitstamp, and Coinbase events are now properly restored when re-pulling exchange history data.
* :feature:`` Users will now be able to change the order of used indexers for EVM chains.
* :bug:`-` Curve pool native asset withdrawals will now include the pool in the event notes like withdrawals of other tokens.
* :feature:`-` rotki will now properly decode Yearn staking deposit, withdrawal, and reward claim transactions.
* :feature:`11030` rotki will now support cowswap transactions on Polygon PoS.
* :bug:`10896` Users will be able to track the progress of repulling transactions.
* :feature:`11014` Users will now be able to paste multiple market pairs to the binance market pairs input.
* :bug:`11007` rotki will now show the proper balance of locked Pendle for vePendle positions.
* :bug:`-` rotki will now properly decode Gearbox pool transactions for pools with no farming token or lp tokens beyond the pool token and underlying asset.
* :feature:`-` rotki will now support blockscout and routescan as fallback indexers for retrieving transactions when etherscan fails or does not support a given chain.
* :bug:`-` Users can now click a location in the manual balance summary on the dashboard to filter by that location.
* :bug:`-` rotki will now show the protocol icon from DS Proxy correctly.
* :bug:`11005` Fix an issue where adding a new manual balance with a custom asset/price unnecessarily fetches prices for all assets.
* :bug:`10997` Binance CSV import will now properly handle trades with different counts of spend versus buy entries.
* :feature:`9230` rotki will now provide quick options for the date time picker.
* :bug:`10979` Binance CSV import will now properly handle multiple trades with identical amounts at the same timestamp.
* :bug:`10984` Fix Binance CSV import crash when multiple trades with different pairs occur at the same time.
* :bug:`10960` rotki will now support swaps with fees in multiple different assets.
* :bug: `10964` Fix an issue where the zoom state in the net value graph resets when the price is being queried.
* :bug: `-` Curve vote escrow lock CRV extension transactions without any further CRV depositing will now be properly understood and taken into account for calendar reminders.

* :release:`1.41.1 <2025-11-14>`
* :bug:`-` Fix an issue where the warning to add a beaconcha.in API key keeps showing even if the user already added it.
* :feature:`10734` Users will now be able to specify the collectible ID of an ERC721 token in the asset manager.
* :bug:`10901` Users will now be able to change the log level without restarting the app, in the "Settings > General" menu.
* :bug:`10862` rotki will now show a warning when a Gnosis Pay or Monerium transaction is manually redecoded but credentials are missing.
* :bug:`-` rotki will now provide a clear device limit message when premium is deactivated due to exceeding the device limit.
* :bug:`10914` rotki will now query polkadot and kusama balances correctly again after their migration to asset hub.
* :bug:`-` rotki will no longer count fee in the withdrawn amount in poloniex
* :bug:`10894` rotki will now properly decode more Aave V3 transactions involving native tokens.
* :bug:`-` ERC20 transfers will no longer be missed when transaction querying fails due to network problems.
* :bug:`-` rotki will now decode more kinds of Jupiter swaps.
* :bug:`-` Fix an issue where editing the latest price of an asset in the asset page shows the wrong initial price.
* :bug:`-` Contract deployment events will now display the deployed contract address in the event notes.
* :bug:`10851` Users will be able to sort the account balance table by assets again.
* :bug:`10853` Compound V3 native token deposit/withdrawals will be properly decoded with associated balances properly detected.
* :bug:`-` 1inch limit order swaps will now be decoded correctly.
* :bug:`10849` Monerium bridge transactions that involve Arbitrum or Scroll will be decoded properly.
* :bug:`-` Uniswap V4 swaps with ETH fees paid through internal transactions will now be properly decoded.

* :release:`1.41.0 <2025-10-30>`
* :feature:`10604` Add support for Philippine Peso (PHP) as a fiat currency.
* :feature:`9396` rotki will now properly decode onchain messages sent in EVM transactions.
* :feature:`10544` rotki will now properly decode transactions for rotki sponsorship contract.
* :feature:`10681` rotki will now provide an option in history events to persist filters when navigating between pages.
* :feature:`-` rotki will now be able decode Jupiter swaps on Solana.
* :feature:`9490` rotki will now properly handle Uniswap V4 transactions and LP balances in all supported chains.
* :feature:`10630` Users will now be able to re-pull missed history events from exchanges.
* :feature:`10637` rotki will now properly handle Runmoney.app transactions and balances in Base.
* :feature:`9972` rotki will now properly handle Quickswap transactions and LP balances in all supported chains.
* :feature:`-` Users will now be able to apply custom accounting rules to a specific event or group of related events without affecting existing rules.
* :feature:`10321` Users can now delete multiple events in the history events section.
* :feature:`9133` rotki will now properly decode wrapping stETH into wstETH and vice versa.
* :feature:`-` Giveth donation transactions on Polygon PoS will now be properly decoded.
* :feature:`-`: Uniswap V2 transactions will now be decoded correctly on all supported chains rather than just on mainnet.
* :feature:`-`: Users will now be able to search for a chain when adding a new evm chain asset.
* :feature:`10006` rotki will now be able to decode Balancer v3 transactions and LP balances in all supported chains.
* :feature:`-` Cowswap in BNB smart chain is now supported.
* :feature:`-` Monerium users will be able to authenticate just by signing in with monerium via oauth.
* :feature:`-` OKX users of EEA or US will be able to choose their location and use the OKX api properly again.
* :bug:`-` Filtering of events by accounts will now only include tracked accounts and exchange labels.
* :bug:`10652` Cowswap swaps with a missing `fullAppData` field will now be properly decoded.
* :bug:`-` Monerium aave v3 events will now always have the earn event at the end.
* :bug:`-` Cowswap swaps that use the new ethflow contract or route through Spark Savings now decode correctly.
* :bug:`-` Unwrapping WETH now properly records the ETH received as a redemption of wrapped tokens.

* :release:`1.40.1 <2025-09-15>`
* :bug:`10602` Users will be able to edit EVM swap events, even if the asset is ignored.
* :bug:`-` Users will now be able to add EVM and EVM swap events from the "Add new event" button on top.
* :feature:`-` Users will now be able to see the balance in these currencies: AED (United Arab Emirates Dirham), CZK (Czech koruna), ILS (Israeli new shekel), and MXN (Mexican Peso)
* :bug:`-` Blockchain queries will no longer fail when certain nodes return empty responses.
* :bug:`-` Editing a solana token will no longer set the asset type incorrectly.
* :feature:`10591` rotki will now detect eligibility for the Linea Airdrop.
* :bug:`-` Users will now be able to see the transaction hash of the deposit/withdrawal for the exchange asset movement event.
* :bug:`10585` Token balances on mainnet Summer.fi proxy accounts will now be detected properly.
* :bug:`-` Manual current prices are now properly saved as historical prices for use in balance graphs and charts.
* :bug:`10578` rotki now has improved checks on usernames.
* :bug:`-` rotki will now properly decode Paraswap swaps made using smart wallets.
* :bug:`10570` Adding/editing an EVM event with a transaction hash not present in the DB will now pull the transaction from onchain.
* :bug:`-` Balancer V2 swaps that swap multiple times before reaching the desired token or that swap to the chain's native token will now be properly decoded.
* :bug:`10556` Editing ZKSync lite history events will be possible again.
* :bug:`-` Beefy Finance reward pool and boost vault tokens will now be properly priced.
* :bug:`-` Account delegation transactions will now be properly decoded and processed.
* :feature:`-` OpenOcean arbitrum rewards transactions will now be decoded correctly.
* :bug:`-` Curve swap transactions that use the new router will now be decoded properly across supported EVM chains.
* :bug:`-` Fix an issue where the buttons to refresh Gnosis Pay and Monerium events were always disabled initially.
* :bug:`10517` Morpho transactions that perform multiple actions in one go are now decoded properly.
* :feature:`-` Users will now be able to filter history events by location labels, including account addresses and exchange labels.
* :bug:`-` Analytics of transactions by protocol will now properly respect the selected date range.
* :bug:`-` All single token curve pool withdrawals should decode properly now.
* :bug:`10468` Crypto.com exchange integration should now be working properly.
* :bug:`-` Crypto.com mobile app events imported via a CSV file will now have their location label set.``
* :bug:`-` Users can now access the Solana token migration guide using the correct link.
* :bug:`10499` Crypto.com mobile app CSV imports will now properly handle limit order transactions that were previously failing to import.
* :bug:`-` Fix an issue where some amounts in the history event notes are not scrambled/blurred when the privacy mode/scramble setting is activated.
* :bug:`-` Historical price data will now display correctly for all supported assets instead of showing empty results in some cases.
* :feature:`-` Users can now manually reset cached Beefy Finance vault data to trigger re-pulling the data during decoding.
* :bug:`-` Paraswap swaps will be properly decoded when curve pool interactions are present in the same transaction.
* :bug:`-` History events status banner will no longer cause layout shifts on the dashboard.
* :bug:`10473` 1inch v6 swap transactions are now more accurately decoded.
* :bug:`-` rotki won't fail to check the premium status under specific conditions.
* :bug:`-` Users will be able to see the history event location label, even if the scramble setting is enabled.
* :bug:`-` Exchange trade events will now properly show the exchange name in the location label field.

* :release:`1.40.0 <2025-08-15>`
* :bug:`-` Fix an issue where the selected filter suggestion is sometimes cleared in the combined filter.
* :bug:`10439` Fix an issue where the ETH breakdown on an account isn't filtered, displaying the ETH breakdown from all chains and accounts.
* :bug:`10419` Fiat income events will be properly counted as taxable profit.
* :bug:`10309` Users will now be required to specify the market pairs when adding a Binance API key to avoid rate limiting and getting stuck when querying the historical events.
* :feature:`-` Users will now be able to persist privacy mode and scramble settings through an interface-only setting.
* :bug:`10347` rotki will prioritize the native token in the asset selector on the on-chain send menu.
* :bug:`10344` Users will now see the net worth on the tray that respects the scramble setting.
* :bug:`-` Fix CowSwap swaps not being decoded properly in some cases.
* :bug:`-` Optimism L1 gas fees will now be properly counted on all transactions.
* :feature:`-` All CSV imports will now show warnings when duplicate entries are found.
* :feature:`-` rotki will now decode reward claims via Merkl, including Morpho rewards distributed through Merkl.
* :feature:`-` The eth2 daily stats functionality has been removed as it was deprecated for over a year and there was no reliable source of query for them.
* :bug:`-` Liquity debts now appear as liabilities in dashboard balances where it was previously missing.
* :bug:`-` Fix the issue where the prices for the asset group are not displayed and keep loading.
* :bug:`-` Spark balances on proxy addresses will now be properly detected.
* :bug:`-` Price queries for tokens should no longer fail when only one token query failed. This sometimes results in zero prices, making tokens look as if they disappeared.
* :bug:`-` Fix Spark protocol savings transactions decoding across all supported EVM chains.
* :bug:`-` Fix crash when processing certain L2 transactions with missing or invalid fees.
* :feature:`-` Monerium and Gnosis Pay events will be properly updated when decoding new transactions or redecoding existing events.
* :feature:`2880` rotki will now show bitcoin transactions in history events page.
* :feature:`4455` Users will now be able to see detailed information about which protocols their balances are in.
* :feature:`9016` Users can now sync the rotki calendar with google calendar, meaning rotki events generated by events processing will appear in google calendar.
* :feature:`10168` Support liquity v2 staking. Relevant liquity v2 transactions should now be properly decoded and understood by rotki.
* :feature:`9853` magpie protocol swaps in all supported evm chains will now be properly understood by rotki.
* :feature:`4467` rotki will now correctly decode Beefy Finance transactions in all supported EVM chains.
* :feature:`10169` rotki will now properly decode spark airdrop claim and staking.
* :feature:`9913` History events can now be filtered by description.
* :feature:`7768` Experimental version of crypto.com exchange integration. Test it and give us feedback.
* :bug:`-` Fix the Kraken earned asset that is not reflecting in the selected tab.
* :bug:`-` Fix the notification error where it can't query alias names for the xpub address.
* :bug:`-` Fix the asset name appearing as "undefined" in the on-chain transaction history.
* :bug:`-` Fix division by zero error when querying price for LP tokens of empty curve pools.
* :bug:`10149` Users will now be able to update the historical price within the swap event form.
* :bug:`10148` History event should not be marked as a customized event if the user only updates the historical price.
* :bug:`-` Swaps that only differ in their timestamps will now be properly imported from Binance CSVs.
* :bug:`10158` PnL reports will now properly handle events with the same timestamp.
* :bug:`10146` Users will now be able to filter assets in the history events filter if a non-EVM location is selected.
* :bug:`10150` The history events page will be refreshed automatically when an asset is ignored or marked as spam.
* :bug:`10199` Independentreserve trades, deposits and withdrawals now use the execution timestamp and not the creation one.
* :bug:`-` Re-pulling transactions should now automatically refresh and decode the newly detected transactions.
* :bug:`10377` Fix double conversion for manual balances that are in the user selected currency when they are summed for the total net worth.
* :feature:`1525` Users will now be able to refresh a single exchange in the exchange balances.

* :release:`1.39.1 <2025-06-13>`
* :bug:`-` Users will now be able to perform on-chain send transactions using older wallets such as Trust Wallet.
* :feature:`10079` Users will now be able to switch the chain directly from rotki on the on-chain page if they use WalletConnect.
* :bug:`-` For ETH staking MEV rewards the informational event will no longer be shown as it will be superseded by the combined MEV reward events.
* :bug:`-` Transaction decoding will no longer fail when encountering a certain rare case of problematic spam tokens.
* :bug:`-` Swaps receiving EURe in Gnosis that were not working for selected DEXes will now be properly decoded again.
* :bug:`-` Some specific 0x settler swaps in Optimism will now be properly decoded.
* :bug:`-` When exporting history as CSV the events will now properly appear sorted by timestamp.
* :bug:`10087` Users will now be able to use the electron app wallet bridge when using Windows.
* :bug:`-` Token detection will no longer fail when encountering certain NFTs with improper implementations.
* :bug:`10096` CSV imports for trades from rotki custom trades, uphold, cointracking, shapeshift, kucoin and blockpit should now work properly and not show only a single event per trade/swap.
* :bug:`-` Users will now be able to see the events in PnL reports without getting an error when the events don't have notes.

* :release:`1.39.0 <2025-06-04>`
* :feature:`-` DigixDAO DGD refunds will now be properly decoded.
* :feature:`-` Users will be able to perform quick actions for an asset (such as ignoring the asset) by right-clicking the asset icon.
* :bug:`-` The order of borrowing and fee events in liquity DSProxy events should now be correct.
* :bug:`-` Binance CSV import now correctly handles complex trade entries that span multiple rows.
* :bug:`-` Balancer pool token price errors are now properly handled instead of breaking portfolio snapshots.
* :feature:`-` Users will now be able to redecode the ETH block events.
* :feature:`-` Users will now be able to fetch/refresh the name, symbol and decimals for an evm token from chain data.
* :feature:`-` Hop staking merkle rewards for optimism should be properly decoded.
* :feature:`-` More Stakedao bribes should be properly decoded
* :feature:`-` Users will now be able to redecode events for only selected chains if they need.
* :bug:`-` rotki should decode newer safe multisig owner addition/removal transactions properly now.
* :feature:`9965` Users will now be able to chose which chains and addresses they can refresh history events for.
* :bug:`-` Users will now see the correct latest price on the asset chart when the currently selected currency is not USD.
* :feature:`9937` Users will now only see a failed/disconnected state when an RPC node fails to connect, the default non-connected state has been changed to Ready to avoid confusion.
* :feature:`-` Account labels will now be applied to all chains for which activity is auto-detected unless the existing labels differ between chains.
* :feature:`-` rotki will now use the Etherscan V2 api. Users won't need to create a different api key for each chain since the one from https://etherscan.io will be used for all the supported chains. Finally all non mainnet etherscan api keys are removed from the app. More information available at https://docs.etherscan.io/etherscan-v2
* :bug:`-` Newer interactions with MakerDAO (now Sky) vaults will now be properly decoded.
* :feature:`-` sDAI, DAI to sUSDS and vice versa migrations will now be properly decoded.
* :feature:`-` Users will be able to delete multiple validators at once.
* :feature:`-` rotki will now correctly decode single token withdrawals from Curve pools.
* :feature:`-` Gearbox rewards transactions are now decoded properly on all supported chains.
* :feature:`-` Aave v3 ETH deposit transactions in arbitrum using the new v3 gateway will now be decoded correctly.
* :feature:`-` Users will now see Umami protocol fees as separate entries when depositing or withdrawing on Arbitrum.
* :bug:`-` rotki will now exclude Superfluid's Constant Inflow and Outflow NFTs from your balances, fixing misleading balance summaries.
* :bug:`-` rotki will no longer incorrectly count previously owned NFTs from a collection as part of current balance.
* :feature:`-` Monerium transactions on Arbitrum and Scroll blockchains are now properly decoded.
* :feature:`-` Users can see the compact view of swap events in the history events section.
* :feature:`-` GG23 arbitrum OSS rounds and impact donation minting will now be properly recognized by rotki
* :feature:`-` Users can now manually link assets on any counterparty to assets recognized by rotki, without having to wait for a new release.
* :feature:`-` rotki will show the oracle used to display the asset price.
* :feature:`8928` Users will now have the option to keep the table sorting preference.
* :feature:`9495` rotki now supports Stake DAO across all supported EVM chains, including balance tracking.
* :feature:`-` Now free users can change the theme to dark mode too.
* :feature:`8012` rotki will now support Pendle Finance, with related historical events properly decoded and correct prices and balances shown.
* :feature:`9570` rotki will now support Curve loans from crvUSD markets, correctly decoding associated events and detecting balances. CrvUSD peg keeper updates will also be decoded correctly.
* :feature:`-` Users will be able to send tokens on-chain through rotki.
* :feature:`9592` Users will now be able to re-pull missed transactions.
* :feature:`9600` rotki will now correctly decode swaps going through the rainbow router on all supported chains.
* :feature:`-` Some more gitcoin rounds are added to rotki. Especially the new retro funding rounds.
* :feature:`9571` rotki will now correctly decode Curve Savings transactions.
* :feature:`-` rotki will now support optimized Curve pools like the USDC-EURe pool in Arbitrum.
* :feature:`9592` Users can now force a query of EVM transactions for specific time periods to recover missed transactions.
* :feature:`9239` Users will now be able to sort the PnL events table.
* :feature:`9496` rotki will now correctly decode Curve Lend staking deposits, withdrawals and reward claims in all supported EVM chains.
* :feature:`9267` rotki now supports decoding of Aerodrome and Velodrome lock transactions, tracking locked balances, and automatic reminders for lock expirations.
* :feature:`9145` Deposits and withdrawals from Hyperliquid will be decoded. Balances will also be queried.
* :bug:`-` rotki will now correctly decode mints of CRV from various gauges.
* :bug:`-` rotki will now correctly decode crvUSD claims from the Curve fees distributor.
* :bug:`9772` Backups of big DBs for premium users should no longer freeze the app.
* :bug:`-` Users will now be able to see the savings history for the registered Binance exchange.

* :release:`1.38.4 <2025-05-20>`
* :feature:`-` Blockscout will now be prioritized when querying block number.
* :bug:`-` Users should no longer experience a loading loop for asset information (name, symbol) on different areas of the application.
* :bug:`-` rotki password will no longer appear in the debug logs.
* :bug:`-` Ethereum and Base transaction decoding should now work fine again after the Morpho API deserialization problems.

* :release:`1.38.3 <2025-05-16>`
* :bug:`-` Fix slow history querying due to the curve DNS domain hijacking which caused us to switch to onchain queries for thousands of pools.
* :bug:`-` Users will now be able to use the filter properly after deleting the selected filter that is being edited.
* :bug:`9793` Users will now be able to add a missing accounting rule by clicking the menu on the history events page.
* :bug:`9777` Bitstamp asset movements with a fee will now load correctly.
* :bug:`9730` Fix the issue where the app breaks when the user clicks on "Ethereum Staking" in the blockchain balance summary on the dashboard.
* :bug:`-` Addresses tracked only on non-mainnet EVM networks should now also be checked for airdrop eligibility.
* :bug:`-` Fix a rare issue where the manual balance page becomes empty.
* :bug:`-` Fix a rare issue calling RPC nodes when there is an error connecting to them.
* :bug:`-` Users will now be able to see exchange locations when expanding the ETH entry under Multi Chain Assets.
* :bug:`-` Updating a protocol cache when no changes happened on a chain will now work properly.

* :release:`1.38.2 <2025-03-26>`
* :bug:`-` Fix the issue where the "Add new event here" button is missing from the "more" menu in the event group.
* :bug:`-` Fix the issue where pressing Enter while focused on autocomplete doesn't submit the form.
* :feature:`-` Add the option to refresh profiles if they are somehow not loaded.
* :bug:`-` Getting historical prices for an asset graph should not fail with RemoteError anymore.
* :bug:`-` Editing an AssetMovement with a reference should now work fine again.
* :bug:`-` Users will be able to see the address of each account within an xpub.
* :bug:`-` An exception in the last decoding step will no longer stop transaction decoding in rotki.
* :bug:`-` Failed paraswap v6 swaps will no longer fail to decode in rotki.
* :bug:`-` DXDAO orders will no longer fail to decode in rotki.
* :bug:`-` Users should now be again able to edit the underlying tokens for any pool tokens.

* :release:`1.38.1 <2025-03-14>`
* :feature:`9385` Users will see the default label using the validator index when exporting validators.
* :bug:`-` The "Ignore Errors" setting in the snapshot menu will persist after the user moves to another page or logs out.
* :bug:`-` Some Gnosis pay transactions that were missing merchant data should now redecode again properly.
* :bug:`-` "Add transaction by tx hash" is now reusable again after errors.
* :feature:`-` Allow user to filter by identifier in asset table, and asset dropdown.
* :bug:`9586` Adding a new Bitpanda exchange account should now work correctly again.
* :bug:`-` OpenOcean native token swaps should now be decoded correctly on chains where the native token is not ETH.
* :feature:`9583` Allow sorting of the PnL reports table.
* :bug:`-` Prevents too many error notifications when beaconcha.in rate limits the app for long periods of time.
* :bug:`-` Uniswap v3 swaps in ethereum using the universal router 2 will now be decoded properly.
* :bug:`-` Batched cowswap trades will no longer raise unknown token error in some rare cases.
* :bug:`9547` Bitcoin balance query should work again for users of the linux binary.
* :bug:`-` Docker users will no longer greeted with a schema error when opening a the logging page from a new tab while a session is active.
* :bug:`9624` Users will now be able to distinguish between US, Australian, Canadian and New Zealand Dollar when they are displayed by symbol.
* :bug:`-` The search filter in the currency selection dropdown will now automatic reset when the dialog closes.

* :release:`1.38.0 <2025-02-28>`
* :bug:`-` Fix selected binance trading pairs not being properly loaded when restarting rotki.
* :bug:`-` rotki will now skip balance queries for exited validators, reducing API rate limits and improving performance.
* :bug:`-` Aura positions will no longer be double counted.
* :bug:`-` Unstaked umami balances in arbitrum will no longer be double counted.
* :feature:`-` The old deprecated DeFi section is now removed.
* :feature:`-` Support for compound v3 protocol on OP mainnet has now been added. Also USDS in mainnet and AERO in BASE for Compound v3 should be seen properly now. Finally compound interactions that wrap ETH to WETH through the Compound bulker and vice versa should be seen properly now.
* :feature:`1379` For the asset amount and value graph, users can now choose to use historical events and prices as the source, instead of snapshots.
* :bug:`-` Block production events will no longer blindly trust the MEV relay for the MEV reward but instead track exact transactions sent to fee recipient as MEV reward. Also covering the rare case of multiple MEV reward transactions for a single block.
* :bug:`-` A problem with decoding WETH events in transactions from safes or other smart contracts on arbitrum will now be fixed.
* :feature:`-` Extrafi optimism incentive rewards sent directly to the wallet will now be properly seen as defi rewards.
* :feature:`-` History events export will now include the symbol or name of the asset to improve readability of entries.
* :feature:`9203` rotki will now detect Uniswap V3 balances in all supported EVM chains.
* :feature:`-` rotki will now correctly decode gitcoin profile creation and updating across supported EVM chains. Also some more gitcoin rounds are added.
* :feature:`8780` rotki will now correctly decode Spark transactions in all supported EVM chains.
* :feature:`-` In the blockchain account addition form, the "Add to all supported EVM chains" checkbox will be removed and integrated into the chain selector itself.
* :feature:`-` The blockchain accounts and balances section will now be separated for better focus and accessibility.
* :feature:`1573` rotki will now support Binance Smart Chain. Balances will be shown and transactions will be decoded.
* :feature:`-` Adds filtering by date for kraken staking rewards.
* :feature:`-` Current and historical token prices will now also be queryable via Alchemy.
* :feature:`9083` rotki will now correctly decode ParaSwap v6 swaps in all supported EVM chains.
* :feature:`-` Cowswap in base is now supported.
* :feature:`9270` rotki will now support Echo.xyz funding and refunding event.
* :feature:`9120` rotki will now correctly decode Firebird Finance swaps in all supported EVM chains.
* :feature:`7254` rotki will now correctly decode OpenOcean swaps in all supported EVM chains.
* :feature:`-` Lido and EtherFI reserve tokens will now be automatically queried.
* :feature:`-` Safepass vesting claim start events will now be properly decoded.
* :feature:`-` Hedgey voting token lockup related events will now be properly decoded and locked balances automatically detected.
* :feature:`-` Users will be now able to refresh individual general caches (Curve, MakerDAO, Yearn, Velodrome, Aerodrome, Gearbox, etc.) instead of all of them at once.
* :bug:`-` The number of notifications shown to the user will now be limited to the 200 most recent ones.
* :bug:`-` Withdrawals from Aura gauges will now be properly decoded.
* :bug:`-` Assets with zero price will again show properly when usd value threshold is not set
* :bug:`-` Bitmex balances will now be queried correctly.
* :bug:`-` Prices for Aerodrome LP tokens will now be found and the associated balances shown correctly.
* :bug:`-` A rare error with velodrome events decoding should now be fixed and the relevant events properly decoded.
* :bug:`-` Some mainnet to optimism bridging transactions that were not seen correctly will now be properly decoded.
* :bug:`9308` Fix some cases of Coinbase events that were not properly understood in rotki.
* :bug:`-` Bridging ETH from Ethereum to Optimism will be correctly decoded for new transactions.
* :bug:`-` Some specific cases of yearn v2 vault deposit/withdrawals that had problems will now be decoded properly.
* :bug:`-` Deleting an ethereum address will now remove the withdrawals cache for that address so re-adding it will now properly detect ethereum staking withdrawals again.
* :bug:`-` Fix double count of cowswap fees.
* :bug:`-` Odos airdrop will appear as claimed or unclaimed instead of as unknown.
* :bug:`-` rotki will no longer exceed the two years limit when requesting trades from Bybit.
* :bug:`-` Fix an error when merging two assets if they both appear at the same snapshot.
* :bug:`-` Allow rotki app to be minimized using the shortcut for each platform.
* :bug:`-` Deleting Kusama, Polkadot, or Beaconchain RPC URL should now work properly again.
* :bug:`-` Some curve event edge cases will now be properly decoded and accounted for.
* :bug:`-` rotki should now warn you again when gnosis pay authentication token expires.
* :bug:`-` rotki will now properly decode aave v2 to v3 migrations for polygon and mainnet
* :bug:`-` rotki will now properly decode some aave v3 wrapped eth transactions that were not decoded properly in the past.
* :bug:`-` rotki will now be able to add SAFE accounts to all the supported EVM chains at once.

* :release:`1.37.1 <2025-01-10>`
* :bug:`-` OKX balances will now include assets in the funding account.
* :bug:`-` Bybit balances in the funding account will now be queried.
* :bug:`9184` Nexo importer now supports updated format.
* :bug:`-` Recursion errors during price inquiry are now handled properly.
* :bug:`-` rotki Wrapped will no longer count transactions with ignored assets.
* :bug:`-` rotki will correctly decode all the Aura rewards claim events.
* :bug:`-` rotki will now properly detect supported protocol balances in Polygon PoS, Gnosis, and Scroll.
* :bug:`9163` Cryptocompare price queries will be handled correctly again. Fixes "the 'FVal' object is not subscriptable".
* :bug:`-` Fix a rare incorrect order when depositing and staking in curve gauges.
* :bug:`-` When querying the price of BSQ rotki will define it as the price of 100 satoshi.
* :bug:`-` Bitmex balances will now be queried correctly.
* :bug:`-` Interactions with aave via safe should no longer be missing interest events.
* :bug:`-` Aave v3 withdrawals of native assets should now have proper ordering and include interest earned.
* :bug:`9200` Editing a Kraken event to include a custom asset should no longer botch history events retrieval.

* :release:`1.37.0 <2024-12-24>`
* :feature:`7144` Users will be able to import multiple addresses into the address book via CSV.
* :feature:`5822` Users will be able to import and export blockchain accounts with the information (labels, tags).
* :feature:`-` Added an option to display leading zeros of small decimal values as subscript.
* :bug:`-` The application will now only show a single notification for multiple asset deserialization errors.
* :feature:`-` Makes the tag manager accessible from left sidebar menu.
* :feature:`7498` Adds the option for users to hide assets where the balance is smaller than a threshold amount.
* :feature:`7406` rotki will now support Aura Finance staking for Balancer pools on Gnosis Chain and all supported EVM chains.
* :feature:`7405` rotki will now support Balancer pools on Gnosis Chain and all supported EVM chains.
* :feature:`7621` rotki will now support Curve lending, with related historical events properly decoded and correct prices and balances shown.
* :feature:`8929` Blockchain aggregated balances will now display the percentage of the net value and can also be filtered by chain.
* :feature:`-` WalletConnect airdrop claiming and staking transactions are now properly recognized. WCT staked balances will also be autodetected.
* :feature:`-` Odos airdrop claiming transactions are now properly recognized.
* :feature:`-` Page for inputting external API keys has been revamped.
* :feature:`-` Added a confirmation dialog that appears when users attempt to discard changes on the form dialog, preventing accidental removal of changes.
* :feature:`8618` rotki will now support Morpho vaults on Ethereum and Base, with related historical events properly decoded and correct prices shown for vault tokens.
* :feature:`8620` rotki will now properly decode EFP (Ethereum Follow Protocol) transactions.
* :feature:`8602` rotki will now properly decode Basenames transactions and add calendar reminders for name expiry.
* :bug:`-` Monerium transactions with multiple mint or burn events in them will now properly distinguish which of the events belong to the user and only decode them.
* :feature:`-` Show upcoming events on the right side of the calendar view.
* :bug:`-` Fix the issue where clicking the link to input the Etherscan key doesn't open the correct tab.
* :bug:`8982` Fix the issue where Cmd / Alt + Arrow Left / Arrow Right forces navigation, as it should interact with user selection in text input.
* :bug:`-` Some of the Compound v3 supplied collateral that was not detected by rotki will now be properly seen as balance.
* :bug:`8983` The asset amount will be shown if only one asset is detected in an account.
* :feature:`8991` Add direct navigation to asset details when clicking on small asset icons in the blockchain balances table.
* :feature:`8981` rotki will now resolve any non .eth domains supported by ENS to addresses.
* :feature:`9005` Automatically decode all giveth staking events in Optimism and Gnosis chains. Also detect staked GIV balances for those chains.
* :feature:`-` Events related to more gitcoin rounds in Arbitrum are now properly decoded as donations.
* :feature:`-` Support Monerium integration after the v2 contracts upgrade on Ethereum.
* :bug:`9122` Properly decode 0x swaps with partial refund
* :bug:`-` Querying zksynclite balances of empty address will now be handled better by rotki.

* :release:`1.36.1 <2024-11-29>`
* :bug:`-` Coinbase deposits that appeared as withdrawals should now appear as deposits again. Would need to purge and requery coinbase to fix this.
* :bug:`-` Improve the appearance of the protocol icon in the history events section.
* :bug:`-` Enhance the look of the asset icon placeholder in both light mode and dark mode.
* :bug:`-` Fix incorrect expired subscription notifications caused by network connectivity issues.
* :feature:`-` Show the quote amount field in the trades section table.
* :feature:`-` Add location and address filters for the asset breakdown table in the asset details page.
* :bug:`-`  Fix the issue where the layout for the “Force Push” setting was misaligned on small screen.
* :bug:`8916` Coinbase events (trades, deposits/withdrawals, earn etc.) will now be properly pulled after the initial sync.
* :bug:`-` Fix the issue where some asset values show zero in the edit snapshot form.
* :bug:`-` Fix the issue where the pagination for the account table resets to the first page when the user expands the account.
* :bug:`8892` rotki will now correctly fetch Starknet token prices before May 2024 from Cryptocompare, when the ticker changed from STARK to STRK.
* :bug:`-` The airdrops directory should no longer appear under the user directory in certain circumstances.
* :bug:`-` Fix an issue that caused the token detection to fail under some circumstances involving broken tokens.
* :bug:`-` rotki won't try to query logs from slow nodes.
* :bug:`-` Refreshing the transactions while tracking a gnosis address will be faster after the first query.

* :release:`1.36.0 <2024-11-06>`
* :bug:`-` The exported file that overrides the file with the same name should have the latest modified time.
* :feature:`8793` rotki will now correctly decode the Scroll airdrop claim.
* :feature:`8663` rotki will now create calendar reminders for claiming bridge withdrawals from Layer 2 networks (Base, Optimism, Arbitrum) after the 7-day waiting period.
* :feature:`8170` rotki now supports Coinbase Prime.
* :feature:`8439` rotki will now correctly decode Ethereum/Polygon PoS bridging.
* :feature:`8809` rotki now correctly tracks bridge transactions between Ethereum and Superchain networks (Base and OP Mainnet).
* :feature:`-` Users will now be able to search for assets in the blockchain balances asset table.
* :feature:`8690` Users will be able to see related event when dealing with missing acquisitions in the PnL report.
* :feature:`7622` rotki will now support Umami Finance in arbitrum. All related historical events will be properly recognized and any balances parked in the platform will be detected.
* :feature:`-` Puffer finance airdrop and PufferXeigen airdrops are now properly seen as airdrops.
* :feature:`7540` rotki will now support Yearn V3 vaults and more V2 vaults.
* :feature:`-` Gitcoin donations for more rounds will now be properly seen by rotki.
* :feature:`7920` rotki will now create calendar reminders for airdrop claim deadlines
* :bug:`-` Extrafi lending balances when having used multiple pools of the same asset at the same time will now be properly queried.
* :bug:`-` Liquity v1 borrowing should now properly include the fee as part of the borrowing event and present proper order of borrowing coming before the fee payment.
* :bug:`8807` Binance CSVs with the new trade entry format should import correctly.
* :bug:`-` Pending AAVE to claim from staking should now appear as balance in the address that is staking.
* :bug:`-` Locked SAFE token balances for SAFE{Pass} should be properly detected during balance query again.
* :bug:`8777` ZKSync lite transactions should no longer be skipped under special circumstances.

* :release:`1.35.1 <2024-10-18>`
* :bug:`-` Decoding speed has considerably improved for transactions that are mass sending tokens.
* :bug:`-` yearn vaults data will be properly queried only once and error handling is improved.
* :bug:`8715` Fix the issue where the historical price doesn't refresh after being updated on the history events page.
* :bug:`-` EURe price will always be considered equal to EUR.
* :feature:`8696` It's now possible to input Defillama pro API keys in rotki and have higher rate limits. Buy a defillama pro key here: https://defillama.com/pro-api. Similar for coingecko pro API keys. You can get one here: https://www.coingecko.com/en/premium/pricing
* :bug:`-` During user DB upgrade if there is an irregular shutdown the previous DB backup will be properly located in the rotki data user directory and not the system temp directory.
* :feature:`-` Gnosis pay referral rewards will now be properly seen as referrals and not generic receive.
* :feature:`-` The price of vTHOR will now be properly queried.
* :bug:`8668` Changes the tag filter logic from OR to AND in the account view.
* :bug:`-` Graph delegation log queries will now query a smaller amount of events. For users who had moved graph staking to Arbitrum and ended up having over 180k transactions in their DB, this should now be fixed and the DB size should be normal again.
* :bug:`-` Fix an error querying the exit timestamp for the ethereum validators.
* :bug:`8669` Fixes double conversion for displayed price in manual balances when not using USD as the selected currency.
* :bug:`-` Better handling of failure to fetch data from yearn API.

* :release:`1.35.0 <2024-10-02>`
* :feature:`8428` Rotki will now properly decode cowswap fees and order types after 2024-03-19 by querying the cowswap API for offchain data.
* :feature:`7817` Users will be able to add CEX mapping for unknown assets from exchange notifications.
* :feature:`8528` Rotki will now limit the number of validators queried for balances for non-premium users.
* :feature:`-` Gnosis Pay cashback events will now be properly recognized in the history view.
* :feature:`-` Added support for the migration of MKR to SKY and DAI to USDS.
* :feature:`8492` Eigenlayer PEPE upgrade changes will now be properly understood by rotki. That means AVS rewards claiming, ability to restake beacon chain staked ETH and new batched withdrawals directly to the eigenpod. For more read here: https://docs.eigenlayer.xyz/eigenlayer/restaking-guides/restaking-developer-guide#pepe-release
* :bug:`-` The Manage Assets / Assets page will now show the correct assets on every page.
* :feature:`7536` Added the ability to customize the CSV delimiter in the frontend settings. Users can now choose their preferred delimiter for CSV exports.
* :feature:`8013` Added support in Optimism and Base for Extra Finance.
* :feature:`2217` Users will now be able to use Uniswap V2 and V3 as historical price oracles.
* :bug:`-` Fixed the “Show More Events” button to properly render additional events when there are more than 6, allowing it to load more as expected.
* :bug:`-` Improve the filtering UI when there are no suggestions for a filter.
* :feature:`8117` Rotki will now create calendar reminders for the end of the lock period of CRV in vote escrow.
* :feature:`8339` Users will be able to import addresses from browser wallets other than MetaMask, such as Rabby Wallet, Phantom, Rainbow, etc. Currently, only MetaMask supports the addition of multiple addresses, while the others only import the active address.
* :feature:`7349` Rotki's CSV importers will now report the number of successfully imported and total entries, and each error message will include the line number of the problematic entry.
* :feature:`8147` Users can now import data from Blockpit into rotki.
* :feature:`-` Rotki will now decode interest earned from aave v3 as independent events.
* :feature:`-` Rotki will now decode Optimism DAI bridging
* :feature:`8225` Rotki will now decode LlamaZip swaps on Optimism and Arbitrum One
* :feature:`-` The eigenlayer airdrop claim event for season 2 should now be properly decoded in the history events view.
* :feature:`8116` Rotki will now decode Gnosis chain omnibridge token bridging
* :feature:`-` Rotki will now decode payments for cowswap vCOW claims
* :feature:`8378` Rotki will now decode zksync lite withdrawals
* :bug:`` Change the flow for importing addresses from MetaMask. Instead of automatically proceeding with the imported addresses, they will only be displayed in the text input, for better clarity.
* :feature:`7629` Rotki will now decode all the swap events done via Odos v1 and v2.
* :feature:`4457` Rotki will show links to CoinGecko and CryptoCompare on the asset detail page if they exist.
* :feature:`8101` Failed transactions will now be displayed as failed and not just show "burned gas" event only.
* :feature:`-` Transactions claiming SAFE tokens from vesting will now be properly decoded.
* :feature:`-` Transactions locking, unlocking and withdrawing SAFE tokens will now be properly decoded. Also any locked SAFE tokens will be automatically detected and their balance counted.
* :bug:`8535` Users won't see their total net worth duplicated when tracking NFTs as tokens.
* :bug:`-` rotki will now decode the events of all the velodrome pools which were getting skipped before.
* :bug:`8477` rotki will now properly decode very old Arbitrum bridge withdrawals.
* :bug:`-` rotki will now decode the swaps done on velodrome v2 in the right order.
* :bug:`-` ZKSync Era tokens will now have prices queried properly by defillama.
* :bug:`-` rotki will now query TheGraph delegations only for the addresses that interacted with the protocol.
* :bug:`-` rotki will now process all the kraken events during PnL report.
* :bug:`-` Fixes a bug that was causing rotki to always query curve for new pools.
* :bug:`8043` Informational events won't trigger price queries.
* :bug:`8452` Fix Monerium integration after the v2 contracts upgrade.

* :release:`1.34.3 <2024-08-20>`
* :feature:`-` Generic events can now be created or imported with location being bitcoin, bitcoin cash, polkadot and kusama.
* :bug:`-` Importing events with generic import will no longer create a fee event if the fee is zero. Before it was not creating one only if fee was omitted.
* :bug:`-` Fix an error introduced in 1.34.2 that was creating snapshots more frequently than expected.
* :bug:`8350` Users will no longer be able to add duplicate names for an address for all evm chains to the address book.
* :bug:`-` Eigenlayer native restaking exited balances residing in eigenpod will no longer be double counted.
* :bug:`8397` Active/exited validators will now be properly displayed and filtered for validators that are tracked but the withdrawal address is not. This applies to protocols such as eigenlayer.
* :bug:`8414` Detected tokens will no longer randomly disappear from a tracked address if new events are processed.
* :bug:`-` It will now be possible to refresh counterparty data if loading initially fails.

* :release:`1.34.2 <2024-08-09>`
* :bug:`-` Users will be able to filter by event subtype in the history events view.
* :feature:`-` New event type/subtype combinations added. Receive/payment to receive a payment for something, Spend/payment to pay for something, Receive/Grant to receive a grant. Accounting wise they are treated like normal spend/receive and receive donation respectively but it helps with filtering and categorization during history searching.
* :bug:`-` Fix issue where ETH from staking doesn't appear under the ETH breakdown on the dashboard.
* :bug:`8334` Importing addresses from MetaMask should work when multiple browser wallets are installed.
* :bug:`-` rotki will now properly run background tasks when logging out and logging in again.
* :bug:`-` The task to read new curve pools from the chain will be faster now.
* :bug:`-` rotki will now detect new tokens right after finishing decoding new events.
* :bug:`-` The detection of account activity in new evm chains has been improved to avoid false positives when the account has been only sent spam tokens.
* :bug:`8169` Prevent a recursion error when querying the price of a token.

* :release:`1.34.1 <2024-07-24>`
* :bug:`-` Eigenlayer LST pending withdrawals that have been completed should no longer count as user balance.
* :bug:`-` Assets section will now show correct number of assets on any page when excluding ignored assets.
* :bug:`-` Windows backend restart will no longer hang when users update their assets.
* :bug:`8262` Prices of HOP LP tokens will now properly show up for all pools.
* :bug:`8261` Windows users will no longer be greeted with an unhandled exception dialog when closing the application.
* :bug:`8263` Fixes manual pagination not working.
* :bug:`-` Replaced the dependency that was causing issues to start the app to users with CPUs not supporting AVX.

* :release:`1.34.0 <2024-07-12>`
* :bug:`-` Adding xpubs with derivation paths that include hardened nodes will not give an error anymore.
* :bug:`-` Xpub keys without any addresses will now show properly in the accounts bitcoin accounts table.
* :bug:`-` Adding a manual price of a newly added asset will now get saved, and will not disappear after restart.
* :bug:`-` Coinbase staking reward events should now be shown.
* :bug:`-` Governance abstain votes will now be properly decoded.
* :bug:`-` Claimed and unclaimed airdrops of the same asset will now show properly.
* :bug:`-` Editing the passphrase for OKX exchange will now work properly.
* :feature:`8193` Coinbasepro support is removed since the exchanges no longer exist.
* :feature:`8071` Airdrops can now be filtered by a new status: missed. Meaning airdrops for which the user was eligible, the cutoff time has expired and no claim event is seen.
* :bug:`-` Deposit events in Aave will now show in the correct order.
* :feature:`3971` Show the total collateral ratio in the Liquity Trove section.
* :feature:`2323` Add support for Huobi exchange.
* :feature:`-` Curve vote escrow locking and withdrawal events will now be properly decoded on ethereum mainnet.
* :feature:`-` Curve fee distributor claim events will now be properly decoded on ethereum mainnet.
* :feature:`7431` Curve events and balances are now decoded and detected on all supported evm chains.
* :bug:`8088` Fix bug where the day names could be wrong on the calendar page.
* :bug:`-` Some votium bribe claims which were not properly decoded before will be now.
* :bug:`-` Some 1inchv4 swaps that were not decoded fine will now be properly decoded.
* :feature:`-` Defisaver automation subscription activation and deactivation events will now be properly decoded.
* :feature:`7722` Users can now export history events in their selected currency.
* :bug:`-` ENS transaction events involving new owner for a name/subname and address changing should now be decoded properly.
* :feature:`7544` Gearbox protocol events and balances are now decoded and detected on all supported evm chains.
* :feature:`-` HOP governance events will now be properly decoded.
* :feature:`7974` Users will now be able to filter manual balances by asset, label and location.
* :feature:`5103` rotki will now automatically detect tokens along with their balances if the setting has been turned on. Set to true by default.
* :feature:`7675` Users will now be able to export & import accounting rules.
* :feature:`8003` 1inch v6 events should now be properly decoded for all supported EVM chains.
* :feature:`7981` Circle's CCTP bridge transfers are decoded properly for all supported EVM chains.
* :feature:`7202` Hop protocol related events and balances of staked tokens should be now decoded and detected properly.
* :feature:`-` rotki decodes transactions and detects balances related to Blur staking.
* :feature:`8030` Cowswap in arbitrum is now supported.
* :feature:`1633` rotki now supports AAVE staking.
* :feature:`7568` Eigenlayer native restaking events are now properly decoded and balances in native restaking eigenpods or the delayed withdrawal system are automatically detected.
* :feature:`6115` Now free users can filter history events too.
* :feature:`7570` Users can choose whether to automatically force-push when a time discrepancy warning occurs during automatic database sync.
* :feature:`-` Degen airdrop 2 season 3 claim event should now be properly decoded in the history events view.
* :feature:`-` The eigenlayer airdrop claim event should now be properly decoded in the history events view.
* :feature:`8007` All votes in Arbitrum DAO will be decoded properly now.
* :bug:`-` Users will be able to proceed with conflict resolution in the rare case that a duplicate asset appears in conflicts.
* :bug:`8022` When there are NFTs valued in different assets sorting them by fiat price will show the correct price.
* :bug:`-` Fix the issue where the popup notification breaks the experience when the notification sidebar is already open.
* :bug:`-` Stakedao bribe claims older than January 2023 will now also be properly decoded.
* :bug:`-` Compound finance COMP claim cases that were not decoded correctly should now appear fine.
* :bug:`-` Fix an issue where some tokens weren't properly detected in scroll.
* :bug:`-` Balances will get updated properly when removing a validator.
* :feature:`-` Paladin bribe claiming events should now be properly decoded.
* :bug:`8137` Uniswap V3 NFTs for positions that have been exited won't appear in the NFTs balances.
* :bug:`8095` PnL will be correctly calculated for validators exiting with a balance above 32 ETH.
* :bug:`-` Scroll decoders will now work as expected.
* :bug:`-` Events claiming veCRV bribes from Gauge Bribe v2 will now be properly decoded.
* :bug:`-` Complicated cowswap trades that were detected as part of another DEX should now be properly decoded.
* :bug:`-` Some old gitcoin bulkcheckout and claim matching funds events that were not decoded properly, will now appear correctly.
* :bug:`-` ETH withdrawals and mint events will now be properly decoded in Aave.
* :bug:`-` rotki will be able to connect with RPC nodes that provide their chain number using hex values.
* :feature:`-` Properly decode all drips v1 transactions in ethereum mainnet and Polygon.

* :release:`1.33.1 <2024-05-29>`
* :bug:`-` Fix the issue where airdrops aren't properly filtered by status.
* :bug:`7791` Killing the rotki processes in Windows should now work fine and no zombie processes should remain. In turn this should also make the auto upgrade work for Windows.
* :bug:`7905` rotki will now properly show the decoding progress of zksync-lite transactions.
* :feature:`7358` Added support for detection of staked GRT tokens on Arbitrum.
* :bug:`-` Fix the issue where the MATIC amount always shows as zero in the Polygon balance table.
* :bug:`7915` Show OKX balances locked in active trades.
* :bug:`-` Periodic detection of spam tokens won't consider spam those tokens that have been whitelisted.
* :feature:`-` rotki now optionally can use the decentralized TheGraph service. You can get a free api key at https://thegraph.com/studio/apikeys/
* :feature:`7816` rotki should now support the new coinbase api key format from the coinbase develop portal.
* :bug:`-` Compound v2 transactions containing also flash loans of same asset type will now be properly decoded.

* :release:`1.33.0 <2024-05-08>`
* :feature:`7798` rotki now accurately decodes transactions on the Kyber swap aggregator across all supported chains.
* :feature:`-` Users will now be able to delete transactions and the associated events in history events.
* :feature:`7074` rotki provides a calendar view where users can add and track events related to their activities. Users can also set reminders to perform actions associated with these events.
* :feature:`-` Claiming the harvest finance hack compensation grain airdrop will be properly shown as airdrop claim in the history events.
* :feature:`-` Claiming the pickle finance hack compensation cornichon airdrop will be properly shown as airdrop claim in the history events.
* :feature:`-` Omni airdrop claims are properly decoded and omni airdrop eligibility is shown in rotki's airdrop list.
* :feature:`7084` Compound v3 events will now get decoded and its assets and liabilities will be shown on the dashboard properly.
* :feature:`-` Users will now be able to navigate the page (go back or forward) using the keyboard shortcuts "Cmd + Left Arrow" or "Cmd + Right Arrow".
* :feature:`3617` ZKSync lite is now supported as a chain. Balances are detected and history of the activity of all your tracked addresses for zksync lite will now be visible in the history events section.
* :feature:`-` fluence dev rewards airdrop claim events will now be properly decoded in the history events.
* :feature:`-` rotki will now properly decode the transactions for bridging to and from Scroll.
* :feature:`7708` rotki now properly decodes all native to/from wrapped token transactions (e.g. ETH<->WETH, Matic<->WMatic) on all supported EVM chains
* :feature:`6636` Aave v3 positions and liabilities will now be properly shown in the dashboard.
* :feature:`7423` Users will be able to sort address book entries by displayed name and address.
* :feature:`7086` Added support for GMX v1 in Arbitrum.
* :feature:`7281` rotki will now properly decode the transactions done on Aave v2 and v3 on all the supported chains.
* :feature:`2698` Users can now manually link assets on their exchanges to assets recognized by Rotki, without having to wait for a new release.
* :feature:`-` rotki will now properly decode the Uniswap V3 events on other supported chains.
* :feature:`5978` rotki will now properly decode the swaps done via the 0x protocol.
* :feature:`-` The claim event of the Degen airdrop 2 will be correctly decoded.
* :bug:`-` Binance balances will now include funding wallet's balances.
* :feature:`-` rotki now supports Coinbase transactions using Advanced Trading.
* :bug:`-` Velodrome and Aerodrome LP pools will now refresh properly.
* :bug:`-` Fix a bug where the custom price is not applied in the balance view under the account table.
* :bug:`-` Deleting an EVM RPC node will no longer fail sometimes with a "Can't delete etherscan node" error. Additionally non-mainnet etherscan nodes are no longer deletable.
* :bug:`-` Nigerian Naira should be correctly detected in binance.
* :bug:`-` Kraken balances in new yield-bearing products and automatic staking for new kraken users should now appear properly.

* :release:`1.32.2 <2024-03-15>`
* :bug:`7531` rotki will now prioritize manual prices above other price oracles and calculations.
* :bug:`-` rotki will display NFT prices correctly across all asset types.
* :bug:`7572` Fix issue where coinbase data query could result in an error popup.
* :bug:`7611` USDT balances and trades in bitcoin.de should now work properly.
* :bug:`-` Sending money to SEPA or bridging with the BurnFrom monerium signature will now be properly decoded by rotki.
* :bug:`-` Fix issue where long label in manual balances breaks the alignment of chain names.
* :bug:`-` If saving a setting fails, error messages will no longer disappear automatically.
* :bug:`7532` Curve LP token price calculation should now be correct.
* :bug:`-` All the curve pools in ethereum should be queried again.

* :release:`1.32.1 <2024-02-23>`
* :bug:`-` rotki will now automatically update the local airdrops' CSVs when needed, without manually deleting them.
* :bug:`-` Fix the issue where an incorrect amount of ETH is displayed in the Loopring account table.
* :bug:`-` Binance lending positions and rewards will get properly decoded and displayed again.
* :bug:`7488` Show tags in multi-lines when multiple to avoid horizontal scroll.
* :bug:`7497` In ETH staking view execution rewards should now be counted properly. MEV reward and block reward should not both be counted if recipient is not tracked.
* :bug:`7522` Invalid ENS names shouldn't stop the decoding process anymore.
* :bug:`-` Removing an address from one of the EVM chains won't affect the decoded events in other chains anymore.
* :bug:`-` ETH withdrawal events should now be taxable again if the setting for their treatment after withdrawals enabled is on (which is by default).
* :bug:`-` Invalid data in airdrops' CSVs or JSONs will now get ignored to show the rest of the valid data.

* :release:`1.32.0 <2024-02-16>`
* :feature:`7383` rotki will now update airdrops' data remotely without needing to update the app.
* :bug:`7435` Fix the issue where, in rare cases, users receive a JavaScript error popup when minimizing the window.
* :feature:`7357` rotki will now properly detect and decode Shutter token airdrop and delegation.
* :feature:`-` Transactions contributing to Juicebox campaigns, such as the Free Alexey and Roman from Tornado, are now properly decoded.
* :feature:`-` Octant epoch reward claiming transactions are now properly decoded.
* :feature:`6460` rotki will now properly import the trades from the CSVs that are exported from Kucoin.
* :feature:`7018` rotki will now save the labels for a blockchain account in the address book. If a name is already present in the address book for that blockchain account, Name Priority setting in 'Frontend-only Settings' section is used to determine which one to keep. Addressbook is prioritized by default.
* :feature:`-` rotki is now available in French.
* :feature:`-` Tokens deposited in EigenLayer will now be tracked.
* :feature:`-` Aerodrome transactions in BASE will now be properly supported.
* :feature:`-` Notes for governance votes will include the reasoning if it was provided in the transaction when voting on-chain.
* :feature:`7214` Swaps done through Paraswap Augustus on Ethereum, Arbitrum, Optimism, Polygon, and Base chains, will now get properly decoded in the history view and will be taken into account during accounting.
* :feature:`7027` Monerium transactions are now decoded as mints and burns. If the user provides monerium credentials then a periodic task pulls data from the monerium API and the transactions are enriched with actual banking data and/or with bridging data from chain to chain.
* :feature:`7176` The exported CSV for PnL Report now contains a label of the address in notes, if available.
* :feature:`7146` The exported CSV for PnL Report now contains an Asset column with symbols.
* :feature:`6254` Users can now stop the execution of long-running queries.
* :feature:`7092` Users of metamask swaps will now see them properly decoded in the history view and have them taken into account during accounting.
* :feature:`-`  Bridging transactions across all EVM chains done via socket will now be decoded properly.
* :feature:`7051` Users will be able to add a custom price directly from the asset overview page.
* :feature:`-` Arbitrum's governance votes should now be decoded properly.
* :feature:`4841` The rotki data directory is now more organized.
* :feature:`-` Transactions that have interacted with the WXDAI contract are now properly decoded.
* :feature:`1574` Interactions with the ygov.finance contract are now decoded.
* :bug:`7276` Fix the issue where Uniswap v3 positions are counted twice for the net worth.
* :bug:`7147` rotki should no longer query price multiple times for the same asset across different chains.
* :bug:`-`  Whether an airdrop has been claimed or not will be properly detected again for the supported airdrops.
* :feature:`7399` Transactions involving the Savings xDAI contract at gnosis will now be properly decoded.
* :bug:`-` Incorrectly processed kraken events should no longer occur.
* :bug:`-` It should no longer be possible to merge the same asset to itself, thus botching the asset in your database.
* :feature:`-` Transactions burning vested vCOW to claim COW tokens will now be properly decoded for both gnosis chain and ethereum mainnet.
* :bug:`-` Fix an issue where kraken instant swaps could have an invalid type for fee events.
* :bug:`-` Querying coinbase data should no longer show 404 error if the user has too many accounts and tries to query trades or deposits/withdrawals.

* :release:`1.31.3 <2024-01-31>`
* :bug:`-` The history events section will have correct pagination for free users, with all the events showing correct sub-events.
* :bug:`7359` NFTs should be queried and displayed properly again.
* :bug:`7362` Filtering by customized events in the free version should work fine again.
* :bug:`-` Premium sync failure will now appear in the toolbar indicator instead of showing a notification.
* :bug:`-` Importing sell trades via rotki generic trades CSV import will now work properly again.
* :bug:`-` All Gnosis bridge dai events from ethereum to gnosis chain should now be decoded properly.
* :bug:`7526` Liquity trove LUSD borrowing fee and stability pool LQTY frontend fee will now be properly shown and processed by rotki.
* :bug:`-` USDT will be processed correctly when importing events from nexo.
* :bug:`-` Failure to resolve etherscan api or hitting maximum backoff after too many retries will now no longer raise an exception.
* :bug:`-` Some coinbase trades imported via the API should no longer show negative amounts. If you see negative amounts, purge and repull coinbase data.
* :bug:`-` The defillama oracle should now work correctly with tokens in arbitrum and binance.
* :bug:`-` Removing exchanges will also remove them from the setting of non syncing exchanges.

* :release:`1.31.2 <2023-12-22>`
* :bug:`-` Importing timestamp in CSV in scientific format should now work without errors.
* :bug:`7123` Adding an EVM EOA address that has only withdrawals/blocks activity will no longer fail.
* :bug:`7082` Now disabling sync for an exchange instance won't prevent other instances in the same exchange from querying new trades.
* :bug:`7071` Fix the issue where users on mobile devices need to scroll to login.
* :bug:`7120` Fix the issue where after removing an exchange key, an error notification is shown.
* :bug:`7115` Fix the issue with decimal point for amount input.
* :bug:`7119` Removed bittrex as an exchanged added via api key since it has shut down. But users can now import bittrex CSVs in order to get their history into rotki.
* :bug:`-` Bitmex history queries should now work properly again after Bitmex changed their API without versioning.
* :bug:`1863` Bitstamp deposit/withdrawals should now also show the address and transaction id.
* :bug:`7075` Coinbase api should now be usable again. Additionally history retrieval speed has improved by orders of magnitude.
* :bug:`-` Fix the issue where user profiles on the login screen are empty after logging out.
* :bug:`-` Now users will be able to see the most recent assets without restarting the app when filtering by owned assets in the assets view.
* :bug:`-` Withdrawal events for ethereum staking will now respect accounting rules.
* :bug:`7059` Fix the issue where adding an account via MetaMask is not working.
* :bug:`7057` Fix the issue where the app restarts when the file upload button is clicked.
* :bug:`-` rotki should no longer try mainnet uniswap onchain price queries for other evm tokens and errors should be handled better

* :release:`1.31.1 <2023-12-06>`
* :bug:`-` Fix the bug that causes the error screen to appear strangely in dark mode.
* :bug:`7012` Fix issue where the title for the statistics card are missing.
* :bug:`7039` The edge case of a failed eth_call during initialization of decoders will no longer crash the user login task.
* :bug:`-` Users will be able to see the address of the asset instead of the redundant asset name in the "Managed Assets" view and in the "Newly Detected Tokens" view.
* :feature:`7015` Users will be able to sort the blockchain accounts by displayed name.
* :feature:`7024` When a Uniswap-V2 or Sushiswap deposit gets decoded it will update the default symbol of the LP token to include information about the underlying tokens.
* :bug:`7017` Fix the issue where clicking on the chain in the blockchain balance summary didn't show the correct section.
* :bug:`6999` Chai token balances should not appear doubled under certain conditions.
* :bug:`-` Fix styling issue with the lock icon for "Add collateralization ratio watcher" for non-premium user.
* :bug:`-` Fix issue where the reports page cannot be loaded if there is old report from older version.
* :bug:`-` Fix the issue where the app freezes for a few seconds on logout.
* :bug:`7009` PnL reports with an old type of event (such as DailyStats) following a swap will no longer fail with an exception.
* :bug:`6998` If a username contains a '.' the user will now be able to log in properly again.
* :feature:`6885` Users can now specify EVM chains for which no activity will be auto-detected by rotki.
* :bug:`-` The welcome message at first login after a version upgrade will now have the correct link to the release notes.
* :bug:`-` Swaps using 1inch where the Uniswap V3 decoder processed part of the transaction will be correctly decoded now.
* :bug:`-` Creating, editing and deleting accounting rules will now update warnings when rendered events get affected in the history view.
* :bug:`-` Showing a page with a history event with a non-recognized type/subtype combination will no longer stop the page from loading due to an error.

* :release:`1.31.0 <2023-11-24>`
* :feature:`-` Oneinch v3 swaps should be supported in Ethereum mainnet.
* :feature:`-` Attestation events for the Ethereum Attestation service in Mainnet, Optimism, Arbitrum One and Base will be properly shown to the user.
* :feature:`-` Compound v3 reward claims should now be shown properly
* :bug:`-` Uniswap Swaps with the Universal router would be decoded correctly.
* :bug:`-` There will be no duplicated balances in cases where the native token balance is zero.
* :bug:`-` Fix the issue where users sometimes encounter timeout errors when importing assets from a zip archive.
* :bug:`6871` Ethereum staking withdrawals querying should now work fine again.
* :feature:`6439` Users can filter historical events to display only customized events.
* :bug:`6548` Users will no longer be blocked by a persistent modal dialog while premium sync is uploading.
* :bug:`-` Replaces snowtrace.io with avascan.info as the default explorer for Avalanche C-Chain
* :feature:`-` Users will be able to create custom rules for accounting.
* :bug:`-` Fix the issue where pinned PnL report errors (missing acquisitions and missing prices) become empty when the user moves to another page.
* :feature:`-` Migrating MATIC to POL in ethereum mainnet is now properly decoded.
* :feature:`-` Users can now see if any of their addresses have vCOW available to claim from the CoW Protocol airdrop.
* :feature:`-` Golem's GNT->GLM migration events will now be properly detected.
* :feature:`6688` Add support for Woo Centralized Exchange
* :feature:`-` Users will be able to modifying (add/edit/delete) all history events types.
* :feature:`-` Users will be able to customize the accounting rule for historical events.
* :feature:`-` Octant GLM locking/unlocking events will now be properly detected and shown to the user.
* :feature:`6733` Added support for detection of GRT tokens delegated to indexers in The Graph protocol (amounts including rewards).
* :feature:`-` Binance CSV importing will now recognize more entry types.
* :feature:`6712` The Graph protocol support has been added. The events related to delegator staking now will be properly displayed and accounted for.
* :feature:`5843` Velodrome is now supported in Optimism. Related transactions should be decoded properly and shown in human readable format and any balances in Velodrome auto-detected.
* :feature:`630` Users will be able to export history events to CSV.
* :feature:`6582` Users will be able to see skipped external events on the history events page, export them to CSV, and reprocess those events.
* :feature:`6621` Transactions involving the SDAI contract will now be properly decoded.
* :feature:`-` Base support has been added. Balances will be shown, transactions pulled and decoded and taken into account in the PnL report.
* :feature:`1591` Gnosis chain support has been added. Balances will be shown, transactions pulled and decoded and taken into account in the PnL report.
* :feature:`-` ENS and DIVA governance voting related transactions will now be properly decoded and shown to the user.
* :feature:`6275` Transaction events from bitstamp CSV can now be imported
* :feature:`-` Properly decode optimism bridge 2 step withdrawal proving transactions
* :feature:`2000` Users will now have the ability to filter between claimed and unclaimed airdrops.
* :feature:`-` Transactions bridging from/to Base using the official bridge will be now decoded.
* :bug:`-` History event header will now be visible only on mobile.
* :bug:`6647` When PnL report generation is finished, users will not be redirected to the report page, but will get notified instead.
* :bug:`6667` Wrong ENS name should no longer be reported for some edge case of ENS actions and the name should also appear in more events than before.
* :bug:`-` Aave v2 accounting for deposit interest profit and borrow payback loss should now work correctly again.
* :bug:`6717` Fixes an issue causing the graph for some multichain assets to not be displayed correctly.
* :bug:`6169` Handle some kraken event categories better and show them in the UI. Categories like failed withdrawals, moving funds from/to staking and credits of forked assets or delisted asset trades.
* :bug:`-` Users will be able to import custom assets from the assets backup file.
* :bug:`-` Fix issue for some users where the datepicker field is not automatically filled with current datetime
* :bug:`-` Fix issue with editing ledger entries whose rate is not set.

* :release:`1.30.2 <2023-09-21>`
* :feature:`-` Improved support for importing Binance CSV files.
* :bug:`6625` Error text when merging assets will now appear properly.
* :bug:`-` ENS registrations that involve a refund to the user due to paying too much should reflect the proper amount in the decoded event.
* :bug:`6597` Transactions involving ENS labelhashes with odd number of digits will now be decoded correctly and the entire decoding process should not halt if they are encountered.
* :bug:`-` Substrate balances in the blockchain & accounts view will now display correctly.
* :bug:`6587` All Kraken special & staking assets, like staking assets bonded for a specific time will now be handled properly.
* :bug:`-` Pointed to the new yearn finance API domain.
* :bug:`-` rotki will now prevent users from merging EVM tokens.
* :bug:`6550` Custom imported rotki events will now be taken properly into account in PnL and shown as recognized in history events view.

* :release:`1.30.1 <2023-08-23>`
* :bug:`-` Last premium DB upload will now show the last known DB upload time from the remote and not the time the local app did its last upload. This is important for people using multiple machines.
* :bug:`6528` Spam assets will be synced across accounts sharing the same globaldb and won't be queried during token detection.
* :bug:`-` Removed deprecated "Reset DB button" from the aave/yearn view.
* :bug:`6524` Premium users will be able to explicitly request to force push their local DB to the server backup properly again.
* :bug:`-` Fix an issue where certain gitcoin donations were not detected in optimism and where the big transfer to the contract which later splits into the donations was mistakenly kept.

* :release:`1.30.0 <2023-08-17>`
* :feature:`6444` Users will now be able to see the asset graph in asset collection view.
* :feature:`6274` Staking events from cointracking CSV can now be imported properly
* :feature:`6041` Add external service timeout settings.
* :feature:`6426` Users will now be able to import their BitMEX wallet history files.
* :feature:`-`  Gnosis safe transaction execution or failure is now properly shown in the decoded history events.
* :feature:`-`  The database size for users who have EVM transactions of any chain is now greatly reduced. Some databases had a reduction of up to 40%.
* :feature:`6033` Optimism gas calculation is now correctly taking into account L1 gas fees.
* :feature:`-` Optimism governance votes that include parameters should now be decoded properly.
* :feature:`-` Users will now be able to check their addresses able to claim the DIVA airdrop.
* :feature:`-` DIVA token airdrop claim and delegations are now properly shown in the decoded history events.
* :feature:`-` Transactions for adding, removing and changing owners threshold for a gnosis safe multisig will now be decoded properly.
* :bug:`-` Fix an issue where MEV rewards could not be correctly accounted and exported in the CSV summary.
* :bug:`-` ENS names that use the new RegistrarController and are renewed will have their events properly detected.
* :bug:`-` Fixed an error that prevented from exporting the PnL report with debug information.
* :bug:`-` Fixed an error affecting compound decoders where having more than one asset with the same symbol made the decoding fail.
* :bug:`-` Fix a bug where the ETH asset is not shown correctly in the location breakdown when the 'Treat ETH as ETH2' setting is activated.
* :bug:`-` Improve date and hexadecimal address scrambling.
* :bug:`-` Fix an error affecting the events pagination for non premium users.
* :feature:`3420` Arbitrum One support has been added. Balances will be shown, transactions pulled and decoded and taken into account in the PnL report.
* :feature:`6454` The balances snapshot csv file exported from rotki now contains an asset symbol column.
* :bug:`-` Remote errors should no longer affect the ethereum staking deposits decoded event view.
* :bug:`-` Newer deposits to zksync lite should be decoded properly in the history events view.
* :bug:`-` Using SVG icons for assets will now work.
* :bug:`5038` The rare error some premium users got: "Plaintext DB is locked" should no longer happen.
* :feature:`-` All gitcoin v2 related events are now properly decoded across supported EVM chains.


* :release:`1.29.1 <2023-07-27>`
* :bug:`-` Fix a bug where some images indicating the location of the assets are not loaded.
* :bug:`-` Errors creating a premium account with an invalid premium key in Windows are now handled gracefully
* :bug:`-` Doing multiple simultaneous filter asset searches no longer results in Global DB locked error.
* :bug:`-` Removing an evm address will no longer affect metadata such as detected tokens of the address if it is also tracked for another evm chain.
* :bug:`-` DSR balances that are held via a proxy contract will no longer appear duplicated under some specific circumstances.
* :bug:`-` Fix issue where users cannot add non EVM asset.
* :bug:`-` Fix bug on the `<date-time-picker />` component, where the validation for future dates was broken when selecting a different timezone. This also fixes the issue with the cursor, while the user is editing the number in the middle.
* :bug:`6350` Graceful handling of EVM rpc node returning non-int block number.
* :bug:`6349` Fix issue where users may see an assets update conflicts dialog that does not appear to have any size.
* :bug:`6358` Handle avalanche error at checking address activity gracefully.
* :feature:`-` Premium users will be able to backup larger DBs if they use the sync functionality.

* :release:`1.29.0 <2023-06-28>`
* :feature:`-` ENS name transfers will now be shown properly and not just as generic ERC721 transfers.
* :bug:`-` Fix issue create account always saving submit_usage_analytics as true.
* :feature:`2822` In the asset graph, users will see another setting `Infer zero timed balances` which when activated will show the periods when users weren't holding the asset.
* :feature:`-` Transactions changing the content hash of an ENS name will now be properly decoded.
* :feature:`5255` Pnl report assets now have an etherscan link to make it easier to identify pool assets.
* :feature:`6179` Users will now be able to import their trades, income and spending from BitcoinTaxes.
* :feature:`-` Ethereum transactions involving bribe claim payouts from StakeDAO will now be decoded properly.
* :feature:`-` Ethereum transactions involving locking and unlocking GNO using the locked GNO contract will now be decoded properly.
* :feature:`5250` Ethereum transactions involving AAVE v1 and v2 liquidations will now be decoded properly.
* :bug:`-` Fix issue for ledger actions with zero rate, where the rate isn't used in the PnL report.
* :bug:`-` Events where the user withdraws WETH from a Uniswap V2 liquidity position will be now correctly decoded.
* :bug:`-` ENS avatar fetching for each name's avatar should now work for all name resolvers. Even older or custom ones.
* :bug:`-` Users will be now able to add multiple EVM tokens with the same name if the address is different.
* :bug:`-` Users will now see correctly decoded Kyber legacy trades.
* :bug:`-` Users will now be able to decode compounding transactions for Convex gauges.
* :bug:`-` Events depositing tokens in Yearn V2 vaults where the full owned amount is deposited should be now correctly decoded.
* :bug:`-` Users will no longer see double counting of balances in curve gauges.
* :bug:`-` Aave transactions that deposit ETH in a contract that uses WETH will now be correctly decoded.
* :bug:`-` Events that were imported via a csv file will now be properly accounted for in PnL reports.
* :bug:`-` Notes in exported CSV reports will contain the correct url for transactions in different EVM chains.
* :feature:`-` The PnL report page will load faster if there is many old reports in the DB.
* :feature:`-` Convex staking and Curve gauge balances will no longer need a manual balances refresh to be detected.
* :feature:`-` Cowswap trades should now display the fee separately as a different event.
* :bug:`-` If the relay reports an mev reward with same recipient and amount as block reward, do not create a duplicate block mev reward.
* :bug:`-` Transactions containing anonymous events should now be properly decoded.
* :feature:`-` Events involving curve gauge voting should now be properly decoded.
* :feature:`-` 1inch v4 events should now be properly decoded.

* :release:`1.28.0 <2023-05-17>`
* :feature:`2469` History events have now been unified under a common history events section. At the moment it features all kraken exchange events, evm events, custom imported events, block productions, staking withdrawals. Missing events retain their own sections and will be merged into the unified history in subsequent releases.
* :feature:`3973` Users will now be able to track their profit in Liquity staking and stability pool.
* :feature:`5473` Block production rewards for your validators will now be properly detected, displayed and accounted for in the PnL report.
* :feature:`4886` Staking MEV rewards for your validators will now be properly detected, displayed and accounted for in the PnL report.
* :feature:`5933` FTX and FTX US support is removed since the exchanges no longer exist
* :feature:`5824` Improved support for ENS, allowing to decode the version of their contracts that added the name wrapper.
* :feature:`-` Refunds in ENS renewal transactions will now be properly processed.
* :feature:`5816` The NFT images will not be automatically rendered now. It is made so to prevent a known security issue, that may result in leakage of your privacy (read https://medium.com/@alxlpsc/critical-privacy-vulnerability-getting-exposed-by-metamask-693c63c2ce94 ). You can add domains you trust to the whitelisted domain in the NFT setting.
* :feature:`5696` Transactions interacting with Curve Zap Deposit contracts are now decoded properly.
* :feature:`5761` Liquity transactions that were made via DSProxies will now be properly decoded.
* :feature:`5798` Users will now be able to see ENS avatars for addresses.
* :feature:`5676` Curve gauge deposit, withdrawal and claim rewards actions will now be correctly decoded.
* :feature:`5677` Swaps made on Curve in ethereum mainnet will now be properly decoded as trades.
* :feature:`1505` Users will now be able to see breakdown of Binance/Binance US exchange balances, which are in account balances, and which are in savings/lending. The interest history also will be taken into account in the PnL report.
* :feature:`5639` Cowswap transactions are now decoded properly.
* :feature:`5582` Users will now be able to add their own tx hash, if somehow rotki failed to detects it.
* :feature:`5588` Users will now be able to save and restore used filters in the history section.
* :feature:`5587` Forward/Backward navigation for filters/pagination (using mouse buttons) will now be possible in the history section.
* :feature:`5569` It is now possible to detect when an evm address is used in other chains and start tracking it. Also a background task runs periodically that performs this check.
* :feature:`3004` Users will now be able to automatically track balances in convex gauges and their locked and staked CVX.
* :feature:`5611` Users will now see an improved notification if their API keys for Etherscan are missing and it will be easier to take action on it.
* :bug:`5491` Show original manual latest price asset in manual balance form.
* :bug:`5572` Fix a detection error that caused some uniswap v2 trade edge cases not to be accounted for properly in pnl report.
* :feature:`5592` Either include fees in the bought assets price or treat them as standalone events depending on the accounting settings.
* :feature:`-` For known protocols like yearn, curve, uniswap etc, if the on-chain price query fails, external oracles will still be queried in case something is found there.
* :bug:`5825` Eth staking view overview numbers will no longer be limited to the past year.
* :bug:`-` Yearn vault price queries will now work more robustly. If the underlying token is not in rotki's DB it will be queried from the chain.
* :bug:`-` Fixed a bug where balancer icon is not showed as transaction event counterparty.
* :bug:`5672` Exported csv files after using ACB as the cost basis calculation algorithm will now reflect the same numbers as shown in the app.
* :bug:`-` Fixed an issue importing events from BlockFi when the assets' symbol use lowercase instead of uppercase.
* :bug:`-` Ethereum transactions claiming COMP after comptroller's COMP ran out and has been refilled will now be decoded correctly as COMP rewards.
* :bug:`-` Fixed an edge case where removing an EVM account multiple times in a row, while a transactions querying task ran, would result in an error.
* :bug:`-` Ignoring forked assets ETC, BCH and BSV for accounting should now also remove any pre-fork references of them and completely omit them from the PnL report.
* :bug:`-` Users with kraken accounts with old data that were never purged and repulled will no longer have missing events.
* :bug:`-` Fixed a bug that didn't allow adding a new Bitpanda account.
* :bug:`-` Handled ETH2 staking rewards conversions in Kraken after the activation of withdrawals.
* :bug:`-` PnL report will now correctly show progress bar percentage if user has connected but non-syncing exchanges.
* :bug:`5697` Tokens returned to the user when decoding Balancer V1 deposits won't be detected as received wrapped tokens.
* :bug:`5749` Phishing zero token transfer transactions will now be hidden and ignored.
* :bug:`5717` Swaps will now be processed in accounting correctly even if set manually.
* :bug:`5847` Dev users: Querying the all balances api endpoint multiple times within 15 mins under certain conditions will no longer double some asset balances.
* :bug:`-` If a premium user changes their rotki password they will now be able to pull remote data without restarting the app.
* :bug:`-` Now there won't be errors querying balances when an address owning a Makerdao vault is deleted.
* :bug:`-` Fixed an issue where reports couldn't be exported if there was special characters in notes or assets and the user locale was not compatible.
* :bug:`-` When users edit exchange credentials, if new credentials are invalid, the old passphrase will now be kept.
* :bug:`5934` When an exchange account is deleted from rotki and there are still more tracked accounts on the same exchange, events will no longer be re-queried for those remaining accounts.
* :bug:`-` Users will now see the correct set of NFTs if they customized the list of addresses queried for the NFT module.
* :bug:`-` Withdrawals from curve pools with aave wrapped tokens will now be decoded correctly.

* :release:`1.27.1 <2023-02-24>`
* :feature:`-` Transactions involving Sai CDP migration to Dai CDP are now properly decoded.
* :bug:`-` Fixed a bug where token balance detection for EVM tokens with many addresses may not have worked properly.
* :bug:`-` Fixes bug where an error message is not shown when some input filled with incorrect value.
* :feature:`5576` Added support for WSTETH, RETH, GNO and other collateral type makerdao vaults. Also added code to autodetect new collateral type makerdao vaults in the future (so long as ABI stays the same).
* :bug:`-` Fixes bug where Maker Vault Collateralization Ratio can't be edited in watcher form.
* :bug:`-` Fixes bug where wrong account label was used in asset location breakdown.
* :bug:`5560` EVM transaction events should now be properly ignored in accounting.
* :bug:`-` Fixes bug where asset breakdown wasn't displayed correctly in the exchange balance section.
* :bug:`-` Fixes bug where navigation bar on the left didn't expand by default.
* :bug:`-` Fixes curve deposits and withdrawals accounting.
* :bug:`5561` Fixes average cost basis calculation.
* :bug:`-` Fixes bug when some decoded events in transactions would disappear.
* :bug:`-` Transactions that happened in genesis block are now properly decoded

* :release:`1.27.0 <2023-02-03>`
* :feature:`5015` EVM assets across multiple chains will now appear together in the dashboard, with an option to break them down into their per-chain holding.
* :feature:`-` Users will now be able to see newly detected token section under "Manage Assets" menu, so it will be easier to add any spam assets to the ignored tokens list.
* :feature:`4416` Transactions that have interacted with the single collateral DAI CDP contracts are now properly decoded.
* :feature:`5150` Add option to abbreviate large number. For example to show 1.234.567 as 1.23 M.
* :feature:`4940` Users will now be able to reset the assets database without losing any custom information they may have added.
* :feature:`4487` Users can now customize the order of how addresses are resolved to human readable names.
* :feature:`5001` The PnL report can now be generated with the Highest-In First Out (HIFO) accounting method.
* :feature:`1793` The PnL report can now be generated with the average cost basis accounting method.
* :feature:`5148` Users will now see tokens detected for accounts having a DSProxy.
* :feature:`5526` Users will now be able to read the name of the profit currency when moving the mouse over the currency symbol.
* :feature:`4912` Users can now ignore individual NFTs and they will not appear in the dashboard balances or snapshots.
* :feature:`5050` Users can now add a custom image/icon for each custom asset they own.
* :bug:`4332` Price oracles are now temporarily penalized after repeated failures.
* :bug:`5402` Fix issue where the wrong filepath is used when deleting user DB backup in Windows.
* :bug:`-` Fixed an edge case where users would be swamped with "This socket is already used by another greenlet" errors during websocket communication between backend and frontend.
* :bug:`-` Transfers of ether between tracked accounts will now have a correct label in the UI.
* :bug:`-` Trades involving delisted bitfinex pairs will now be properly read by rotki.
* :bug:`5390` Profit for ethereum validators will now be handled correctly if the deposit was made on beacon chain genesis.
* :feature:`784` Add support for OKX exchange
* :feature:`-` Swaps made via uniswap v3 auto routers (both v1 and v2) will now be decoded correctly.
* :feature:`3231` Optimism is now supported. Optimism balances will be shown and optimism transactions will be decoded.
* :feature:`1756` Uniswap and sushiswap pool join/exit events are now properly decoded and taken into account during PnL report.
* :feature:`5463` Deposits into the eth2 contract should now be decoded correctly
* :bug:`-` Fixed an issue where price for pairs of fiat currencies was not queried properly.
* :bug:`-` Customized ownership proportions of validators owned by eth1 addresses will now be properly respected.
* :bug:`-` If an exchange location is set as non-syncing but has also been removed, attempting to query for it will no longer query all exchanges.

* :release:`1.26.3 <2022-12-30>`
* :bug:`5315` Fix issue where balance is not fully refreshed after detect tokens button pressed.
* :bug:`-` Connecting to substrate nodes will no longer timeout prematurely for systems with slow connections.
* :bug:`-` Transfers between tracked accounts will now have a correct label in the UI.
* :bug:`-` Users will be able to finish balance queries if they have assets with missing information.
* :bug:`5265` Visiting the trades page will no longer query trades from ignored exchanges.
* :bug:`5038` Premium users with big databases should no longer see the error: "Upload data to server died with exception: database plaintext is locked".
* :bug:`-` Tokens added by the Balancer module will now have the name field correctly set.
* :bug:`-` If a user removes the API keys for an exchange, actions on that exchange will no longer be excluded from PnL reports.

* :release:`1.26.2 <2022-12-09>`
* :bug:`5187` Fix issue where the blockchain balances were refreshed, when only changing the label or the tags of an account.
* :bug:`5170` Fix issue where loopring balances is not updated when blockchain balances are manually refreshed.
* :bug:`-` Users will now be able to import binance trades of type Buy + Transaction Related from CSV exports.
* :bug:`5127` Uniswap V3 swap transactions are now decoded properly.
* :bug:`5124` Users will now correctly see all the events related to lending in the defi view.
* :bug:`5126` APR and APY for borrowing and lending in Aave should properly show again.
* :bug:`5128` Ethereum transactions where no value was transferred will now be correctly decoded.
* :bug:`-` Uniswap V3 oracle will now correctly skip assets with no liquidity when querying prices.
* :bug:`2934` Users will now be able to deploy the docker image on a subpath instead of the root domain.
* :bug:`-` Users won't get errors querying prices due the usage of defi oracles for querying prices of NFTs.
* :bug:`-` Fix an edge-case problem with synchronizing database with the server.
* :bug:`-` Users will be able to edit EVM tokens again and the information about underlying tokens will be correctly displayed.
* :bug:`-` Fix an issue with nginx websocket proxying on docker.
* :bug:`-` Now `Card Cashback Reversal` entries from cryptocom csv will be imported correctly.
* :bug:`-` Default list of open nodes has been modified. Users who used only defaults may notice an increase in speed. For others it depends on their selection and they are encouraged to review and modify their ethereum nodes list.

* :release:`1.26.1 <2022-11-04>`
* :feature:`5144` Add HIFO and ACB options for cost basis method.
* :feature:`5114` Add an option to reset the global DB assets that are known by the app to their original state. A so called soft-reset.
* :feature:`5102` Show stability pool to liquity module.
* :feature:`5080` For custom assets with custom price there should no longer be any double conversion. So 1 euro should always be one euro.
* :feature:`5046` Users who deleted important assets from their rotki instance will now have a fallback and won't get their rotki stuck.
* :bug:`5041` Add an option to only show ignored assets in assets table.
* :bug:`5052` Provide a fix for the edge case at 1.25.3->1.26.0 (v34->v35) DB upgrade that caused a FOREIGN key error and botched the upgrade.
* :bug:`-` Having SOL in custody of bitcoin.de will now work properly again.
* :bug:`5051` Windows users with a premium subscription should be able to upload their user DB for backup to our server properly again.
* :bug:`4821` Provide a fix for an infinite loop querying FTX trades if many trades were made in a short time.
* :bug:`5073` Rotki won't fail to start at an edge case of starting the app again after more than a year when a particular global DB table that is expected is missing.
* :bug:`-` Acquisitions in onchain swaps won't be taxable in PnL reports.

* :release:`1.26.0 <2022-10-28>`
* :feature:`2607` Users can now add general and section specific notes in rotki by clicking on the note icon on the top right menu.
* :feature:`4906` Add supports for custom assets.
* :feature:`4675` Added YFIETH-f curve pool to the list of known assets.
* :feature:`4676` Now curve pools are automatically detected in the background each week, and more pools are supported.
* :feature:`4755` Add mass delete functionality for trades and ledger actions.
* :bug:`4722` Show unsupported error when running rotki on Windows 7.
* :feature:`4449` Add Taproot (P2TR) option when adding Bitcoin xpub.
* :feature:`2770` Add generic CSV import functionality.
* :feature:`1830` Bitcoin and Bitcoin Cash addresses are now derived from XPUBs when balances are refreshed.
* :feature:`4602` Shows indicator that indicates whether ETH nodes are connected or not.
* :feature:`1744` LP balances (Uniswap V2 & V3, Sushiswap, Balancer) should now appear in the dashboard and be taken into account in the snapshots.
* :feature:`3249` Add Uniswap V3 LP Positions Functionality.
* :feature:`4600` User will now be notified if a leftover backend process is running when starting rotki.
* :feature:`1224` Windows binaries should now be signed and the warnings that the software is not trusted should slowly go away.
* :feature:`4704` Management of ignored assets is now moved to asset settings.
* :feature:`-` Ethereum transactions involving convex finance should now be automatically decoded.
* :feature:`1705` Ethereum token for each address will no longer be automatically detected with each query. Query speed performance improvement.
* :feature:`-` Transactions that have interacted with the WETH contract are now properly decoded.
* :feature:`-` An ethereum address's tokens can now be manually detected by pressing a specific button in the UI.
* :feature:`-` Transactions involving uniswap v2 and uniswap v3 will now be properly decoded in the ethereum transactions view
* :feature:`2701` Multi-evm assets are now supported. All EVM assets display the chain they correspond to in the UI.
* :feature:`2270` Users can now import generic data into rotki via a rotki CSV import option.
* :bug:`-` When force sync fails a proper error message is displayed
* :bug:`-` If something is wrong with an asset update, it won't end up having partial information.
* :bug:`4930` Taxable ledger actions that spend fiat currencies should now be properly seen as taxable.
* :bug:`4870` ETH2 staking view should no longer freeze for too many validators.
* :bug:`-` Decimals now defaults to 18 when token contract info query fails.

* :release:`1.25.3 <2022-09-02>`
* :bug:`4781` Failure in one specific binance endpoint during balance query won't fail the entire binance balances query unless it's the main spot balances endpoint.
* :bug:`4769` Fixed various issues with adding/editing/deleting web3 nodes. Editing the name of a node now works and also setting all open nodes to 0% query probability should no longer throw a 500 error.
* :bug:`4710` Users will again be able to import CSV from certain importers.
* :bug:`-` Bisq importer will now use the correct amount in all the imported trades.
* :bug:`-` Addition of same addresses and xpubs on Bitcoin and Bitcoin Cash now should work properly and balances should be correct.

* :release:`1.25.2 <2022-08-17>`
* :feature:`-` The add button in blockchain accounts & balances is now bigger on larger screens.
* :bug:`4671` Fixes an issue with the auto-updater not working properly.
* :bug:`4657` Now ens names are verified by forward resolution.
* :feature:`4645` Support the new poloniex API. Note that with their "new and advanced" API we can't query trades history older than 1 week.
* :bug:`4682` Premium users will again be able to load the dex trades section correctly.

* :release:`1.25.1 <2022-07-28>`
* :bug:`-` Introduce an experimental approach to ignore uniswap v2 pool pricing for pools with single sided liquidity that is less than $5k. This is experimental and we will probably figure out a better way to filter spam assets in the future. Context: https://twitter.com/peter_szilagyi/status/1552532767790997504
* :bug:`4599` Users will see a smaller amount of icons when accessing rotki from a mobile device.
* :bug:`4578` Value distribution by asset now respects ETH=ETH2 setting.
* :bug:`-` Some cases of python segfaulting under specific conditions of reading/writing to the DB should now be fixed.
* :bug:`4586` DB yielding instructions is now an argument and can be configured by the user. It can be set to any positive integer or zero to disable it. There is a class of bugs that can lead to crash of the backend when this is enabled, so disabling is now an easy way to avoid them. With this enabled DB access parallelization is achieved for long running queries.
* :bug:`4606` Fixes missing decimals when editing a manual balance while having custom decimal and thousand separators.
* :bug:`4597` Tokens with no information about decimals won't make the price query stop if the uniswap oracles are used.
* :bug:`4502` Nexo importer now supports updated format.

* :release:`1.25.0 <2022-07-15>`
* :feature:`3325` Users will now be able to manage all ethereum nodes queried, their querying priority and add any arbitrary number of nodes to query.
* :bug:`4438` Filtering of ethereum transactions is now enabled.
* :feature:`2219` Users will now be able to edit balance snapshots.
* :feature:`4495` Users will now be able to toggle ETH staking taxation.
* :feature:`1420` Add address book for ETH addresses.
* :feature:`-` Add zoom feature for line charts.
* :feature:`3095` The application will now notify the user if there is a status change for the premium subscription.
* :feature:`1028` Native support for Bitcoin Cash blockchain.
* :feature:`4268` Add a premium setting to follow the system's theme.
* :feature:`4243` Users will now be able to refresh the icons of an asset
* :feature:`3798` Users will be now able to combine ETH and ETH2 and display it as one in the interface.
* :feature:`4099` Users are now able to export an event list of a PnL run to provide to the developers for debugging purposes.
* :feature:`44` Add option to change cost basis method (FIFO and LIFO order).
* :feature:`4067` macOS compatibility has been improved with native support for Apple Silicon. Now two binaries for x86 and ARM architectures are generated.
* :bug:`-` Now no missing acquisitions should appear for fiat assets during accounting.
* :bug:`4459` Transactions that happened in genesis block are now queried and stored properly.
* :bug:`4530` Movements from Bitstamp should now be correctly read if the asset is known.
* :bug:`-` The electron application will now terminate properly if the backend fails to start.
* :bug:`-` Now querying ens names for an empty list of addresses won't be causing an error.
* :bug:`4456` Now NFTs query should not raise any unhandled error during the process of adding new ethereum addresses.
* :bug:`-` Fix empty asset location distribution for ETH2.
* :bug:`-` In a rare edge case the database with past profit and loss reports won't block the version upgrade process.
* :bug:`4417` Activating privacy mode will now also scramble the value, to prevent other users from estimating the value (e.g. By estimating the length of digit of the value, or using advanced software to unblur the text).
* :bug:`-` ERC20 approves for tokens that do not have the event arguments indexed such as finance.vote will now not break rotki.
* :bug:`-` Asset value distribution graph will no longer include ignored assets.

* :release:`1.24.1 <2022-06-03>`
* :bug:`4383` Removing an address while running a PnL report should now work.
* :bug:`4379` For many ethereum transactions the entire app should no longer hang. This is a temporary fix until a proper one is implemented. With this fix we temporarily remove the ability to filter in the ethereum transactions view.
* :bug:`4425` Makes periodic premium checking task less strict. Also introduces automatic reactivation.
* :bug:`4398` Fix asset type selection that cannot be enabled for new asset addition.
* :feature:`4401` The options for remember username and password are now separated.
* :bug:`4386` Blockfi import for transactions now supports 'Crypto Transfer'
* :bug:`4420` Transactions with the old WETH contract and other contracts that don't have decimals, symbol and name should now be decoded properly.
* :bug:`4378` Ask for users permission to access keychain only when `Remember Me` option at login screen is enabled.
* :bug:`4384` Price caches filter should now be working again.
* :bug:`-` Acquisitions for which no price can be found will still appear and not count as missing acquisitions.
* :bug:`4122` Kucoin users should be able to retrieve information for old trades again.
* :bug:`-` COMP price before 20/06/2020 will not be hardcoded to $239.13 if queried via cryptocompare.
* :bug:`-` Prevent error while importing CSVs from cointracking when one trade row had a 0 amount bought.
* :bug:`4381` Fixes a problem at the DB upgrade between v1.23.4 and 1.24.0 which affected a subset of some kraken users.
* :bug:`4422` Account balances in blockchain accounts that contain ignored assets will now show the correct sum total net value.

* :release:`1.24.0 <2022-05-27>`
* :feature:`2221` All missing yearn v1 vaults should now have their balances detected and their historical accounting taken into account.
* :feature:`1797` All missing acquisitions and missing prices found during a PnL period are now gathered and shown to the user as actionable items at the end of the report generation.
* :feature:`4154` Binance data (trades, deposits, staking, etc.) can now be imported via csv file.
* :feature:`1115` Apply ENS reverse resolution to all Ethereum addresses shown in the frontend and if any have an ENS name associated with them, display that instead of raw address.
* :feature:`2890` Transactions in the PnL report are now clickable and have a link to the chosen blockchain explorer via the transaction hash.
* :feature:`1680` Users will now be able to see their 1inch v1 and v2 trades.
* :feature:`718` Users can now ignore an exchange from the PnL report using the same option as the one for exchange syncing.
* :feature:`2219` Users will now be able to delete balance snapshots.
* :feature:`4219` Users will now be able to import a balance snapshot manually.
* :bug:`4261` Fixes a problem were the docker container image size would increase on every restart.
* :feature:`1219` Introduces basic global search (you can go to any page in the app, do some basic actions such as adding a new trade or a ledger action, and also see prices of owned asset).
* :feature:`4249` Allow users to ignore asset from the asset overview page.
* :feature:`1106` Balance snapshots will now be created automatically without the need to restart the application or force a save.
* :feature:`2853` Add option to disable sync for connected exchanges.
* :feature:`3894` Users will now be able to download a balance snapshot by clicking a point at dashboard graph.
* :bug:`4172` Disallow addition and editing of external trade that could result in invalid trade fees.
* :bug:`4060` Treat reimbursement as a ledger action for crypto.com imports.
* :feature:`3370` Manual balance labels are now editable even after their creation.
* :feature:`4125` Introduces auto login mechanism for electron app.
* :feature:`1477` Adds classification for ETH transactions and their events.
* :bug:`4078` Adjust scrollbar color in dark mode for better visibility.
* :feature:`4071` Add option to reduce the animations effect.
* :feature:`3669` Users can export and import their custom assets.
* :feature:`4068` Introduces location overview page.
* :feature:`-` rotki no longer uses the gitcoin api or gitcoin CSVs to import information from gitcoin.
* :feature:`4030` Add copy functionality for amount display.
* :feature:`3987` Users will now be able to delete multiple database backups.
* :feature:`2934` Users will now be able to deploy the docker image under a sub directory behind a proxy.
* :feature:`569` Users will now be able to see assets staked, and amounts gained on Kraken's staking feature.
* :feature:`3838` Support for FTX.US has been added.
* :feature:`2216` Users will now be able to use Uniswap V2 and Uniswap V3 as price oracles.

* :release:`1.23.4 <2022-03-23>`
* :bug:`4072` Prevent users from inputting future date on trade and ledger action form.
* :bug:`4077` stkAave balance should no longer be double counted. Also unclaimed stkAave will appear in the balance (as Aave).
* :bug:`4059` Nexo importer won't consider `LockingTermDeposit` as another deposit.
* :bug:`-` BlockFi import for trades will use the correct rate.
* :bug:`3661` NFT won't be displayed as option while adding custom assets since the logic there is not compatible with NFTs.
* :bug:`4142` If an owned NFT has no image URL, NFTs will still be properly queried and shown in the frontend.

* :release:`1.23.3 <2022-02-04>`
* :bug:`4034` If a new premium user is created, with DB sync on, premium api keys being correct but wrong password is given then creating same user with right password will now work.
* :bug:`4013` Fix Bitpanda icon missing in exchange selector.
* :bug:`3983` Add loading indicator to data directory field.
* :bug:`4039` Rewards and cashbacks from crypto.com will now be correctly categorized as ledger actions.
* :bug:`3993` Fix app bar icons misbehavior when windows is resized.
* :bug:`3998` FTX subaccounts should now be working again.
* :bug:`-` If binance returns a delisted market as active and rotki queries it, the entire binance trade history query will not fail.
* :bug:`4010` Crypto.com users won't see errors for rows containing zeros.
* :bug:`-` All Liquity events will now always be correctly queried.
* :bug:`3947` Coinbase conversions will now choose in a better way the asset to nominate the fees.
* :feature:`-` Support for LUNA and card top ups has been added to the crypto.com importer.

* :release:`1.23.2 <2022-01-21>`
* :bug:`-` Users will now be properly prompted to restart the application after the auto-updater downloads the update.
* :bug:`3943` Users will now be able to properly add multiple accounts on Avalanche even if they exist on Ethereum.
* :bug:`3964` Liquity Troves managed by a DSProxy will now see their events properly listed.
* :bug:`-` The application will now notify the user and exit if multiple backend binaries exist due to a failed update.
* :bug:`-` Kraken's KFEE will use the price of 0.01 USD when it is needed.
* :bug:`-` If a PnL report is ran for a specific period and there is more events after the period a warning for missing events and prompt to upgrade to premium won't show mistakenly anymore.
* :bug:`-` Query for AVAX balances will be more reliable now.
* :feature:`-` Users can now add an OpenSea API key to the external api keys page. Also some changes were made to try and improve opensea retrievals even without the user needing to input a key.
* :feature:`3952` Maker's WBTC-B, WBTC-C and MATIC-A vaults are now supported.

* :release:`1.23.1 <2022-01-14>`
* :bug:`3929` Prevent users from using invalid character for thousands and decimal separator.
* :bug:`3913` NFT Balances table at dashboard should be updated when users remove an ethereum account.
* :bug:`3916` Users with ethereum transactions that deploy contracts will now be able to load the transactions view properly.
* :bug:`-` Fix coinbase/pro detection for GTC, TRU and FARM.
* :bug:`3896` Fix dashboard balance search that does not show ethereum tokens.
* :bug:`3895` Popup for successful forced sync operation should show correct icon.
* :bug:`3899` Crypto.com users will now be able to import supercharger events and recurring buy orders. Viban purchases will also now be correct categorized.
* :bug:`-` Restores arm64 docker images.
* :bug:`-` AVAX balances should now be always correctly queried.
* :bug:`-` PnL report will correctly detect asset cost basis when the fee of a trade is nominated in the received asset.
* :bug:`3903` The application should now run on macOS 10.14 (Mojave) without errors.
* :bug:`3901` Coinbase accounts with internal subaccount movements will now display the Coinbase withdrawals properly.

* :release:`1.23.0 <2021-12-31>`
* :feature:`3324` Users will be able to set the percentage of ownership for jointly held eth2 validators.
* :feature:`3425` Users will be able to enter multiple pairs at once for binance exchange settings.
* :bug:`3847` Remove whitespace when inputting address in new asset form.
* :feature:`3842` Users will now be taken directly to create account when downloading the application for the first time.
* :feature:`-` Any ethereum transactions that were ignored for accounting will now need to be re-ignored.
* :feature:`1242` Users will be asked first whether to activate premium feature, and enable database sync when create new account.
* :feature:`2876` The application users will now be able to start the auto update mechanism manually from the update indicator.
* :feature:`2386` Users will see a separate section of L2 balances in Blockchain Balances section.
* :feature:`2382` Users will now be able to filter specific accounts such as the ones from Loopring using an automatically added tag.
* :feature:`2901` Users will now be able to select between a full privacy mode and a semi-privacy mode that keeps the percentages visible.
* :feature:`2624` Users will now be able to filter by tag in the asset details page.
* :feature:`2265` Users will now be able to see a hint for the trade rate when adding an external trade.
* :feature:`2848` Users will now get taken to the top of the table automatically when changing a page.
* :feature:`2121` Users can now select a different timezone when selecting a date to input.
* :feature:`1875` Users can now enable or disable specific time frames in the graph timeframe
* :feature:`2446` Users can now switch between adding an external trade using quote asset amount or trade rate.
* :feature:`2297` The application will now perform an update check every 24h (user-configurable) while the application is running.
* :feature:`3470` Users can now customize the date input format.
* :feature:`2918` Users can now select how the percentage column is calculated in the dashboard. Either based on total net value or based on current group (assets, liabilities, or nft).
* :feature:`3753` Application users will now be able to (copy, cut and paste) using the context menu .
* :feature:`3525` Users can now see the NFT icon at the NFT Balance table, and Non Fungible Balance table.
* :feature:`3176` Amount inputs will now adhere to the user specified amount formatting.
* :feature:`1214` Users will now be able to load and manage previously generated profit and loss reports.
* :feature:`3716` Users can now see if any of their addresses have PSP available to claim from the PSP airdrop.
* :feature:`824` Users will now be able to import their trade history from bisq.
* :feature:`1864` Users will now be able to see trades, deposits and withdrawals imported in CSV from exchanges not connected using API keys.
* :feature:`3685` Users will now be able to correctly read more transaction types in CSV files imported from crypto.com.
* :feature:`3497` Users will now be able to add ETH2 validators via index or public key.
* :feature:`3725` Users can now see if any of their addresses have SDL available to claim from the SDL airdrop.
* :feature:`3708` Users will now be able to see trades from kraken made from their phone APP and in the kraken's swap UI.
* :feature:`3549` Users will now be able to select whether to include or not NFT total value in total net worth and graphs.
* :feature:`3712` Users will now be able to choose a custom date format while importing CSV files.
* :bug:`3767` The module selector will now properly clear after selecting a module by clicking.
* :bug:`3128` Bigger net worth values on dashboard should not overlap with the net worth graph.
* :bug:`3641` Users should now be able to view profit and loss reports that have many thousands of events without the UI freezing.
* :bug:`-` Deposits and withdrawals in files from cointracking will now be correctly registered.
* :bug:`-` ShapeShift CSV includes minerFee in rate, but outputAmount does not include minerFee.  Fix to account for the true transacted base amount.
* :bug:`-` Bitfinex users that used Spankchain in the exchange will now be able to see it properly in their trades, deposits/withdrawals and balances.
* :bug:`-` Users connected to Alchemy as a node will be able to properly retrieve old ethereum transactions.
* :bug:`-` Users whose only interaction with a yearn vault was a deposit will no longer see the entire deposit as loss in the PnL.
* :bug:`3804` Bitpanda users should now be able to see their crypto deposits and withdrawals.
* :bug:`3847` Inputting an address in the asset form with extra whitespace will now work properly thanks to trimming.
* :bug:`3859` Trades imported from crypto.com CSV should now have the correct rate imported.

* :release:`1.22.2 <2021-11-30>`
* :feature:`-` rotki will now detect locked SRM balances in FTX.
* :bug:`-` Kraken margin trades are not yet supported, so they won't show up or be taken into account in kraken trade history.
* :bug:`3744` Freshly created users who don't open the app again before an upgrade will now be able to update to new DB versions again.
* :bug:`3749` Users using multiple instances of the same exchange should now correctly see all their trades.
* :bug:`-` Liquity users won't make extra balances queries when using DSProxies.
* :bug:`3767` At module selection clicking on the module chip won't keep the text in the selection field.
* :bug:`-` Users will now be able to edit exchanges names for Kucoin and Coinbase Pro.

* :release:`1.22.1 <2021-11-19>`
* :bug:`3726` Manual liabilities should not count as assets and should be deducted from total net value when taking a snapshot. Also multiple liabilities of same asset should now be properly summed.
* :bug:`3722` Trades details will now properly expand one at a time.
* :bug:`3714` Airdrops section will now work again for Windows users.
* :bug:`-` Uniswap trades will be queried correctly now.
* :bug:`3724` Users should see their per asset liabilities properly aggregated on dashboard.
* :bug:`3702` RMRK for Kucoin and BCH for Bitfinex should now be properly recognized by rotki again.

* :release:`1.22.0 <2021-11-12>`
* :feature:`1146` Bitpanda exchange is now supported. Bitpanda balances are now shown and rotki can query trades and deposit/withdrawals from the exchange.
* :feature:`2483` Users will now get properly notified when saving the balance snapshot fails.
* :feature:`3579` Users will now be able to sort the NFTs in the gallery by name, collection and price.
* :feature:`3640` Liquity users that created troves using DefiSaver will be now able to track them.
* :feature:`1451` Improves performance of the Transactions page.
* :feature:`3594` Users can now sort the dashboard assets and blockchain balance per asset tables using the price field.
* :bug:`3328` The asset update resolution dialog should now be usable on mobile screens.
* :feature:`1513` Users will now be able to add manual liabilities.
* :feature:`1536` The Account & Balances add button will now be fixed to the right bottom of the screen. The blockchain balances add button will now properly select the appropriate blockchain based on the visible table.
* :feature:`3686` Users can now see if any of their addresses have ENS available to claim from the ENS airdrop.
* :feature:`3335` Users will now be able to find the pending tasks in the notification sidebar.
* :feature:`3235` Users will now be able to create and manage database backups, and view information related to the rotki databases.
* :bug:`3676` NFT collection floor price should now be properly retrieved again and shown as the valuation for user NFTs that have had no previous sales.
* :bug:`3667` Users should be able to upload asset icons to docker instances when using a remote connection via the application.
* :bug:`3664` Binance US users will no longer see errors regarding the fiat payments and orders endpoints.
* :bug:`3666` An ethereum token's address will be properly filled when navigating to the asset edit from the asset overview page.
* :bug:`-` Transaction receipts will now be processed properly even for nodes(such as open ethereum) that do not return the type field for non EIP1559 transactions.

* :release:`1.21.3 <2021-10-28>`
* :bug:`2178` Premium DB sync popup should no longer popup if you only use one instance of rotki in one system.
* :bug:`3643` The price currency will now be properly visible on the NFT balance header sorting when using a mobile device.
* :bug:`3629` Kraken api rate limiting should no longer cause a query to get stuck in a loop.
* :bug:`3624` Editing a CEX api key should now work properly again.
* :bug:`3619` Binance users should now be able to properly process fiat payments, deposits and withdrawals.
* :bug:`3613` Users should be now able to save a ledger action without specifying seconds.
* :bug:`3630` Users will be able to properly see their MakerDAO vault loans
* :bug:`3647` It should be now possible for users to properly ignore DEX trades in the trade history page.

* :release:`1.21.2 <2021-10-14>`
* :bug:`-` Users can now ignore any errors when force saving balances.
* :bug:`3576` User asset charts should no longer have arbitrary zero amounts. There is now a setting they can choose which is off by default. If set it denotes the multiplier of the snapshot saving frequency at which to insert 0 save balances for a graph between two saved values.
* :bug:`3578` Adding an external trade on a specific date without specifying time will now be possible. Any backend validation errors on the date field should now be properly visible.
* :bug:`-` The NFT gallery will correctly display NFTs that include a video extension but not at the end of the url.
* :bug:`3593` Sorting by asset in the dashboard asset table and blockchain balances per asset table should now properly sort alphabetically by the asset symbol.
* :bug:`3591` Uphold trades will reflect exchanged value instead of received value for base amount.  This will properly arrive at the received amount when the fee is accounted for.
* :bug:`3580` NFT balances will now get removed from the UI when the user deactivates the module.
* :bug:`3602` Kusama/Polkadot balances should now be queried properly again.
* :bug:`3603` The PnL execution will now continue despite potential error calling the compound subgraph.

* :release:`1.21.1 <2021-10-07>`
* :feature:`3554` Gemini users will now have their earn balances tracked in rotki.
* :bug:`3555` Users should now be able to see the total value in the table of NFTs in the dashboard
* :bug:`3579` Asset type selector will now be properly disabled when editing an asset.
* :bug:`-` Statistics per asset graph will now properly display the name of the NFT.
* :bug:`3547` Coinbase transactions without network data returned should now be processed properly.
* :bug:`3546` Coinbase users with trades/deposits/withdrawals/balances of FET (Fetch.ai) should have it properly detected.
* :bug:`2613` Graphs of assets that used to miss all 0 balance data points between two time point will now properly show a 0 amount in the asset graph for the time period.
* :bug:`3552` Users with semi-fungible tokens in different ethereum wallets will see them correctly in the NFT gallery.
* :bug:`-` Docker users will be able to retrieve automatic information for tokens when adding new ethereum assets.
* :bug:`3414` Coinbase conversions should display the correct fee.
* :bug:`3208` Rotki will now allow to track the same account for different blockchain types.
* :bug:`-` The value of NFTs will now be properly included as part of the total net worth when calculating an asset's percentage.

* :release:`1.21.0 <2021-09-30>`
* :feature:`3251` Users will now be able to easily access the asset edit page from the asset details page.
* :feature:`3020` Users will now be able to copy their ETH1 addresses when visiting the ETH2 staking page.
* :feature:`2362` Binance users will now be able to query their fiat deposit/withdrawals and fiat orders and have it taken into account in rotki.
* :feature:`3326` Introduces pagination for liquidity pool balances to help users with a great number of lps.
* :feature:`1097` Users will now be able to view their NFTs, track and manage their prices, and also see their value as part of their total net worth.
* :feature:`2764` Users will now be able to restore the local assets database to its initial state.
* :feature:`2847` Users will now be able to use a combination of filters in the search for trades and deposits/withdrawals.
* :feature:`3254` Users can now add a custom Covalent API key in rotki.
* :feature:`3416` Users will now be able to import ShapeShift trade history CSVs exported from shapeshift.com.
* :feature:`1345` Users will now be able to import uphold transaction history CSVs exported from uphold.com.
* :feature:`-` Users will now be able to track balances locked in pickle's DILL.
* :feature:`2891` Users will now see notes and links for trades in the exported CSV files.
* :feature:`2836` Users will now be able to track Liquity's troves and staking in the Liquity protocol.
* :feature:`3474` Users of coinbase will now see deposits for coinbase earn and inflation rewards.
* :bug:`3239` Users will now see only the relevant addresses suggested when filtering DeFi deposits.
* :bug:`3340` Users will now be able to properly see the favicon when accessing the frontend using Firefox.
* :bug:`3266` Users will now be able to properly access most of the top bar content using a mobile device.
* :bug:`3268` Users will now be able to properly scroll to the hidden tabs when using a mobile device.
* :bug:`3267` Frontend will now occupy all the available screen when accessed from a mobile device.
* :bug:`3463` Users using Turkish localization will now be able to use the application.
* :bug:`3448` Improve Kucoin api rate limit handling. Recognize CFG asset in Kucoin as WCFG.
* :bug:`3452` Trades from externally imported exchanges (blockfi, crypto.com etc.) should now be properly taken into accounting in the PnL report again.
* :bug:`3437` Fix a bug where for some active aave v2 lending positions the entire aToken balance would be shown as profit.
* :bug:`3406` Sushiswap events will now be taken into account during the profit and loss report.
* :bug:`3407` Users will now see correctly reported their amount of xSUSHI.
* :bug:`3421` Users will now be able to see solana properly in coinbase assets
* :bug:`3418` Users will now be able to finish import from crypto.com's CSV files when there is a time mismatch between rows.
* :bug:`3056` Users will now be better notified when an error occurred while importing information from crypto.com on credit/debit events with special cases.
* :bug:`3493` Users of Bitstamp will see correctly imported assets movements with fees in any coin.
* :bug:`3491` Coinbasepro users who own Barnbridge governance token (BOND) will now be able to properly see it in balances, trades and deposits/withdrawals.
* :bug:`-` Users importing information from Nexo CSVs will correctly detect interest gains and detect special assets symbols.
* :bug:`3502` MakerDAO vault users who saw double the amount of liabilities for some of their vault/s should now see the proper amount again.
* :bug:`3490` If a user had historic trades of a delisted asset in coinbasepro the trades query will now work again.
* :bug:`3535` There should no longer be a problem when changing active modules while an ETH account is already being added.

* :release:`1.20.1 <2021-08-27>`
* :feature:`3349` AMM swaps now have a transaction hash link in the trade history section.
* :bug:`3329` Users will now properly see their sushiswap trades in the history page if they have the sushiswap module activated.
* :bug:`3310` For the edge case of a MakerDAO vault event containing a zero amount the MakerDAO DeFi section and PnL report should no longer get an error.
* :bug:`3311` The PnL CSV export in Windows should now now longer contain the double number of lines and as such the formulas at the summary should be correct.
* :bug:`3313` Discrepancies on the sign of net_profit_loss in PnL CSV export between exports with and without formulas should now be fixed.
* :bug:`3355` Yearn V2 vaults should now display a correct price.
* :bug:`3373` The form to add a FTX account will now work correctly when the subaccount field is modified and then cleared.

* :release:`1.20.0 <2021-08-06>`
* :feature:`2426` Sushiswap is now supported. Premium users can see their LP balances, swaps history and LP pool join/exits. Finally the balancer trades are now taken into account in the profit/loss report.
* :feature:`2145` Users will now be able to customize whether CSV export should contain metadata of the PnL run. Consisting of the rotki version that generated it and the chosen accounting settings.
* :feature:`3279` Users will now be able to customize whether CSV export should contain a summary of PnL per event type.
* :feature:`3252` Users will now be able to customize whether CSV export should contain formulas or not.
* :feature:`3125` Native support for Polkadot blockchain.
* :feature:`3242` Native support for Avalanche Blockchain and Covalent API.
* :feature:`3097` Users will now have the option to disable the application tray icon.
* :feature:`3061` When inserting ledger actions users will now be able to skip the specific time on date input (00:00:00 will be assumed).
* :feature:`3061` Users will now get the last used location pre-selected when adding ledger actions.
* :feature:`3138` Users will now see separate cards on the Defi overview for MakerDAO Vaults and MakerDAO DSR.
* :feature:`3275` Users can now see if any of their addresses have FOX available to claim from the ShapeShift airdrop.
* :bug:`3264` Users should now be able to properly download the PnL CSV when using docker.
* :bug:`3289` Aave v2 balances should now be taken into account in the DeFi deposits section.
* :bug:`3287` Users with AMM trades from different AMMs in a single transaction will now be able to select all and deselect all trades properly in the frontend.

* :release:`1.19.1 <2021-07-22>`
* :bug:`3236` Users will now see the proper total networth for the current day in the graph tooltip.
* :bug:`3224` Users will now be able to properly select an end time in earlier dates.
* :bug:`3198` Firefox docker users will now see a regularly sized Gitcoin icon under the history menu.
* :bug:`3199` Users will now properly see the node connection status/last sync information update.
* :bug:`3214` UNIUP and UNIDOWN will now be correctly detected.

* :release:`1.19.0 <2021-07-15>`
* :feature:`3116` Support for INR (Indian Rupee) as a profit currency has been added.
* :feature:`1520` Users can now manually add prices for tokens/assets.
* :feature:`692` Gitcoin Grant owners will now be able to track and generate reports of their grants.
* :feature:`1666` Users will now be able to see their yearn v2 vaults in in the defi section.
* :feature:`2456` Users will now be able to correctly retrieve prices for Curve LP tokens.
* :feature:`2778` Users will now be able to enable modules and queried addresses when adding an ethereum account
* :feature:`1857` Premium users will now be able to query Aave V2 events.
* :feature:`2722` The sync conflict dialog dates will now be consistent with the user specified date format.
* :feature:`3114` Users can easily check and manage which addresses are queried for each defi module directly from the respective module page.
* :feature:`3069` When adding an asset coingecko/cryptocompare identifiers will now be validated and non-existing ones will be rejected.
* :bug:`3145` Docker users will now have the ability to logout any other sessions when attempting to connect from a new browser window.
* :bug:`2685` Invoking `--version` from the rotki backend binary in Windows should no longer raise a Permission error.
* :bug:`3142` During v26->v27 upgrade if a user has balancer LP events the upgrade should no longer fail.
* :bug:`3172` COIN should now be properly mapped to Coinbase tokenized stock in both bittrex and FTX.
* :bug:`3134` The new cWBTC token should now be properly recognized for compound users.

* :release:`1.18.1 <2021-06-30>`
* :bug:`2447` When fee of a trade is paid in crypto that crypto's asset will now be deducted from the cost basis calculation.
* :bug:`3133` Users will now properly see a MakerDAO entry in the Defi Overview.
* :bug:`2887` Upgrade the deprecated binance exchangeInfo and deposit/withdrawal APIs.
* :bug:`3118` Users will now be able to properly connect to the dockerized backend through the app. (It will not work if the docker container is a previous release).
* :bug:`3101` Editing ethereum token details via the asset manager in the frontend should now work properly again.
* :bug:`3100` FTX API keys with permission for subaccounts only will now be correctly validated.
* :bug:`3096` The Uniswap module will ignore swaps not made by the queried address.

* :release:`1.18.0 <2021-06-18>`
* :feature:`2064` Users will now be able to close rotki to tray. When logged the tray icon will update based on the net worth value during the selected period (week, two weeks etc).
* :feature:`2939` Rotki logs will now persist after restart. Number of logs and maximum size for all logs of a run can be now specified.
* :feature:`1800` Users will now be greeted with an informational notice when trying to access a page that requires a module to be activated.
* :feature:`1692` IndependentReserve users will now be able to see their balances and have their deposit/withdrawal/trade history taken into account during profit/loss calculation.
* :feature:`3025` Users will now see the percentage of each location when looking into an asset's details.
* :feature:`2596` Users will now be able to create new tags directly from the tag selection input.
* :feature:`2954` On login screen, the password field will now be focused for users that have remember user enabled.
* :feature:`2786` FTX users will be able to query information for subaccounts only.
* :feature:`2670` Users will now get results in a better order when using the asset selector.
* :feature:`2951` Users will now get results in a better order when searching for an asset in asset management. Search will now consider both name and symbol.
* :feature:`3014` Users will now get a suggested name when adding a new exchange.
* :feature:`1073` Binance users will now be able to select which markets should be queried for trades history considerably improving the speed of binance history queries.
* :feature:`3058` Docker users will now get notified when running an outdated version of the frontend cached in their browser.
* :bug:`3057` Nexo CSV importer will now use the correct time format.

* :release:`1.17.2 <2021-06-04>`
* :bug:`3043` Collapsed xpubs should now be included in the totals in the btc accounts table.
* :bug:`3029` Exchanges balances tab will properly adjust to a dark background on dark mode.
* :bug:`3027` Day should now display properly under all circumstances when a custom date format is evaluated.
* :bug:`81` Users with more than 10,000 trades in poloniex will now be able to properly pull their trading history.
* :bug:`3037` Querying a big number of legacy bitcoin addresses from an xpub should now work properly again.
* :bug:`3038` Binance.us queries should now work properly again.
* :bug:`3033` Users of Bitstamp should be able to pull their trades, deposits and withdrawals history again.
* :bug:`3030` Setting up a bitfinex api key should now work properly again.
* :bug:`3010` Fixes a bug when editing a trade that had a modified/replaced asset could fail with a "trade identifier not found" error.
* :bug:`1403` When removing an ethereum account that has liabilities, they should now also be removed from the dashboard and from the blockchain accounts view.
* :bug:`2998` If a new token is added in the rotki list of assets then the token detection cache is now invalidated so it will be detected when refreshing balances.
* :bug:`2999` If a binance withdrawal is missing the txId field rotki will now still be able to process it correctly.
* :bug:`2993` If a sell of FIAT for crypto is made, which is effectively a buy of crypto with FIAT, complaints about the source of funds should no longer be generated.
* :bug:`2994` Nexo users will be able to correctly import their information from a CSV file.

* :release:`1.17.1 <2021-05-26>`
* :bug:`2984` The notification background will now properly adjust for users using the application in light mode.
* :bug:`2982` Premium users of v1.17.0 who had DB syncing activated will now be able to open the app again.
* :bug:`2986` Users won't be affected by a login error at the moment of querying FTX when the keys are correct.

* :release:`1.17.0 <2021-05-25>`
* :feature:`2898` Users are now able to see the asset identifiers in the asset management view and replace one asset and all its occurrences with another.
* :feature:`2820` Users will now be able to select if they want to view graphs based at a 0 y-axis start instead of the minimum in the selected period.
* :feature:`2725` Users will now be able to view a small help dialog with the supported options for the date display format.
* :feature:`1902` Users can now modify the backend settings (e.g. data directory, log directory) through the application.
* :feature:`2584` Removed the option to anonymize the logs. Logs are off by default anyway and it was never possible to anonymize accurately and completely when activated so the setting was misleading.
* :feature:`47` Users can now add multiple accounts per supported exchange.
* :feature:`1881` Users can now access an about screen with information about the application.
* :feature:`1549` rotki premium users will now be able to switch to a dark mode and change the theme colors.
* :feature:`1674` Add experimental support for BlockFi imports using CSV files.
* :feature:`2224` Add experimental support for Nexo imports using CSV files.
* :feature:`2475` Withdrawals from Binance and Binance US will now have their fee correctly imported.
* :feature:`2803` Ethereum tokens that consist of underlying tokens will now see their price correctly fetched.
* :feature:`2844` Premium users will now be able to fetch their Uniswap v3 swaps.
* :feature:`2893` Users can now see if any of their addresses have CVX available to claim from the ConvexFinance airdrop.
* :feature:`2529` Crypto.com CSV import functionality has been updated to allow more types of entries.
* :bug:`2850` User will now see a consistent naming of exchanges across the application.
* :bug:`367` Fixed edge cases where some tasks would run for hours due to the absence of timeouts.
* :bug:`2875` Invalid ENS names should now provide a proper error when provided to rotki.
* :bug:`2888` Ledger actions selected to be ignored in the profit and loss report will now be correctly ignored.

* :release:`1.16.2 <2021-05-08>`
* :bug:`-` If a DeFi event provides zero amount of an asset to a user the PnL report should now work properly again.
* :bug:`2857` Users will now properly see their blockchain balances fetched when restoring to a new account using premium.
* :bug:`2818` Windows users will now be able to properly login after updating the assets.
* :bug:`2856` Users will properly see error messages when the account creation fails.
* :bug:`2851` Users should now see the external trades fetched first when visiting the trades page.
* :bug:`2835` Eth2 users with a very big number of validators should no longer get a 429 error.
* :bug:`2846` Premium users who create a new account with premium api credentials that have no saved DB in the server to sync with will have these credentials properly saved in the DB right after creation. At re-login the premium subscription should be properly recognized and the credentials should not need to be input again.
* :bug:`2821` Users will now be able to properly scroll through the asset when conflicts appear during the asset database upgrade.
* :bug:`2837` Binance US users will now be able to see the correct location for their trades and deposits/withdrawals. It should no longer be Binance. To reflect those changes Binance US data should be purged and then re-queried. To see how to purge data for an exchange look here: https://docs.rotki.com/usage-guides/customization.html#purging-data
* :bug:`2819` Users using macOS will no longer be stuck at "connecting to backend".
* :bug:`865` Users will now be given an option to retry or terminate the application when communication with the backend fails.
* :bug:`2791` Updating assets database which adds customs assets already owned as officially supported should no longer get the DB in an inconsistent state.

* :release:`1.16.1 <2021-04-30>`
* :bug:`2811` ETH and WETH are now considered equivalent for cost basis and accounting purposes.
* :bug:`2794` Aave v1 data after block 12,152,920 should be now available. rotki switched to the new Aave v1 subgraph.
* :bug:`2781` From this version and on, attempting to open a new global DB with an older rotki version will not be allowed and the app will crash with an error message.
* :bug:`2773` Timestamps will be correctly read for trades in the Kraken exchange.
* :bug:`2775` Ambiguous FTX assets will now be properly recognized by rotki.
* :bug:`2767` Curve pool tokens will not be double counted in the dashboard balances.

* :release:`1.16.0 <2021-04-21>`
* :feature:`2671` rotki will now detect Adex V5 staked balances
* :feature:`2714` Add support for a3CRV Curve pool
* :feature:`2210` All price history caches are now moved to the global database. The price history sub-directory of the rotki data directory is now deleted. This should optimize price history querying and save disk space.
* :feature:`2551` Users will now be prompted with asset database updates if changes have happened to the supported rotki assets.
* :feature:`2520` Users can now properly clean cached data for Eth2 daily stats and deposits.
* :feature:`2564` Users can now easily access the documentation and other helpful links directly from the application.
* :feature:`-` Users will now get an error message if during the PnL report an acquisition date for a sold asset can't be found. Also if an action with an unknown token is processed. This way users will know that they need to manually add more data to rotki.
* :feature:`2338` The users can now optionally add a rate and rate asset when adding a ledger action.
* :feature:`-` The external trade fee and fee currency are now optional and the users can skip them when adding a trade.
* :feature:`929` Users can now select which rounding mode is used for displayed amounts via the frontend settings.
* :feature:`2620` Users will now be able to disable oracles per asset using the asset editor.
* :feature:`2602` Users will now have the erc20 token details (name, symbol, decimals) automatically filled when possible when they add new ethereum token assets.
* :feature:`2427` The visible row selection will now persist after a re-login. Changing the visible rows will now affect all the tables.
* :feature:`2452` Users will now be able to use a two-mode sorting functionality when sorting tables.
* :feature:`2547` Users can now easily access the documentation on how to find the CryptoCompare/CoinGecko identifiers in asset manager.
* :feature:`2156` Users can now customise the explorer pages used for each chain.
* :feature:`522` Users can connect to different backends from the frontend.
* :feature:`2513` Users can now add/edit/delete all types of assets, not only ethereum tokens.
* :feature:`2424` Users will now see a progress bar while the automatic update is downloading, and proper notification messages in case of failure.
* :feature:`2515` Users will now be able to navigate back from the assets page using a button.
* :feature:`1007` Coinbase exchange users will now be able to see asset conversions in their trade history.
* :feature:`1334` FTX users will now be able to see their balances and have their deposit/withdrawal/trade history taken into account during profit/loss calculation.
* :feature:`2332` Binance users will now be able to see their Binance Pool's assets in rotki.
* :feature:`2713` Support the ETH-C MakerDAO vault collateral type.
* :bug:`2699` Users will see that the frontend state will properly be cleared when purging data.
* :bug:`2626` Users will now properly see their specified date format when viewing various DeFi protocols and statistics.
* :bug:`2479` Users will now see a < (less than) symbol in front of any amount with trailing decimals when rounding upwards is used.
* :bug:`2610` Macos users will now be able to properly update every time using the auto-updater.
* :bug:`2628` Users will now see the correct total asset value when visiting an asset's detail page for a second time.
* :bug:`2524` Users will now not be able to delete assets from the Global DB if any account in the local system owns them.
* :bug:`2631` Balancer trades will now be displaying the correct trade rate, both in the trade history section but also in the exported CSV.
* :bug:`2633` User with incomplete deposits and withdrawals in Coinbase Pro will now be able to generate a profit/loss report.
* :bug:`2644` Balance query should no longer hang if the user gets rate limited by beaconcha.in and the rate limiting should now be properly handled.
* :bug:`2643` Beaconcha.in api key should now be properly used if given by the user
* :bug:`2614` Uniswap users should no longer have missing trades in their uniswap history.
* :bug:`2674` Coinbasepro should now also properly parse historical market trades and not only limit ones. Also all fills will be separately shown and not just the executed orders.
* :bug:`2656` Users of coinbase with a lot of assets or trades should now see all of them again. There should be no missing balances or trades thanks to a fix at query pagination.
* :bug:`2690` Eth2 stakers that have very recently deposited and don't have a validator index yet will now be handled properly and their balance should be shown.
* :bug:`2716` Users will now get a correct exported CSV file when a sell is matched with multiple acquisitions.
* :bug:`2738` Premium users won't see locations that have no balances in the statistics for value distribution by location.
* :bug:`2647` Disabling the tax-free period setting for a Profit/Loss report will now be reflected in the same rotki run without needing a restart.

* :release:`1.15.2 <2021-03-21>`
* :bug:`1996` Querying coinbasepro deposits and withdrawals should now be much faster thanks to using their new API endpoints.

* :release:`1.15.1 <2021-03-19>`
* :feature:`-` Add support for Norwegian Krone (NOK) as a fiat currency
* :feature:`-` Add support for New Taiwan Dollar (TWD) as a fiat currency
* :bug:`2603` Adding multiple comma separated ethereum accounts which contain duplicate entries will not double count the duplicate entry account tokens.
* :bug:`2577` Users will now be unable to accidentally open a second instance of the application.
* :bug:`2467` Trades with a rate of zero will no longer be possible. This prevents the profit and loss report from hanging and shows a notification if an entry with rate equal to zero is already in the database.
* :bug:`2532` Users will now see the percentage sign display in the same line when editing underlying tokens.
* :feature:`2507` Users can now delete imported trades and deposit/withdrawals from crypto.com via the purge data UI.
* :bug:`2530` Poloniex should no longer display phantom LEND balances in rotki.
* :bug:`2534` Aave v2 tokens not in Aave v1 should no longer have their balance double counted.
* :bug:`2539` The effects of adding/editing/removing a ledger actions will no longer be lost if rotki restarts right after the operation.
* :bug:`2541` Now cost basis will be correctly shown in the profit and loss report if the cost basis were calculated using ledger actions outside the report period.

* :feature:`-` Added support for the following tokens:

  - `xAAVEa (xAAVEa) <https://www.coingecko.com/en/coins/xaavea>`__
  - `xAAVEb (xAAVEb) <https://www.coingecko.com/en/coins/xaaveb>`__
  - `xINCHa (xINCHa) <https://www.coingecko.com/en/coins/xincha>`__
  - `xINCHb (xINCHb) <https://www.coingecko.com/en/coins/xinchb>`__
  - `xSNXa (xSNXa) <https://www.coingecko.com/en/coins/xsnxa>`__

* :release:`1.15.0 <2021-03-09>`
* :feature:`1492` Balancer protocol is now supported. Premium users can see their LP balances, swaps history and LP pool join/exits. Finally the balancer trades are now taken into account in the profit/loss report.
* :feature:`1519` Users can now add custom ethereum tokens to rotki. They can also add custom icons to any of those tokens or any other asset of rotki. Custom icons always take precedence.
* :feature:`916` Users will have the option to set an automatic balance refresh period.
* :feature:`2379` Premium users will now be able to see their daily ETH2 staking details, how much they gained in ETH and fiat value. Furthermore they will be able to take it into account in the PnL report.
* :feature:`2384` Users will now see their loopring balances on dashboard nested underneath the Ethereum balances.
* :feature:`1448` When querying trades, deposits and withdrawals the entries that have already been queried will now be instantly shown to the user, while waiting for the query of the latest entries to complete.
* :feature:`1799` Modules will now be dynamically activated/deactivated at the moment the user modifies the settings from the frontend. Restarts of the app will no longer be necessary.
* :feature:`2401` Balances in loopring will now be included in the balance snapshots.
* :bug:`2442` Users will now see their accounts sorted by name instead of address when they sort by account in the assets view.
* :bug:`2443` Users who have no balances in Kraken and try to add an API key will now be able to set it up properly.
* :bug:`2468` Users should no longer get an error when adding a real estate manual balance.
* :bug:`2517` Correctly map FTT to FTX token for Binance.

* :feature:`-` Added support for the following tokens:

  - `Quickswap (QUICK) <https://www.coingecko.com/en/coins/quick>`__
  - `AC Milan Fan Token (ACM) <https://www.coingecko.com/en/coins/ac-milan-fan-token>`__
  - `Bounce Token (AUCTION) <https://www.coingecko.com/en/coins/auction>`__
  - `DODO bird (DODO) <https://www.coingecko.com/en/coins/dodo>`__
  - `StaFi (FIS) <https://www.coingecko.com/en/coins/stafi>`__
  - `Frax Share (FXS) <https://www.coingecko.com/en/coins/frax-share>`__
  - `Phala (PHA) <https://www.coingecko.com/en/coins/pha>`__
  - `UniLend Finance Token (UFT) <https://www.coingecko.com/en/coins/unlend-finance>`__
  - `SOLBIT (SBT) <https://www.coingecko.com/en/coins/solbit>`__
  - `SMARTCREDIT Token (SMARTCREDIT) <https://www.coingecko.com/en/coins/smartcredit-token>`__
  - `TheFutbolCoin (TFC) <https://www.coingecko.com/en/coins/thefutbolcoin>`__
  - `Oraichain Token (ORAI) <https://www.coingecko.com/en/coins/oraichain-token>`__
  - `Bridge Oracle (BRG) <https://www.coingecko.com/en/coins/bridge-oracle>`__
  - `Lattice Token (LTX) <https://www.coingecko.com/en/coins/lattice-token>`__
  - `ZeroSwapToken (ZEE) <https://www.coingecko.com/en/coins/zeroswap>`__
  - `Mask Network (MASK) <https://www.coingecko.com/en/coins/mask-network>`__
  - `IDEAOLOGY (IDEA) <https://www.coingecko.com/en/coins/ideaology>`__
  - `SparkPoint (SRK) <https://www.coingecko.com/en/coins/sparkpoint>`__
  - `VesperToken (VSP) <https://www.coingecko.com/en/coins/vesper-finance>`__
  - `ZKs (ZKS) <https://www.coingecko.com/en/coins/zkswap>`__
  - `Unifty (NIF) <https://www.coingecko.com/en/coins/unifty>`__
  - `Polyient Games Governance Token (PGT) <https://www.coingecko.com/en/coins/polyient-games-governance-token>`__
  - `RARE.UNIQUE (RARE) <https://www.coingecko.com/en/coins/unique-one>`__
  - `UnFederalReserveToken (eRSDL) <https://www.coingecko.com/en/coins/unfederalreserve>`__
  - `Rari Governance Token (RGT) <https://www.coingecko.com/en/coins/rari-governance-token>`__
  - `Fuse Token (FUSE) <https://www.coingecko.com/en/coins/fuse-network-token>`__
  - `SportX (SX) <https://www.coingecko.com/en/coins/sportx>`__
  - `Rari Stable Pool Token (RSPT) <https://www.coingecko.com/en/coins/rari-stable-pool-token>`__

* :release:`1.14.2 <2021-02-24>`
* :bug:`2399` Users will now see a warning if the loopring module is not activated when adding an API key, and balances will be fetched automatically if it is.
* :bug:`2151` Users will now see the datetime picker properly displaying the selected date when editing ledger actions.
* :bug:`2405` Legacy bitcoin address balances and xpub derivation should now work properly again after blockchain.info decided to yolo change their api response format.
* :bug:`2400` Loopring balances should now be queried properly for users who own USDT.
* :bug:`2398` An edge case of Kucoin historical trade query parsing is fixed. So now even users with some specific ids in their trades will be able to query history properly for Kucoin.

* :feature:`-` Added support for the following tokens:

  - `Rai Reflex Index (RAI) <https://www.coingecko.com/en/coins/rai>`__
  - `PoolTogether (POOL) <https://www.coingecko.com/en/coins/pooltogether>`__
  - `Lotto (LOTTO) <https://www.coingecko.com/en/coins/lotto>`__
  - `FTX Token (FTT) <https://www.coingecko.com/en/coins/ftx-token>`__
  - `Akash Network (AKT) <https://www.coingecko.com/en/coins/akash-network>`__
  - `Dfinance (XFI) <https://www.coingecko.com/en/coins/dfinance>`__
  - `Maps.me Token (MAPS) <https://www.coingecko.com/en/coins/maps>`__
  - `xToken (XTK) <https://www.coingecko.com/en/coins/xtoken>`__
  - `Mobile Coin (MOB) <https://www.coingecko.com/en/coins/mobilecoin>`__

* :release:`1.14.1 <2021-02-17>`
* :bug:`2391` The signed version of the MacOS binary should now work properly for all users.

* :release:`1.14.0 <2021-02-16>`
* :feature:`1005` MacOS users will no longer get the dreaded "Can not open the app because developer is not verified" warning. rotki is now a verified apple developer.
* :feature:`2299` During a PnL report rotki should now also take into account for cost basis the assets gained from or used in DeFi.
* :feature:`2318` Users can now see if their accounts are eligible for the Curve CRV airdrop and POAP Delivery badges.
* :feature:`297` rotki now supports KuCoin. Users can see their balances and import trades, deposits and withdrawals from that exchange. They are also taken into account in the tax report.
* :feature:`1436` Users will now see any validation errors when adding manual balances under their respective inputs instead of a modal dialog.
* :feature:`2235` Loopring users will now be able to add their loopring api key to rotki and have it track all their loopring l2 balances.
* :feature:`2330` Users can now easily navigate to the respective pages by clicking the dashboard cards titles for manual balances, blockchain balances and exchange balances.
* :feature:`2237` Users can now choose which ledger actions are taken into account in the PnL report by customizing a setting. Two new ledger action types are added. Airdrop and Gift.
* :feature:`1794` Users who create a Profit and Loss report will now be able to see a cost basis calculation in the events of the report and in the exported trades.csv and all_events.csv
* :feature:`1001` Users will now be taken directly to the add dialog when pressing add Blockchain Address or Manual Balance on the dashboard.
* :feature:`276` Users can now click on the assets on the dashboard and other tables and see which accounts hold this asset.
* :feature:`295` When creating external trades, users will now have the trade rate automatically fetched when such a rate exists.
* :feature:`2240` Users now can select the supported assets from a dropdown when adding or editing external trades.
* :bug:`2228` AdEx claim events now always have the proper token (e.g. ADX, DAI) and usd value. Also rotki should no longer miss Adex withdrawal events.
* :bug:`2335` Users having sold BSV they got from holding BCH during the BCH -> BSV fork will now have its cost basis properly counted in the PnL report.
* :bug:`2360` Users of Binance who own ONE tokens will now have it properly mapped to harmony.
* :bug:`2293` Go through DeFi events before the queried PnL range during PnL report for a more complete calculation.

* :feature:`-` Added support for the following tokens:

  - `Gunthy Token (GUNTHY) <https://www.coingecko.com/en/coins/gunthy>`__
  - `Bao Finance Token (BAO) <https://www.coingecko.com/en/coins/bao-finance>`__
  - `Sora Token (XOR) <https://www.coingecko.com/en/coins/sora>`__
  - `Banano (BAN) <https://www.coingecko.com/en/coins/banano>`__
  - `Redfox labs token (RFOX) <https://www.coingecko.com/en/coins/redfox-labs>`__
  - `BoringDAO (BOR) <https://www.coingecko.com/en/coins/boringdao>`__
  - `BoringDAO BTC (oBTC) <https://www.coingecko.com/en/coins/boringdao-btc>`__
  - `Woo trade network (WOO) <https://www.coingecko.com/en/coins/wootrade-network>`__
  - `ACoconut (AC) <https://www.coingecko.com/en/coins/acoconut>`__
  - `DeFiner (FIN) <https://www.coingecko.com/en/coins/definer>`__
  - `pTokens LTC (pLTC) <https://www.coingecko.com/en/coins/ptokens-ltc>`__
  - `Huobi BTC (HBTC) <https://www.coingecko.com/en/coins/huobi-btc>`__
  - `Autonio (NIOX) <https://www.coingecko.com/en/coins/autonio>`__
  - `Ton Token (TON) <https://www.coingecko.com/en/coins/tontoken>`__
  - `QCAD Token (QCAD) <https://www.coingecko.com/en/coins/qcad>`__
  - `Rigo Token (GRG) <https://www.coingecko.com/en/coins/rigoblock>`__
  - `bZx Vesting Token (vBZRX) <https://www.coingecko.com/en/coins/bzx-vesting-token>`__
  - `Nest protocol (NEST) <https://www.coingecko.com/en/coins/nest-protocol>`__
  - `pTokens BTC (pBTC) <https://www.coingecko.com/en/coins/ptokens-btc>`__
  - `Dxdao token (DXD) <https://www.coingecko.com/en/coins/dxdao>`__
  - `Liquid staked Ether 2.0 (stETH) <https://www.coingecko.com/en/coins/lido-staked-ether>`__
  - `KuCoin Token (KCS) <https://www.coingecko.com/en/coins/kucoin-shares>`__
  - `Caspian Token (CSP) <https://www.coingecko.com/en/coins/caspian>`__
  - `DXChain Token (CSP) <https://www.coingecko.com/en/coins/dxchain>`__
  - `MultiVAC (MTV) <https://www.coingecko.com/en/coins/multivac>`__
  - `TurtleCoin (TRTL) <https://www.coingecko.com/en/coins/turtlecoin>`__
  - `Jarvis+ Coins (JAR) <https://www.coingecko.com/en/coins/jarvis>`__
  - `Cryptoindex 100 (CIX100) <https://www.coingecko.com/en/coins/cryptoindex-io>`__
  - `The Forbidden Forest (FORESTPLUS) <https://www.coingecko.com/en/coins/the-forbidden-forest>`__
  - `Bolt (BOLT) <https://www.coingecko.com/en/coins/bolt>`__
  - `SERO (SERO) <https://www.coingecko.com/en/coins/super-zero>`__
  - `Syntropy (NOIA) <https://www.coingecko.com/en/coins/noia-network>`__
  - `Dapp Token (DAPPT) <https://www.coingecko.com/en/coins/dapp-com>`__
  - `EOSForce (EOSC) <https://www.coingecko.com/en/coins/eosforce>`__
  - `Dero (DERO) <https://www.coingecko.com/en/coins/dero>`__
  - `Enecuum (ENQ) <https://www.coingecko.com/en/coins/enq-enecuum>`__
  - `Tokoin (TOKO) <https://www.coingecko.com/en/coins/toko>`__
  - `EMOGI Network (LOL) <https://www.coingecko.com/en/coins/emogi-network>`__
  - `Amino Intelligent Network (AMIO) <https://www.coingecko.com/en/coins/amino-network>`__
  - `Maxonrow (MXW) <https://www.coingecko.com/en/coins/maxonrow>`__
  - `Roobee (ROOBEE) <https://www.coingecko.com/en/coins/roobee>`__
  - `MAP Protocol (MAP) <https://www.coingecko.com/en/coins/marcopolo>`__
  - `Proof Of Liquidity (POL) <https://www.coingecko.com/en/coins/proof-of-liquidity>`__
  - `ARCS (ARX) <https://www.coingecko.com/en/coins/arcs>`__
  - `Newscrypto Coin (NWC) <https://www.coingecko.com/en/coins/newscrypto-coin>`__
  - `BetProtocolToken (BEPRO) <https://www.coingecko.com/en/coins/bet-protocol>`__
  - `Insolar (XNS) <https://www.coingecko.com/en/coins/ins-ecosystem>`__
  - `Perth Mint Gold Token (PMGT) <https://www.coingecko.com/en/coins/perth-mint-gold-token>`__
  - `ROAD (ROAD) <https://www.coingecko.com/en/coins/road>`__
  - `Alchemy (ACOIN) <https://www.coingecko.com/en/coins/alchemy>`__
  - `VI (VI) <https://www.coingecko.com/en/coins/vid>`__
  - `Zel (ZEL) <https://www.coingecko.com/en/coins/zelcash>`__
  - `Axe (AXE) <https://www.coingecko.com/en/coins/axe>`__
  - `digitalbits (XDB) <https://www.coingecko.com/en/coins/digitalbits>`__
  - `Sylo (SYLO) <https://www.coingecko.com/en/coins/sylo>`__
  - `WOM Token (WOM) <https://www.coingecko.com/en/coins/wom-token>`__
  - `LUKSO (LYXE) <https://www.coingecko.com/en/coins/lukso-token>`__
  - `Pazzi (PAZZI) <https://www.coingecko.com/en/coins/paparazzi>`__
  - `Energy Web Token (EWT) <https://www.coingecko.com/en/coins/energy-web-token>`__
  - `Waves Enterprise (WEST) <https://www.coingecko.com/en/coins/waves-enterprise>`__
  - `BNS Token (BNS) <https://www.coingecko.com/en/coins/bns-token>`__
  - `MiL.k (MLK) <https://www.coingecko.com/en/coins/milk>`__
  - `Safe Haven (SHA) <https://www.coingecko.com/en/coins/safe-haven>`__
  - `Effect.AI (EFX) <https://www.coingecko.com/en/coins/effect-ai>`__
  - `Velo (VELO) <https://www.coingecko.com/en/coins/velo>`__
  - `Burancy (BUY) <https://www.coingecko.com/en/coins/burency>`__
  - `Sentivate (SNTVT) <https://www.coingecko.com/en/coins/sentivate>`__
  - `dego.finance (DEGO) <https://www.coingecko.com/en/coins/dego-finance>`__
  - `Hyprr (uDOO) <https://www.coingecko.com/en/coins/howdoo>`__
  - `UBIX Network (UBX) <https://www.coingecko.com/en/coins/ubix-network>`__
  - `Comboos (COMB) <https://www.coingecko.com/en/coins/combo-2>`__
  - `ReapChain (REAP) <https://www.coingecko.com/en/coins/reapchain>`__
  - `TE-FOOD/TustChain (TONE) <https://www.coingecko.com/en/coins/te-food>`__
  - `Opacity (OPCT) <https://www.coingecko.com/en/coins/opacity>`__
  - `UpBots (UBXT) <https://www.coingecko.com/en/coins/upbots>`__
  - `ClinTex (CTI) <https://www.coingecko.com/en/coins/clintex-cti>`__
  - `BUX Token (BUX) <https://www.coingecko.com/en/coins/buxcoin>`__
  - `MoneySwap (MSWAP) <https://www.coingecko.com/en/coins/moneyswap>`__
  - `GoMoney2 (GOM2) <https://www.coingecko.com/en/coins/gomoney2>`__
  - `REVV (REVV) <https://www.coingecko.com/en/coins/revv>`__
  - `AlpaToken (ALPA) <https://www.coingecko.com/en/coins/alpaca>`__
  - `Hathor (HTR) <https://www.coingecko.com/en/coins/hathor>`__
  - `Hydra (HYDRA) <https://www.coingecko.com/en/coins/hydra>`__
  - `Ferrum Network Token (FRM) <https://www.coingecko.com/en/coins/ferrum-network>`__
  - `Props Token (PROPS) <https://www.coingecko.com/en/coins/props>`__
  - `Strong (STRONG) <https://www.coingecko.com/en/coins/strong>`__
  - `Trias Token (TRIAS) <https://www.coingecko.com/en/coins/trias>`__
  - `Alphacat (ACAT) <https://www.coingecko.com/en/coins/alphacat>`__
  - `Achain (ACT) <https://www.coingecko.com/en/coins/achain>`__
  - `BUMO (BU) <https://www.coingecko.com/en/coins/bumo>`__
  - `cVToken (CV) <https://www.coingecko.com/en/coins/carvertical>`__
  - `Decentralized Accessible Content Chain (DACC) <https://www.coingecko.com/en/coins/dacc>`__
  - `Constellation (DAG) <https://www.coingecko.com/en/coins/constellation-labs>`__
  - `DeepBrain Chain (DBC) <https://www.coingecko.com/en/coins/deepbrain-chain>`__
  - `Eden Coin (EDN) <https://www.coingecko.com/en/coins/edenchain>`__
  - `Electroneum (ETN) <https://www.coingecko.com/en/coins/electroneum>`__
  - `HPBCoin (HPB) <https://www.coingecko.com/en/coins/high-performance-blockchain>`__
  - `Kambria Token (KAT) <https://www.coingecko.com/en/coins/kambria>`__
  - `Master Contract Token Token (MCT) <https://www.coingecko.com/en/coins/master-contract-token>`__
  - `DeepOnion (ONION) <https://www.coingecko.com/en/coins/deeponion>`__
  - `THEKEY (TKY) <https://www.coingecko.com/en/coins/thekey>`__
  - `APY.Finance (APY) <https://www.coingecko.com/en/coins/apy-finance>`__
  - `NFTX (APY) <https://www.coingecko.com/en/coins/nftx>`__
  - `Litentry (LIT) <https://www.coingecko.com/en/coins/litentry>`__
  - `Prosper (PROS) <https://www.coingecko.com/en/coins/prosper>`__
  - `SafePal (SFP) <https://www.coingecko.com/en/coins/safepal>`__
  - `Vai (VAI) <https://www.coingecko.com/en/coins/vai>`__
  - `Finiko (FNK) <https://www.coingecko.com/en/coins/finiko>`__
  - `Harmony (ONE) <https://www.coingecko.com/en/coins/harmony>`__

* :release:`1.13.3 <2021-02-11>`
* :bug:`2342` Binance users should be able to query exchange balances again after Binance broke their api by adding "123" and "456" as test assets.

* :release:`1.13.2 <2021-02-07>`
* :bug:`2295` Bitstamp users should now get all trade amounts and fees properly detected.
* :bug:`2232` Bitstamp users should now be able to see all their deposit/withdrawals. It's recommended to purge all bitstamp data and re-query it for this to properly work.
* :bug:`1928` rotki premium DB sync will now work after entering api keys for the first time even without a restart.
* :bug:`2294` Do not count MakerDAO Oasis proxy assets found by the DeFi SDK as it ends up double counting makerDAO vault deposits.
* :bug:`2287` rotki encrypted DB upload for premium users should now respect the user setting.

* :feature:`-` Added support for the following tokens:

  - `Aragon v2 (ANT) <https://www.coingecko.com/en/coins/aragon>`__
  - `Indexed Finance - NDX Token (NDX) <https://www.coingecko.com/en/coins/indexed-finance>`__
  - `Indexed Finance - DEFI5 (DEFI5) <https://www.coingecko.com/en/coins/defi-top-5-tokens-index>`__
  - `Indexed Finance - CC10 (CC10) <https://www.coingecko.com/en/coins/cryptocurrency-top-10-tokens-index>`__
  - `PieDAO Yearn Ecosystem Pie (YPIE) <https://www.coingecko.com/en/coins/piedao-yearn-ecosystem-pie>`__

* :release:`1.13.1 <2021-02-04>`
* :bug:`2222` Users who have funds in a DeFi Saver smart wallet will now be also able to see their liabilities in said wallet.
* :bug:`2249` Users will now properly see the prices of new assets reflected on the dashboard when adding manual balances.
* :bug:`2258` Users should now see the proper asset price, without rounding errors, for entries of the display asset.
* :feature:`-` Add support for Swedish Krona (SEK) as a fiat currency.
* :bug:`2267` DeFi events PnL CSV now properly includes the sign in the PnL column and also includes an extra column with the relevant transaction hashes and an optional note explaining more about the event.
* :bug:`2273` CREAM icon and price should now be shown correctly.
* :bug:`2261` Users who had STX in Binance should now see it mapped properly to blockstack and not stox.
* :bug:`-` Users will now see the total worth contained in the card for bigger amounts.
* :bug:`2239` Amounts in the dashboard should now appear in single line for users.
* :bug:`2244` Fix edge case where using a cryptocompare api key could result in the all coins endpoint to error if no cache already existed.
* :bug:`2215` Ledger action CSV export now contains identifier and not asset name.
* :bug:`2223` Manual balances with the blockchain tag will no longer be duplicated in the dashboard and blockchain account balances.

* :feature:`-` Added support for the following tokens:

  - `FOX Token (FOX) <https://www.coingecko.com/en/coins/fox-token>`__
  - `Experty Wisdom Token (WIS) <https://www.coingecko.com/en/coins/experty-wisdom-token>`__
  - `aleph.im v2 (ALEPH) <https://www.coingecko.com/en/coins/aleph-im>`__
  - `Perpetual Protocol (PERP) <https://www.coingecko.com/en/coins/perpetual-protocol>`__
  - `Name Change Token (NCT) <https://www.coingecko.com/en/coins/name-changing-token>`__
  - `Archer DAO Governance Token (ARCH) <https://www.coingecko.com/en/coins/archer-dao-governance-token>`__
  - `Starname (IOV) <https://www.coingecko.com/en/coins/starname>`__
  - `ASSY PowerIndex (ASSY) <https://www.coingecko.com/en/coins/assy-index>`__

* :release:`1.13.0 <2021-01-29>`
* :feature:`-` Add support for Singapore Dollar (SGD) as a fiat currency.
* :feature:`2022` Users can now see if their accounts are eligible for the Lido LDO airdrop.
* :feature:`2105` Users can now see if their accounts are eligible for the Furucombo COMBO airdrop.
* :feature:`2143` You can now add Bitcoin addresses by ENS name. Simply use an ENS name in the BTC address field and if it can be resolved it will be appended to the tracked accounts.
* :feature:`-` Add support for the following new MakerDAO vault collaterals: UNI, GUSD, RENBTC, AAVE.
* :feature:`1773` Users with funds in a DeFi saver smart wallet will have them included in rotki's balances.
* :feature:`2181` Users can now force creation of a price oracle's cache (cryptocompare) and also delete and inspect it.
* :feature:`1228` Users can see the current asset price of each asset on the dashboard and on the blockchain balances.
* :feature:`2053` Users can now refresh the asset prices on demand.
* :feature:`2188` When adding/editing ledger actions or trades, users can now specify datetime to seconds precision.
* :feature:`2131` Users can now customize the order of the price oracles used by rotki. For example set Coingecko as the first option for requesting prices and Cryptocompare as the fallback one.
* :feature:`2177` Users now will see a an error screen instead of a notification when there is an issue during the profit and loss report generation.
* :feature:`2174` Users can now delete all saved data of any of the supported modules.
* :feature:`-` The profit/loss report generation should now see a lot of improvements in regards to its speed.
* :feature:`2032` You can now add Kusama addresses by ENS name. Simply use an ENS name in the KSM address field and if it can be resolved it will be appended to the tracked accounts.
* :feature:`2146` Date format will now respect user choice in CSV export, logging output and other backend related locations. Also adding a new option to control whether those dates should be displayed/exported in local or UTC time.
* :feature:`2159` Users now won't see empty tables for blockchains without accounts.
* :feature:`2155` Users can now additionally filter the uniswap liquidity pools using a pool filter.
* :feature:`1865` Users will now see an explanation of the current stage of the profit/loss report's progress along with the completion percentage.
* :feature:`2158` Add support for all current Aaave v2 aTokens. Users will now be able to see them in their dashboard.
* :bug:`2117` Users can now properly dismiss notifications with long tiles, or dismiss all the pending notifications at once.
* :bug:`2024` Multiple crypto.com csv import debited entries with same timestamp will be handled correctly.
* :bug:`2135` Users will now properly see the correct accounting settings when creating a profit/loss report.
* :bug:`2168` Bitcoin.de users will now be able to properly import IOTA trades.
* :bug:`2175` Bittrex users with deposits/withdrawals of some edge case assets will now be able to properly process them.

* :feature:`-` Added support for the following tokens:

  - `MUST (Cometh) <https://www.coingecko.com/en/coins/must>`__
  - `StakeDao Token (SDT) <https://www.coingecko.com/en/coins/stake-dao>`__
  - `Digg token (DIGG) <https://www.coingecko.com/en/coins/digg>`__
  - `Edgeware (EDG) <https://www.coingecko.com/en/coins/edgeware>`__
  - `PieDAO Balanced Crypto Pie (BCP) <https://www.coingecko.com/en/coins/piedao-balanced-crypto-pie>`__
  - `PieDAO DEFI++ (DEFI++) <https://www.coingecko.com/en/coins/piedao-defi>`__
  - `PieDAO DEFI Small Cap (DEFI+S) <https://www.coingecko.com/en/coins/piedao-defi-small-cap>`__
  - `PieDAO DEFI Large Cap (DEFI+L) <https://www.coingecko.com/en/coins/piedao-defi-large-cap>`__
  - `PieDAO BTC++ (BTC++) <https://www.coingecko.com/en/coins/piedao-btc>`__
  - `AllianceBlock Token (ALBT) <https://www.coingecko.com/en/coins/allianceblock>`__
  - `Shroom.finance (SHROOM) <https://www.coingecko.com/en/coins/shroom-finance>`__
  - `Invictus Hyperoin Fund (IHF) <https://www.coingecko.com/en/coins/invictus-hyperion-fund>`__
  - `Flow - Dapper labs (FLOW) <https://www.coingecko.com/en/coins/flow>`__
  - `Lido DAO (LDO) <https://www.coingecko.com/en/coins/lido-dao>`__
  - `Binance Beacon ETH (BETH) <https://www.cryptocompare.com/coins/beth/overview>`__
  - `DeXe (DEXE) <https://www.coingecko.com/en/coins/dexe>`__
  - `Trust Wallet Token (TWT) <https://www.coingecko.com/en/coins/trust-wallet-token>`__
  - `Meaconcash (MCH) <https://www.coingecko.com/en/coins/meconcash>`__
  - `3X Short Chainlink Token (LINKBEAR) <https://www.coingecko.com/en/coins/3x-short-chainlink-token>`__
  - `3X Long Chainlink Token (LINKBULL) <https://www.coingecko.com/en/coins/3x-long-chainlink-token>`__
  - `3X Short Litecoin Token (LTCBEAR) <https://www.coingecko.com/en/coins/3x-short-litecoin-token>`__
  - `3X Long Litecoin Token (LTCBULL) <https://www.coingecko.com/en/coins/3x-long-litecoin-token>`__
  - `3X Short Stellar Token (XLMBEAR) <https://www.coingecko.com/en/coins/3x-short-stellar-token>`__
  - `3X Long Stellar Token (XLMBULL) <https://www.coingecko.com/en/coins/3x-long-stellar-token>`__

* :release:`1.12.2 <2021-01-18>`
* :bug:`2120` rotki should now display the action datetime when editing a ledger action.
* :bug:`2116` Kusama user balance query should now work properly in all cases.
* :bug:`2113` Iconomi exchange users should now no longer get an error when pulling deposits/withdrawals history

* :release:`1.12.1 <2021-01-16>`
* :bug:`-` Fix the problem introduced with rotki v1.12.0 for OSX users that made them unable to run the app.

* :release:`1.12.0 <2021-01-16>`
* :feature:`968` rotki will now run some heavier tasks periodically in the background to alleviate the alleviate the pressure from big tasks like the profit loss report. These tasks for now are: exchanges trades query, ethereum transactions query, cryptocompare historical price queries and xpub address derivation.
* :feature:`2015` Users can now selectively ignores trades, deposits/withdrawals, ethereum transactions and ledger actions in the accounting processing of the profit loss report.
* :feature:`1920` rotki now supports addition of a custom Kusama endpoint.
* :feature:`1662` Users are now able to manually input ledger actions such as Income, Donation, Loss, Expense, Dividends Income.
* :feature:`1866` The tax report is now named Profit and Loss Report.
* :feature:`1466` The account label is now renamed to account name.
* :bug:`1140` Users will now see the account balances sorted by label instead of hex when sorting the account column.
* :feature:`1919` rotki now supports Kusama blockchain. Users can import their Kusama addresses and see their KSM balances.
* :feature:`1792` Users should now be able to see the accounting settings used when generating a tax report.
* :bug:`1946` There should no longer be a non 0-100 percentage in the tax report during the progress report.
* :bug:`2040` Balance snapshotting should now work again for Bitfinex and Bitstamp users.
* :feature:`2056` Users can now control whether a profit loss report in a certain time range is allowed to go further in the past to calculate the real cost basis of assets or not. By default this setting is on.
* :feature:`2008` Users can now search for a currency in the currency selection UI.
* :bug:`2006` Users will now properly see all accounts selected as a hint when no account is selected in airdrops.
* :bug:`2023` Crypto.com is now properly not displayed as a connectable exchange.
* :feature:`1950` Users can now use a predefined yearly or quarterly range when generating a tax report.
* :bug:`2013` Show correct fee currency for Bitfinex trades.
* :feature:`991` Add Bitcoin.de exchange.
* :feature:`629` Add ICONOMI exchange. Balances and trades of single assets can be imported.
* :bug:`1759` Xpub address derivation after restart of the app from an existing xpub should no longer miss addresses
* :bug:`2047` Fix balances query for users of Binance.us

* :feature:`-` Added support for the following tokens:

  - `Energi (NRG) <https://www.coingecko.com/en/coins/energi>`__
  - `Exeedme (XED) <https://www.coingecko.com/en/coins/exeedme>`__
  - `Terra Virtua Kolect (TVK) <https://www.coingecko.com/en/coins/terra-virtua-kolect>`__  # spellchecker:disable-line
  - `Celsius network token (CEL) <https://www.coingecko.com/en/coins/celsius-network-token>`__
  - `BTC Standard Hashrate Token (BTCST) <https://www.coingecko.com/en/coins/btc-standard-hashrate-token>`__
  - `Stakenet (XSN) <https://www.coingecko.com/en/coins/stakenet>`__
  - `e-Radix (EXRD) <https://www.coingecko.com/en/coins/e-radix>`__
  - `BitcoinV (BTCV) <https://www.coingecko.com/en/coins/bitcoinv>`__
  - `GOLD (GOLD) <https://www.coingecko.com/en/coins/gold>`__
  - `KOK Coin (KOK) <https://www.coingecko.com/en/coins/kok-coin>`__
  - `Oxen (OXEN) <https://www.coingecko.com/en/coins/oxen>`__
  - `Carry (CRE) <https://www.coingecko.com/en/coins/carry>`__
  - `Alchemy Pay (ACH) <https://www.coingecko.com/en/coins/alchemy-pay>`__
  - `Basis Cash (BAC) <https://www.coingecko.com/en/coins/basis-cash>`__
  - `BarnBridge (BOND) <https://www.coingecko.com/en/coins/barnbridge>`__
  - `Furucombo (COMBO) <https://www.coingecko.com/en/coins/furucombo>`__
  - `Cudos (CUDOS) <https://www.coingecko.com/en/coins/cudos>`__
  - `Tokenlon (LON) <https://www.coingecko.com/en/coins/tokenlon>`__
  - `pBTC35A (PBTC35A) <https://www.coingecko.com/en/coins/pbtc35a>`__
  - `KeeperDAO (ROOK) <https://www.coingecko.com/en/coins/keeperdao>`__

* :release:`1.11.0 <2020-12-30>`
* :bug:`1929` Premium users will be able to see the proper balances after a force pull.
* :feature:`438` rotki now supports Bitfinex. Users can see their balances and import trades, deposits and withdrawals from that exchange. They are also taken into account in the tax report.
* :feature:`-` Users can now save the login username across sessions.
* :feature:`972` Users can now see which aidrops any of their addresses is eligible for.
* :feature:`1949` All time pickers now use a 24h format to avoid user confusion.
* :feature:`1961` Users can configure the BTC address derivation gap limit.
* :feature:`1955` Users can now set their main currency to Swiss Franc.
* :feature:`1270` Users can now set their main currency to ETH or BTC and see everything in that currency. Their net value, the valueof each asset they own, value of each trade, event e.t.c.
* :feature:`1515` rotki now supports Binance US. Users can see their balances and import trades, deposits and withdrawals from that exchange. They are also taken into account in the tax report.
* :feature:`1838` Allow users to input a beaconcha.in API key for better request limits: https://beaconcha.in/pricing
* :feature:`-` Support MANA and AAVE in Kraken and also detect staked Kava and ETH2.
* :bug:`1974` Binance USDT margined future and Coin margined future balances should now be visible in rotki.
* :bug:`1969` Users who were using open nodes only and were seeing an out of gas error during defi balances query, should be able to query defi balances properly again.
* :bug:`1287` Querying bitmex balances should now work properly again.
* :feature:`1515` rotki now supports Binance US. Users can see their balances and import trades, deposits and withdrawals from that exchange. They are also taken into account in the tax report.
* :bug:`1916` Querying bitstamp trades should now work properly again.
* :bug:`1917` Users can now properly login if they input the username after the password.
* :bug:`1953` Show a proper error when a user inputs an invalid xpub or derivation path.
* :bug:`1983` Balances and historical accounting for y3Crv vault should work properly again.
* :bug:`1998` Uniswap liquidity providing events Profit and loss should now show proper signs.

* :feature:`-` Added support for the following tokens:

  - `Mirror Protocol Token (MIR) <https://www.coingecko.com/en/coins/mirror-protocol>`__
  - `300Fit Network (FIT) <https://www.coingecko.com/en/coins/300fit>`__
  - `Power Index Pool Token (PIPT) <https://www.coingecko.com/en/coins/power-index-pool-token>`__
  - `Yearn Ecosystem Token Index (YETI) <https://www.coingecko.com/en/coins/yearn-ecosystem-token-index>`__
  - `Graph Token (GRT) <https://www.coingecko.com/en/coins/the-graph>`__
  - `1INCH Token (1INCH) <https://www.coingecko.com/en/coins/1inch>`__
  - `Stobox Token (STBU) <https://www.coingecko.com/en/coins/stobox-token>`__
  - `Binance VND (VND) <https://www.coingecko.com/en/coins/binance-vnd>`__
  - `Juventus Fan Token (JUV) <https://www.coingecko.com/en/coins/juventus-fan-token>`__
  - `Paris Saint-Germain Fan Token (PSG) <https://www.coingecko.com/en/coins/paris-saint-germain-fan-token>`__
  - `AC eXchange Token (ACXT) <https://www.coingecko.com/en/coins/ac-exchange-token>`__
  - `Validity Token (VAL) <https://www.coingecko.com/en/coins/validity>`__
  - `Empty Set Dollar (ESD) <https://www.coingecko.com/en/coins/empty-set-dollar>`__
  - `TrueFi Trust Token (TRU) <https://www.coingecko.com/en/coins/truefi>`__
  - `Mettalex (MTLX) <https://www.coingecko.com/en/coins/mettalex>`__
  - `Okex OKB Token (OKB) <https://www.coingecko.com/en/coins/okb>`__
  - `Callisto Network (CLO) <https://www.coingecko.com/en/coins/callisto-network>`__
  - `Ultra (UOS) <https://www.coingecko.com/en/coins/ultra>`__
  - `Metaverse ETP (ETP) <https://www.coingecko.com/en/coins/metaverse-etp>`__
  - `EOSDT (EOSDT) <https://www.coingecko.com/en/coins/eosdt>`__
  - `Tether EUR (EURT) <https://www.cryptocompare.com/coins/eurt/overview>`__
  - `LiquidApps (DAPP) <https://www.coingecko.com/en/coins/liquidapps>`__
  - `V.SYSTEMS (VSYS) <https://www.coingecko.com/en/coins/v-systems>`__
  - `Dragon Token (DT) <https://www.coingecko.com/en/coins/dragon-token>`__
  - `CryptoFranc (XCHF) <https://www.coingecko.com/en/coins/cryptofranc>`__
  - `Tether Gold (XAUT) <https://www.coingecko.com/en/coins/tether-gold>`__
  - `XinFin (XDC) <https://www.coingecko.com/en/coins/xinfin>`__
  - `RIF Token (RIF) <https://www.coingecko.com/en/coins/rif-token>`__
  - `ZB Token (ZB) <https://www.coingecko.com/en/coins/zb-token>`__
  - `RING X PLATFORM (RINGX) <https://www.coingecko.com/en/coins/ring-x-platform>`__
  - `Hermez Network (HEZ) <https://www.coingecko.com/en/coins/hermez-network>`__
  - `Essentia (ESS) <https://www.coingecko.com/en/coins/essentia>`__
  - `Native Utility Token (NUT) <https://www.coingecko.com/en/coins/native-utility-token>`__
  - `LEO Token (LEO) <https://www.coingecko.com/en/coins/leo-token>`__
  - `Utopia Genesis Foundation (UOP) <https://www.coingecko.com/en/coins/utopia-genesis-foundation>`__
  - `Rebitcoin (RBTC) <https://www.coingecko.com/en/coins/rebitcoin>`__
  - `Data Transaction Token (XD) <https://www.coingecko.com/en/coins/data-transaction-token>`__
  - `Ether Kingdoms Token (IMP) <https://www.coingecko.com/en/coins/ether-kingdoms-token>`__
  - `Renrenbit (RRB) <https://www.coingecko.com/en/coins/renrenbit>`__
  - `Tether CNH (CNHT) <https://www.cryptocompare.com/coins/cnht/overview>`__
  - `Xriba (XRA) <https://www.coingecko.com/en/coins/xriba>`__
  - `BTSE Token (BTSE) <https://www.coingecko.com/en/coins/btse-token>`__
  - `Tornado Cash Token (TORN) <https://www.coingecko.com/en/coins/tornado-cash>`__
  - `Reef Finance (REEF) <https://www.coingecko.com/en/coins/reef-finance>`__
  - `AS Roma Fan Token (ASR) <https://www.coingecko.com/en/coins/as-roma-fan-token>`__
  - `OG Fan Token (OG) <https://www.coingecko.com/en/coins/og-fan-token>`__

* :release:`1.10.1 <2020-12-16>`
* :bug:`-` This release should fix the "Failed at database upgrade from version 21 to 22: arguments should be given at the first instantiation" error
* :bug:`-` Do not double count Binance lending balances and don't show Zero balances in binance futures and lending.

* :release:`1.10.0 <2020-12-15>`
* :feature:`1681` AdEx protocol is now supported. Staking balances, events and APR are now detected by rotki for premium users.
* :feature:`1869` Vote-escrowed CRV will now be auto-detected for Curve.fi users. The amount shown will be the total locked CRV for vote-escrow.
* :feature:`114` Added a frontend-only setting to make the periodic query of the client customizable. The allowed range of values is from 5 seconds to 3600 seconds.
* :feature:`1753` Users can now filter the DEX trades by address and date range.
* :feature:`1858` rotki detects staked ETH2 balances in Kraken
* :feature:`1810` Users can now set the default timeframe for the net worth graph. The selected timeframe now persist when navigating from and to the dashboard.
* :feature:`436` rotki now supports Bitstamp. Users can see their balances and import trades, deposits and withdrawals from that exchange. They are also taken into account in the tax report.
* :feature:`1611` rotki can now import data and download the tax report csv when running in the browser.
* :feature:`1851` Eth2 deposits will now be queried separately from Eth2 staking details in the Eth2 staking view. As a result the loading of the staking view for Eth2 is faster. Also usd_value should now properly appear with the historical ETH value for each deposit.
* :feature:`1413` Users can now refresh their manual balances from the dashboard.
* :feature:`176` Add an accounting setting to make asset movements fees (deposits/withdrawals to/from exchanges) inclusion in the profit loss report configurable.
* :feature:`1840` Better handling double crypto.com entries (dust_conversion, swap, ...) from csv export. Also crypto.com imported trades and asset movements now appear in the history UI component
* :feature:`1605` User funds in Binance's futures wallet should now also be included in rotki.
* :feature:`1776` User funds in Binance's lending/saving wallet should now also be included in rotki.
* :bug:`1834` Users will not have to close the add account dialog manually while the newly added account balances are queried.
* :bug:`1671` Users will now see the amounts earned on aave lending aggregated per asset.
* :bug:`1868` Binance SOL token is now properly mapped to Solana.
* :bug:`1849` Binance queries should no longer randomly fail with invalid signature.
* :bug:`1846` AMPL token balance should no longer be double counted.
* :bug:`1888` Detect balances of Eth2 deposits that are pending and the validator is not yet active in the beacon chain
* :bug:`1887` The Eth2 validator index should not be incorrectly shown for some users.
* :bug:`-` Ocean protocol token balances should now be properly detected after the token migration.

* :feature:`-` Added support for the following tokens:

  - `Vote-escrowed CRV (veCRV) <https://etherscan.io/address/0x5f3b5DfEb7B28CDbD7FAba78963EE202a494e2A2>`__
  - `Index cooperative (INDEX) <https://www.coingecko.com/en/coins/index-cooperative>`__
  - `Amp (AMP) <https://www.coingecko.com/en/coins/amp>`__
  - `Harvest finance GRAIN token (GRAIN) <https://www.coingecko.com/en/coins/grain-token>`__
  - `Panvala pan token (PAN) <https://www.coingecko.com/en/coins/panvala-pan>`__
  - `Cover Protocol (COVER) <https://www.coingecko.com/en/coins/cover-protocol>`__
  - `dForce token (DF) <https://www.coingecko.com/en/coins/dforce-token>`__
  - `Skale token (SKL) <https://www.coingecko.com/en/coins/skale>`__
  - `Aidos Kuneen (ADK) <https://www.coingecko.com/en/coins/aidos-kuneen>`__
  - `Firo (FIRO) <https://www.coingecko.com/en/coins/firo>`__
  - `Galaxy Network (GNC) <https://www.coingecko.com/en/coins/galaxy-network>`__
  - `Social Good (SG) <https://www.coingecko.com/en/coins/socialgood>`__
  - `NuCypher (NU) <https://www.coingecko.com/en/coins/nucypher>`__
  - `Badger DAO (BADGER) <https://www.coingecko.com/en/coins/badger-dao>`__
  - `API3 (API3) <https://www.coingecko.com/en/coins/api3>`__
  - `Secret (SCRT) <https://www.coingecko.com/en/coins/secret>`__
  - `Spartan Protocol Token (SPARTA) <https://www.coingecko.com/en/coins/spartan-protocol-token>`__

* :release:`1.9.2 <2020-12-12>`
* :bug:`1896` Provide a temporary fix for the breaking change that the Graph introduced into their schemas that breaks all current python implementations. Users should no longer see _SubgraphErrorPolicy_! errors.

* :release:`1.9.1 <2020-11-29>`
* :feature:`1716` rotki can now also query data from the following ethereum open nodes:
  - 1inch
  - my ether walet
  - cloudflare-eth
  - linkpool
* :bug:`1777` Free users will now be able to load uniswap LP balances properly again.
* :bug:`1726` When querying Compound history for COMP claimed around the start of COMP issuance, zero price warnings should no longer be emitted.
* :feature:`1804` Premium users: Eth2 staking balances (along with what is gained via staking) will now be shown along with an APR estimation of the gains by staking.
* :feature:`369` Users can now import multiple addresses at once.
* :feature:`-` Users can now select predefined display date ranges for the premium statistics.
* :bug:`1801` Users that have the uniswap module deactivated will now see a proper message about the module status instead of a loading page.
* :bug:`1798` Log level settings now are properly saved and the users are not required to set them on every run.
* :bug:`1785` Inform the user when they try to setup Bittrex with their system clock not in sync.
* :bug:`1761` Retry GraphQL requests when the API server fails.
* :bug:`1809` Token balances should now always be saved in the balances snapshot. Also an edge case that rarely caused the ethereum balances to be queried twice should be now fixed.
* :bug:`1803` After 25/11/2020 Compound's claimable COMP stopped appearing in the app due to a change in a smart contract we depend on. This has now been fixed and they should be detected properly again.
* :bug:`1416` Request Binance deposits & withdraws using a 90 days window.
* :bug:`1787` After 24/11/2020 some Infura users started getting a "query returned more than 10000 results" error when querying their balances. This should no longer happen.
* :feature:`1774` Users now will only see the dashboard liabilities if there are liabilities to show.
* :feature:`1745` Users can now delete multiple blockchain accounts at once.
* :bug:`1778` Uniswap pool balances will now only be loaded when the user navigates to the Liquidity pools screen.

* :feature:`-` Added support for the following tokens:

  - `renBCH (renBCH) <https://www.coingecko.com/en/coins/renbch>`__
  - `renZEC (renZEC) <https://www.coingecko.com/en/coins/renzec>`__
  - `Swerve.fi DAI/USDC/USDT/TUSD (swUSD) <https://www.coingecko.com/en/coins/swusd>`__
  - `Golem (GLM) <https://www.coingecko.com/en/coins/golem>`__
  - `Hegic (HEGIC) <https://www.coingecko.com/en/coins/hegic>`__
  - `Prometeus (PROM) <https://www.coingecko.com/en/coins/prometeus>`__
  - `88mph (MPH) <https://www.coingecko.com/en/coins/88mph>`__
  - `zLOT (ZLOT) <https://www.coingecko.com/en/coins/zlot>`__
  - `tBTC (TBTC) <https://www.coingecko.com/en/coins/tbtc>`__
  - `Cornichon (CORN) <https://www.coingecko.com/en/coins/cornichon>`__

* :release:`1.9.0 <2020-11-20>`
* :feature:`717` Uniswap v2 LP balances are now detected by rotki. Faster balance queries, swaps history and LP events history is also supported for premium users. Finally uniswap trades are now taken into account in the profit/loss report for premium users.
* :bug:`1664` Properly convert the given xpub to ypub if P2SH_P2WPKH and zpub if WPKH. This should address the problem of importing some types of xpubs for some users.
* :bug:`1740` SNX token and some other token balances should no longer be double counted.
* :feature:`1724` YFI and BAL are now supported as collateral for makerdao vaults.
* :feature:`1694` Users are now able to track their ETH deposited in Eth2 beacon chain. Premium users can see more details about the activity and their staking gains in the staking menu.
* :feature:`1660` Users will now be able to see and edit labels and tags for xpub addresses.
* :feature:`1227` Users can now see a net worth graph on the dashboard.
* :feature:`1400` Liabilities are now shown on the dashboard and subtracted from the total net value.
* :bug:`1668` Refreshing BTC balances now, will not clear any other assets from the state.
* :bug:`1669` Users will now see a loading indicator when balances are loading and proper non-zero values after loading.
* :bug:`1678` Selected type will now not be ignored, when adding an xpub that already contains an x/y/zpub prefix.
* :bug:`1686` Compound historical interest profit is now shown correctly if theuser still has assets locked in compound.
* :feature:`1414` Users will now be shown only the available locations when filtering trades.

* :feature:`-` Added support for the following tokens:

  - `Synthetix sBTC (sBTC) <https://www.coingecko.com/en/coins/sbtc>`__
  - `Synthetix sETH (sETH) <https://www.coingecko.com/en/coins/seth>`__
  - `Synthetix sLINK (sLINK) <https://www.coingecko.com/en/coins/slink>`__
  - `Synthetix sXAU (sXAU) <https://www.coingecko.com/en/coins/sxau>`__
  - `Synthetix sXAG (sXAG) <https://www.coingecko.com/en/coins/sxag>`__
  - `Synthetix iBTC (iBTC) <https://www.coingecko.com/en/coins/ibtc>`__
  - `Synthetix iETH (iETH) <https://www.coingecko.com/en/coins/ieth>`__
  - `Aave Interest bearing Uniswap (aUNI) <https://etherscan.io/address/0xB124541127A0A657f056D9Dd06188c4F1b0e5aab>`__
  - `Blockstack (STX) <https://www.coingecko.com/en/coins/blockstack>`__
  - `Axie Infinity Shard (AXS) <https://www.coingecko.com/en/coins/axie-infinity>`__
  - `Bitcoin ABC (BCHA) <https://www.coingecko.com/en/coins/bitcoin-cash-abc>`__
  - `Binance leveraged token BCHDOWN (BCHDOWN) <https://www.cryptocompare.com/coins/bchdown/overview>`__
  - `Binance leveraged token BCHUP (BCHUP) <https://www.cryptocompare.com/coins/bchup/overview>`__
  - `Frontier Token (FRONT) <https://www.coingecko.com/en/coins/frontier>`__
  - `HARD Protocol (HARD) <https://www.coingecko.com/en/coins/hard-protocol>`__
  - `Keep3rV1 (KP3R) <https://www.coingecko.com/en/coins/keep3rv1>`__
  - `Oasis Network (ROSE) <https://www.coingecko.com/en/coins/oasis-network>`__
  - `Small Love Potion (SLP) <https://www.coingecko.com/en/coins/small-love-potion>`__
  - `Stratis (STRAX) <https://www.coingecko.com/en/coins/stratis>`__
  - `Unifi Protocol DAO (UNFI) <https://www.coingecko.com/en/coins/unifi-protocol-dao>`__
  - `Akoin (AKN) <https://www.coingecko.com/en/coins/akoin>`__
  - `Camp (CAMP) <https://www.cryptocompare.com/coins/camp/overview>`__
  - `Gleec Coin (GLEEC) <https://www.coingecko.com/en/coins/gleec-coin>`__
  - `NerveNetwork (NVT) <https://www.coingecko.com/en/coins/nervenetwork>`__
  - `ShareToken (SHR) <https://www.coingecko.com/en/coins/sharetoken>`__

* :release:`1.8.3 <2020-10-30>`
* :bug:`1636` Users running earlier OSX versions than Catalina can again start the application properly.
* :bug:`1635` Application will now continue running when changing log level on Windows.
* :feature:`1642` Force pull/push buttons for premium sync are now accessible in the floppy disk icon on the toolbar.
* :bug:`1639` Native segwit xpubs will now properly query and display the balances of their derived addresses. rotki switched to using blockstream's API instead of blockcypher for native segwit addresses.
* :bug:`1638` Balances displayed in dashboard cards should now be properly sorted by value in descending order.
* :bug:`-` If the DB has not been uploaded in this run of rotki, the last upload time indicator now shows the last time data was uploaded and not "Never".
* :bug:`1641` rotki only accepts derivation paths in the form of m/X/Y/Z... where ``X``, ``Y`` and ``Z`` are integers. Anything else is not processable and invalid. We now check that the given path is valid and reject the addition if not. Also the DB is upgraded and any xpubs with such invalid derivation path are automatically deleted.
* :bug:`1637` Loading ethereum transactions on the UI should work properly again now

* :feature:`-` Added support for the following tokens:

  - `Compound Collateral (cCOMP) <https://www.coingecko.com/en/coins/ccomp>`__
  - `Certik (CTK) <https://www.coingecko.com/en/coins/certik>`__
  - `Bounce Token (BOT) <https://www.coingecko.com/en/coins/bounce-token>`__

* :release:`1.8.2 <2020-10-27>`
* :bug:`1631` Fetching poloniex trades will now work properly again after they changed their trade date time format.
* :feature:`-` Support the following new MakerDAO vault collateral types: ``ETH-B``, ``USDT-A``, ``MANA-A``, ``PAXUSD-A``, ``COMP-A``, ``LRC-A``, ``LINK-A``.
* :feature:`1616` Support https://harvest.finance/ stablecoin vaults balance queries and claimable FARM token balance display.
* :feature:`1456` Take balances shown in DeFi overview into account in the total netvalue worth and in the dashboard and per account ethereum balances table.
* :feature:`1561` The application will now only log critical errors by default, allowing the user to change that on the log in screen.
* :feature:`1562` Add support for P2SH-P2WPKH and WPKH type of xPubs. User can now choose the xpub type when inputting from the UI.
* :bug:`1583` Users will not be taken to the reveal button when pressing tab in a form with a revealable input.
* :feature:`1122` Users can now import their metamask account addresses to rotki.
* :feature:`1458` Aave borrowing and liquidations are now also taken into account and displayed to the user. Also for historical aave queries a subgraph is used instead of blockchain event querying which makes the entire process considerably faster.
* :feature:`1194` Premium users can now manually backup or restore their databases.
* :bug:`1596` If the local DB of a premium user is both newer and bigger size than the remote, then do not ask the user whether to pull the remote DB or not.
* :feature:`1288` Users can now see the last premium database sync date in the save indicator when database sync is enabled.
* :bug:`1571` New user account with new premium keys will no longer fail to create an account the first time if premium keys are given at account creation time.
* :bug:`1559` Users can now properly refresh the blockchain balances in the Accounts & Balances page.
* :bug:`1564` Blockchain balances are now properly sorted by fiat currency value.
* :bug:`1558` Deleting an xPub that has no used derived addresses is now possible.
* :feature:`1560` Users can now see the total value of the accounts under an xpub.
* :feature:`-` Added support for the following tokens:

  - `Based Money ($BASED) <https://www.coingecko.com/en/coins/based-money>`__
  - `Filecoin (FIL) <https://www.coingecko.com/en/coins/filecoin>`__
  - `DefiPulse Index (DPI) <https://www.coingecko.com/en/coins/defipulse-index>`__
  - `renBTC (renBTC) <https://www.coingecko.com/en/coins/renbtc>`__
  - `Jarvis Reward Token (JRT) <https://www.coingecko.com/en/coins/jarvis-reward-token>`__
  - `Alpha Finance (ALPHA) <https://www.coingecko.com/en/coins/alpha-finance>`__
  - `Near Protocol (NEAR) <https://www.coingecko.com/en/coins/near>`__
  - `Venus (XVS) <https://www.coingecko.com/en/coins/venus>`__
  - `3x Short Cardano Token (ADABEAR) <https://www.coingecko.com/en/coins/3x-short-cardano-token>`__
  - `3x Long Cardano Token (ADABULL) <https://www.coingecko.com/en/coins/3x-long-cardano-token>`__
  - `DefiChain (DFI) <https://www.coingecko.com/en/coins/defichain>`__
  - `Ducato Protocol Token (DUCATO) <https://www.coingecko.com/en/coins/ducato-protocol-token>`__
  - `Consensus Cell Network (ECELL) <https://www.coingecko.com/en/coins/consensus-cell-network>`__
  - `Maro (MARO) <https://www.coingecko.com/en/coins/maro>`__
  - `Harvest Finance (FARM) <https://www.coingecko.com/en/coins/harvest-finance>`__
  - `PieDAO DOUGH v2 (DOUGH) <https://www.coingecko.com/en/coins/piedao-dough-v2>`__
  - `All Harvest finance stablecoin vault fAssets <https://github.com/harvest-finance/harvest#vaults>`__
  - `PickleToken (PICKLE) <https://www.coingecko.com/en/coins/pickle-finance>`__
  - `Curve.fi DAI/USDC/USDT Pool (3Crv) <https://etherscan.io/address/0x6c3f90f043a72fa612cbac8115ee7e52bde6e490>`__
  - `Curve.fi GUSD/3Crv (gusd3CRV) <https://etherscan.io/address/0xD2967f45c4f384DEEa880F807Be904762a3DeA07>`__
  - `Yearn Gemini USD vault (yGUSD) <https://etherscan.io/address/0xec0d8D3ED5477106c6D4ea27D90a60e594693C90>`__
  - `yearn Curve.fi DAI/USDC/USDT vault (y3Crv) <https://etherscan.io/address/0x9cA85572E6A3EbF24dEDd195623F188735A5179f>`__
  - `mStable USD (mUSD) <https://www.coingecko.com/en/coins/mstable-usd>`__
  - `Aave Interest bearing Aave Token (aAAVE) <https://etherscan.io/address/0xba3d9687cf50fe253cd2e1cfeede1d6787344ed5>`__
  - `Bidao (BID) <https://www.coingecko.com/en/coins/bidao>`__
  - `Audius (AUDIO) <https://www.coingecko.com/en/coins/audius>`__
  - `Easyfi (EASY) <https://www.coingecko.com/en/coins/easyfi>`__
  - `Binance leveraged token FILDOWN (FILDOWN) <https://www.cryptocompare.com/coins/fildown>`__
  - `Binance leveraged token FILUP (FILUP) <https://www.cryptocompare.com/coins/filup/>`__
  - `Binance leveraged token YFIDOWN (YFIDOWN) <https://www.cryptocompare.com/coins/yfidown>`__
  - `Binance leveraged token YFIUP (YFIUP) <https://www.cryptocompare.com/coins/yfiup/>`__
  - `Injective Token (INJ) <https://www.coingecko.com/en/coins/injective-protocol>`__
  - `Celo dollar (CUSD) <https://www.cryptocompare.com/coins/celousd/overview>`__
  - `Elastos (ELA) <https://www.coingecko.com/en/coins/elastos>`__
  - `KardiaChain Token (KAI) <https://www.coingecko.com/en/coins/kardiachain>`__

* :release:`1.8.1 <2020-10-05>`
* :feature:`1532` Users can now easily open links to external block explorers for their tracked blockchain addresses.
* :bug:`1530` Truncation of account addresses will now dynamically change based on the screen width.
* :feature:`224` Coingecko is now used for current price queries if cryptocompare fails. This will allow more tokens to be displayed.
* :feature:`1523` Trailing or leading whitespace in pasted addresses and api keys will now be properly removed.
* :feature:`1501` Assets that have been added to the ignore list will now be hidden from the dashboard.
* :bug:`1533` Premium Yearn vaults users should now be able to see a USD PNL per vault they used during the tax report.
* :bug:`1527` Premium Compound users should no longer get an exception during tax report.
* :feature:`808` Bitcoin xpubs are now supported. Given an xpub rotki derives all addresses locally and tracks those that have been used without compromising user privacy.

* :feature:`-` Added support for the following tokens:

  - `Compound Uni (cUNI) <https://www.coingecko.com/en/coins/compound-uniswap>`__
  - `YAMv3 (YAM) <https://www.coingecko.com/en/coins/yam>`__
  - `Avalanche (AVAX) <https://www.coingecko.com/en/coins/avalanche>`__
  - `BakeryToken (BAKE) <https://www.coingecko.com/en/coins/bakerytoken>`__
  - `Burger Swap (BURGER) <https://www.coingecko.com/en/coins/burger-swap>`__
  - `Pancake Swap (CAKE) <https://www.coingecko.com/en/coins/pancakeswap>`__
  - `Flamingo Finance (FLM) <https://www.coingecko.com/en/coins/flamingo-finance>`__
  - `Helium (HNT) <https://www.coingecko.com/en/coins/helium>`__
  - `New Bitshares (NBS) <https://www.coingecko.com/en/coins/new-bitshares>`__
  - `Sun Token (SUN) <https://www.coingecko.com/en/coins/sun-token>`__
  - `CBDao (BREE) <https://www.coingecko.com/en/coins/cbdao>`__
  - `Concentrated Voting Power (CVP) <https://www.coingecko.com/en/coins/powerpool-concentrated-voting-power>`__
  - `dHedge DAO Token (DHT) <https://www.coingecko.com/en/coins/dhedge-dao>`__
  - `Aavegotchi (GHST) <https://www.coingecko.com/en/coins/aavegotchi>`__
  - `Moji Experience Points (MEXP) <https://www.coingecko.com/en/coins/moji-experience-points>`__
  - `Polkastarter (POLS) <https://www.coingecko.com/en/coins/polkastarter>`__
  - `Rarible (RARI) <https://www.coingecko.com/en/coins/rarible>`__
  - `Rio DeFi (RFUEL) <https://www.coingecko.com/en/coins/rio-defi>`__
  - `Value Liquidity (VALUE) <https://www.coingecko.com/en/coins/value-liquidity>`__
  - `Beowulf (BWF) <https://www.coingecko.com/en/coins/beowulf>`__
  - `GSTCoin (GST) <https://www.coingecko.com/en/coins/gstcoin>`__
  - `Keep Token (KEEP) <https://www.coingecko.com/en/coins/keep-network>`__
  - `Aave Token (AAVE) <https://www.coingecko.com/en/coins/aave>`__

* :release:`1.8.0 <2020-09-23>`
* :feature:`1498` Users can now select the protocol(s) when resetting the DeFi history cache.
* :bug:`1504` Users can now properly start the application when the default backend port is used by another application.
* :feature:`1502` Add support for Binance lending assets.
* :feature:`1402` Yearn vaults historical data and total profit/loss per vault is now available. Also the ROI since inception is now visible next to each vault.
* :bug:`1491` All aave historical events should now be properly returned. Not only interest events.
* :bug:`1482` Use binance api server time to avoid clock skew error with the signatures
* :feature:`-` Users can now easily copy the address from the blockchain account view.
* :bug:`1453` Users will now see an validation error message when attempting to add an existing account.
* :feature:`804` Users can now track borrowing from Compound in the DeFi borrowing page.
* :feature:`597` Users can now track the interest earned by Compound loans in the DeFi lending page.
* :bug:`1462` ycrvRenWSBTC vault token should now properly appear in the dashboard and have its price calculated correctly.
* :bug:`1429` Pool together's plDAI and plUSDC are now correctly shown in the DeFi overview page.
* :bug:`1423` Fiat amounts in protocols details in the DeFi Overview are now correctly converted to the user's profit currency.
* :bug:`1430` Users can now delete manual balance entries where the label is an empty string.
* :feature:`1199` Users can now see the currency symbol next to the value for fiat currencies displayed in the UI.
* :feature:`1415` The navigation drawer has been re-ordered for better usability (the most-used pages have been floated up, and least-used moved to the bottom), and its icons have been updated to use Material Design Icons.
* :feature:`-` Added support for the following tokens:

  - `SushiToken (SUSHI) <https://www.coingecko.com/en/coins/sushi>`__
  - `Trustlines Network Token (TLN) <https://www.coingecko.com/en/coins/trustline-network>`__
  - `Uniswap (UNI) <https://www.coingecko.com/en/coins/uniswap>`__
  - `Crypto is Everywhere Around Me (CREAM) <https://www.coingecko.com/en/coins/cream>`__
  - `Bella Protocol (BEL) <https://www.coingecko.com/en/coins/bella-protocol>`__
  - `Elrond (EGLD) <https://www.coingecko.com/en/coins/elrond>`__
  - `Swerve DAO Token (SWRV) <https://www.coingecko.com/en/coins/swerve>`__
  - `Wing Finance (WING) <https://www.coingecko.com/en/coins/wing-finance>`__
  - `Akropolis Delphi (ADEL) <https://www.coingecko.com/en/coins/akropolis-delphi>`__
  - `AlphaLink (ANK) <https://www.coingecko.com/en/coins/alphalink>`__
  - `Corn (CORN) <https://www.coingecko.com/en/coins/corn>`__
  - `Salmon (SAL) <https://www.coingecko.com/en/coins/salmon>`__
  - `Carrot Finance (CRT) <https://www.coingecko.com/en/coins/carr-finance>`__
  - `FalconSwap Token (FSW) <https://www.coingecko.com/en/coins/falconswap>`__
  - `Unification (FUND) <https://www.coingecko.com/en/coins/unification>`__
  - `Hedget (HGET) <https://www.coingecko.com/en/coins/hedget>`__
  - `JackPool.Finance (JFI) <https://www.coingecko.com/en/coins/jackpool-finance>`__
  - `Pearl Finance (PEARL) <https://www.coingecko.com/en/coins/pearl-finance>`__
  - `tBridge Token (TAI) <https://www.coingecko.com/en/coins/tbridge-token>`__
  - `YF Link (YFL) <https://www.coingecko.com/en/coins/yf-link>`__
  - `YFValue (YFV) <https://www.coingecko.com/en/coins/yfvalue>`__
  - `Klaytn (KLAY) <https://www.coingecko.com/en/coins/klay>`__
  - `Klever (KLV) <https://www.coingecko.com/en/coins/klever>`__
  - `TerraKRW (KRT) <https://www.coingecko.com/en/coins/terra-krw>`__
  - `Latamcash (LMCH) <https://www.coingecko.com/en/coins/latamcash>`__
  - `Ravencoin Classic (RVC) <https://www.coingecko.com/en/coins/ravencoin-classic>`__
  - `Terra SDT (SDT) <https://www.coingecko.com/en/coins/terra-sdt>`__
  - `BiLira (TRYB) <https://www.coingecko.com/en/coins/bilira>`__
  - `Neutrino Dollar (USDN) <https://www.coingecko.com/en/coins/neutrino-dollar>`__
  - `Terra USD (UST) <https://www.cryptocompare.com/coins/ust/overview>`__
  - `Anyswap (ANY) <https://www.coingecko.com/en/coins/anyswap>`__
  - `Chi Gastoken (CHI) <https://www.coingecko.com/en/coins/chi-gastoken>`__
  - `Trump Wins Token (TRUMPWIN) <https://www.coingecko.com/en/coins/trump-wins-token>`__
  - `Trump Loses Token (TRUMPLOSE) <https://www.coingecko.com/en/coins/trump-loses-token>`__
  - `Binance leveraged token DOTDOWN (DOTDOWN) <https://www.cryptocompare.com/coins/dotdown>`__
  - `Binance leveraged token DOTUP (DOTUP) <https://www.cryptocompare.com/coins/dotup/>`__
  - `Binance leveraged token EOSDOWN (EOSDOWN) <https://www.cryptocompare.com/coins/eosdown>`__
  - `Binance leveraged token EOSUP (EOSUP) <https://www.cryptocompare.com/coins/eosup/>`__
  - `Binance leveraged token LTCDOWN (LTCDOWN) <https://www.cryptocompare.com/coins/ltcdown>`__
  - `Binance leveraged token LTCUP (LTCUP) <https://www.cryptocompare.com/coins/ltcup/>`__
  - `Binance leveraged token TRXDOWN (TRXDOWN) <https://www.cryptocompare.com/coins/trxdown>`__
  - `Binance leveraged token TRXUP (TRXUP) <https://www.cryptocompare.com/coins/trxup/>`__
  - `Binance leveraged token XRPDOWN (XRPDOWN) <https://www.cryptocompare.com/coins/xrpdown>`__
  - `Binance leveraged token XRPUP (XRPUP) <https://www.cryptocompare.com/coins/xrpup/>`__

* :release:`1.7.0 <2020-09-01>`
* :feature:`1092` Users can now refresh their manual balance entries.
* :feature:`1031` Users can now view their ethereum transactions in the history page.
* :feature:`1378` Support new OCEAN protocol token after token swap
* :feature:`1336` Balance of any of the user accounts in either yearn finance vaults or curve finance pools should now be auto-detected and displayed both in the dashboard and in the DeFi overview.
* :bug:`1393` When users set the "crypto to crypto trades" setting off, they will no longer see the USD equivalent part of crypto to crypto buys in the tax report history.
* :feature:`1085` Users can now view their exchange trades, along with there deposit and withdraw actions on the connected exchanges.
* :bug:`1321` CSV export formulas have now been fixed and should properly calculate profit/loss per different action type.
* :feature:`-` Add support for New Zealand Dollar (NZD) as a fiat currency
* :feature:`-` Add support for Brazilian Real (BRL) as a fiat currency
* :feature:`-` rotki users can now import data from their Crypto.com mobile application. For more information go to the data import component of rotki.
* :feature:`1361` Users of rotki will now no longer need to wait until the next version is available to be able to access the newly supported assets. rotki will pull newly available supported assets directly from Github.
* :bug:`1352` Defi cached state should now properly reset when an account is added or deleted.
* :bug:`1329` If aave historical data is queried in quick succession a UNIQUE constraint error will no longer be generated.
* :feature:`840` Add a new notification UI. Backend errors should now display a notification on the upper right corner.
* :feature:`983` The asset icons that are displayed in the rotki frontend have been revamped. We are now pulling icon data from coingecko so a lot more token/asset icons should be visible and up to date.
* :feature:`1235` Numerical displays can now be customized. Users can choose the thousands, the decimals separator. and the position of the currency symbol.
* :feature:`1186` Add tooltips to all app bar buttons (except drawer button)
* :bug:`1226` Fix "Get rotki Premium" menu button on macOS
* :feature:`-` Added support for the following tokens:

  - `YAM (YAM) <https://coinmarketcap.com/currencies/yam/>`__
  - `YAMv2 (YAMv2) <https://www.coingecko.com/en/coins/yam-v2>`__
  - `Serum (SRM) <https://coinmarketcap.com/currencies/serum/>`__
  - `Orion Protocol (ORN) <https://www.coingecko.com/en/coins/orion-protocol>`__
  - `Polkadot (DOT) <https://coinmarketcap.com/currencies/polkadot-new/>`__
  - `Curve DAO Token (CRV) <https://www.coingecko.com/en/coins/curve-dao-token>`__
  - `DIAToken (DIA) <https://coinmarketcap.com/currencies/dia-data/>`__
  - `Binance leveraged token BNBDOWN (BNBDOWN) <https://www.cryptocompare.com/coins/bnbdown/>`__
  - `Binance leveraged token BNBUP (BNBUP) <https://www.cryptocompare.com/coins/bnbup/>`__
  - `Binance leveraged token XTZDOWN (XTZDOWN) <https://www.cryptocompare.com/coins/xtzdown/>`__
  - `Binance leveraged token XTZUP (XTZUP) <https://www.cryptocompare.com/coins/xtzup/>`__
  - `Reserve Rights (RSR) <https://www.coingecko.com/en/coins/reserve-rights-token>`__
  - `The Sandbox (SAND) <https://www.coingecko.com/en/coins/sand>`__
  - `Tellor Tributes (TRB) <https://www.coingecko.com/en/coins/tellor>`__
  - `Nexus Mutual (NXM) <https://www.coingecko.com/en/coins/nxm>`__
  - `Wrapped Nexus Mutual (wNXM) <https://www.coingecko.com/en/coins/wrapped-nxm>`__
  - `Blocery Token (BLY) <https://www.coingecko.com/en/coins/blocery>`__
  - `DEXTools (DEXT) <https://www.coingecko.com/en/coins/dextools>`__
  - `DMM: Governance Token (DMG) <https://www.coingecko.com/en/coins/dmm-governance>`__
  - `DOS Network Token (DOS) <https://www.coingecko.com/en/coins/dos-network>`__
  - `Geeq (GEEQ) <https://www.coingecko.com/en/coins/geeq>`__
  - `MCDext Token (MCB) <https://www.coingecko.com/en/coins/mcdex>`__
  - `Mantra DAO (OM) <https://www.coingecko.com/en/coins/mantra-dao>`__
  - `PeerEx Network (PERX) <https://www.coingecko.com/en/coins/peerex-network>`__
  - `Parsiq Token (PRQ) <https://www.coingecko.com/en/coins/parsiq>`__
  - `Synthetic CBDAO (SBREE) <https://www.coingecko.com/en/coins/cbdao>`__
  - `Swingby (SWINGBY) <https://www.coingecko.com/en/coins/swingby>`__
  - `Cache Gold Token (CGT) <https://www.coingecko.com/en/coins/cache-gold>`__
  - `Centric (CNS) <https://www.coingecko.com/en/coins/centric>`__
  - `Sensorium (SENSO) <https://www.coingecko.com/en/coins/senso>`__
  - `Aave interest bearing YFI (aYFI) <https://etherscan.io/tx/0x259efe3b78bda8cf736a4afb30654d2e365cb42dc2cbe1fa8c64137673d848fd>`__
  - `Ampleforth (AMPL) <https://www.coingecko.com/en/coins/ampleforth>`__
  - `YFII.finance (YFII) <https://www.coingecko.com/en/coins/dfi-money>`__

* :release:`1.6.2 <2020-08-11>`
* :bug:`1311` When user logs out the app bar is no longer visible.
* :feature:`1303` User can now purge cached ethereum transactions and exchange data (deposits/withdrawals/trades). The next time data is fetched, the respective source will be queried to repopulate the local database cache. This might take some time depending on the amount of entries that will be queried.
* :feature:`1265` Removed fiat balance tracking as it was unnecessary. All fiat balances have now been migrated to manually tracked balances. Each fiat balance entry you had is now migrated to a corresponding manually tracked entry with location being "bank". As an example if you had 1500 EUR Fiat balance entry you will now have a manually tracked balance entry with 1500 EUR called "My EUR bank" and having a location bank.
* :bug:`1298` Fix an issue where it was not possible to add a new manual balances after editing one.
* :bug:`1243` Fix a problem where the "Get Premium" menu entry would not disappear without restarting the application.
* :feature:`1201` Changing the password when premium sync is enabled, will now display a warning to users about the change affecting synced instances.
* :feature:`1178` Users can now select which accounts they want to track for the activated defi modules. If none are selected all accounts are queried.
* :feature:`1084` Users can now select which of the available defi modules they want to activate.
* :bug:`1285` Properly track SNX tokens by pointing to the `migrated <https://blog.synthetix.io/proxy-contract-cutover-on-may-10/>`__ proxy contract
* :feature:`820` Multiple open ethereum nodes will be now also queried along with your own ethereum node or etherscan. But in smaller frequency so as not to spam those services. The additional nodes rotki now queries are:
  - MyCrypto
  - Blockscout
  - Avado pool
* :feature:`1213` Taxable actions table in the tax report and in the CSV exports now include a location.
* :bug:`1249` Fix some amounts not being converted to user's main currency correctly (two components were affected: Account Asset Balances in Accounts & Balances, and the AssetBalances component which was used in both Blockchain Balances as well as Exchange Balances sub-pages that showed totals across an asset).
* :bug:`1247` Fix glitchy autocomplete component usage which caused select menus to not open properly if the "dropdown arrows" were clicked. This has fixed the following select menus throughout the app: Asset Select, Tag Input and Tag Filter, Owned Tokens.
* :bug:`1234` Bittrex history can now be properly queried again. rotki uses bittrex v3 API from now and on.
* :bug:`-` ALQO historical price queries should now work properly again. Cryptocompare changed the mapping to XLQ and rotki had to adjust.
* :feature:`-` Added support for the following tokens

  - `UMA (UMA) <https://coinmarketcap.com/currencies/uma/>`__
  - `Ocean Protocol (OCEAN) <https://coinmarketcap.com/currencies/ocean-protocol/>`__
  - `Kusama (KSM) <https://coinmarketcap.com/currencies/kusama/>`__
  - `Pirl (PIRL) <https://coinmarketcap.com/currencies/pirl/>`__
  - `Synth sUSD (sUSD) <https://coinmarketcap.com/currencies/susd/>`__
  - `FIO Protocol (FIO) <https://coinmarketcap.com/currencies/fio-protocol/>`__
  - `THORChain (RUNE) <https://coinmarketcap.com/currencies/thorchain/>`__
  - `Suterusu (SUTER) <https://coinmarketcap.com/currencies/suterusu/>`__
  - `Darico Ecosystem Coin (DEC) <https://coinmarketcap.com/currencies/darcio-ecosystem-coin/>`__
  - `Decentr (DEC) <https://coinmarketcap.com/currencies/decentr/>`__
  - `Plutus DeFi (PLT) <https://coinmarketcap.com/currencies/plutusdefi/>`__
  - `Darwinia Network (RING) <https://coinmarketcap.com/currencies/darwinia-network/>`__
  - `TrustSwap (SWAP) <https://coinmarketcap.com/currencies/trustswap/>`__
  - `SUKU (SUKU) <https://coinmarketcap.com/currencies/suku/>`__
  - `Tendies (TEND) <https://coinmarketcap.com/currencies/tendies/>`__
  - `Unitrade (TRADE) <https://coinmarketcap.com/currencies/unitrade/>`__
  - `Augur v2 (REPV2) <https://www.augur.net/blog/v2-launch/>`__


* :release:`1.6.1 <2020-07-25>`
* :bug:`1202` The Linux rotki Appimage binary works properly again for Ubuntu <= 18.04. rotki v1.6.0 was not able to run in those Ubuntu versions.
* :bug:`1203` The selected tab in Accounts & Balances is now readable again.
* :bug:`1172` Fix the ethereum addresses for ``CHAI`` and ``cUSDT`` token.

* :release:`1.6.0 <2020-07-23>`
* :bug:`1072` Tax report progress report percentage should now work properly and negative numbers should no longer appear.
* :feature:`921` A new DeFi overview component is added. There the user can get an overview of all their balances across all DeFi protocols. For protocols that are supported further the user can click and be taken to the protocol specific page to see more details and historical accounting for that protocol.
* :feature:`1160` The Accounts & Balances page layout has been updated to increase usability. It is now split across three sub-pages: Blockchain Balances, Exchange Balances, Manual Balances (includes Fiat Balances). Exchange Balances is a new page where you will be able to see all of your asset balances for each connected exchange (previously this was only accessible from the Dashboard by clicking on an exchange).
* :bug:`1140` The Accounts column in "Blockchain Balances" is now correctly sorted by label (if it exists) or the account address.
* :bug:`1154` Tag filtering in "Manual Balances" within Accounts & Balances now works correctly if any balances do not have any tags assigned.
* :bug:`1155` Fix the cryptocompate price queries of LUNA Terra
* :bug:`1151` Fix for bittrex users so that if bittrex returns dates without a millisecond component rotki can still parse them properly.
* :feature:`1105` rotki now uses a standard compliant directory per OS to store user data. If the directory does not exist it is created and at the same time the old directory is migrated by copying it to the new one. The new directories per OS are:
  - Linux: ``~/.local/share/rotki/data``
  - OSX: ``~/Library/Application Support/rotki/data``
  - Windows: ``%LOCALAPPDATA%/rotki/data``
* :feature:`1004` Aave Lending is now supported. Users can see their deposited balance for lending, the borrowed balances and the respective APY/APR. Premium users can also retrieve all events history and get a total amount earned by lending per aToken.
* :feature:`530` You can now add ethereum addresses by ENS name. Simply use an ENS name in the ETH address field and if it can be resolved it will be appended to the tracked accounts.
* :bug:`1110` DSR Dai balance will now not be recounted with every force refresh querying of blockchain balances
* :feature:`-` Support TUSD, KNC, ZRX and the special USDC-B collateral types for makerdao vaults.
* :feature:`-` Support Australian Dollar (AUD) as fiat currency
* :feature:`-` Count Kraken `off-chain staked assets <https://support.kraken.com/hc/en-us/articles/360039879471-What-is-Asset-S-and-Asset-M->`__ as normal Kraken balance.

* :feature:`-` Added support for the following tokens

  - `Aave Interest bearing BAT (aBAT) <https://www.coingecko.com/en/coins/aave-bat>`__
  - `Aave Interest bearing Binance USD (aBUSD) <https://www.coingecko.com/en/coins/aave-busd>`__
  - `Aave Interest bearing ENJ (aENJ) <https://www.coingecko.com/en/coins/aave-enj>`__
  - `Aave Interest bearing ETH (aETH) <https://www.coingecko.com/en/coins/aave-eth>`__
  - `Aave Interest bearing KNC (aKNC) <https://www.coingecko.com/en/coins/aave-knc>`__
  - `Aave Interest bearing LEND (aLEND) <https://www.coingecko.com/en/coins/aave-lend>`__
  - `Aave Interest bearing LINK (aLINK) <https://www.coingecko.com/en/coins/aave-link>`__
  - `Aave Interest bearing MANA (aMANA) <https://www.coingecko.com/en/coins/aave-mana>`__
  - `Aave Interest bearing MKR (aMKR) <https://www.coingecko.com/en/coins/aave-mkr>`__
  - `Aave Interest bearing REN (aREN) <https://www.coingecko.com/en/coins/aave-ren>`__
  - `Aave Interest bearing REP (aREP) <https://www.coingecko.com/en/coins/aave-rep>`__
  - `Aave Interest bearing SNX (aSNX) <https://www.coingecko.com/en/coins/aave-snx>`__
  - `Aave Interest bearing SUSD (aSUSD) <https://www.coingecko.com/en/coins/aave-susd>`__
  - `Aave Interest bearing TUSD (aTUSD) <https://www.coingecko.com/en/coins/aave-tusd>`__
  - `Aave Interest bearing USDC (aUSDC) <https://www.coingecko.com/en/coins/aave-usdc>`__
  - `Aave Interest bearing USDT (aUSDT) <https://www.coingecko.com/en/coins/aave-usdt>`__
  - `Aave Interest bearing WBTC (aWBTC) <https://www.coingecko.com/en/coins/aave-wbtc>`__
  - `Aave Interest bearing ZRX (aZRX) <https://www.coingecko.com/en/coins/aave-zrx>`__
  - `Compound USDT (cUSDT) <https://www.coingecko.com/en/coins/compound-usdt>`__
  - `Compound SAI (cSAI) <https://www.coingecko.com/en/coins/compound-sai>`__
  - `Compound (COMP) <https://coinmarketcap.com/currencies/compound/>`__
  - `ALQO (ALQO) <https://coinmarketcap.com/currencies/alqo/>`__
  - `Solana (SOL) <https://coinmarketcap.com/currencies/solana/>`__
  - `Harmony (ONE) <https://coinmarketcap.com/currencies/harmony/>`__
  - `Binance leveraged token ADAUP (ADAUP) <https://www.cryptocompare.com/coins/adaup/overview>`__
  - `Binance leveraged token ADADOWN (ADADOWN) <https://www.cryptocompare.com/coins/adadown/overview>`__
  - `Binance leveraged token BTCUP (BTCUP) <https://www.cryptocompare.com/coins/btcup/overview>`__
  - `Binance leveraged token BTCDOWN (BTCDOWN) <https://www.cryptocompare.com/coins/btcdown/overview>`__
  - `Binance leveraged token ETHUP (ETHUP) <https://www.cryptocompare.com/coins/ethup/overview>`__
  - `Binance leveraged token ETHDOWN (ETHDOWN) <https://www.cryptocompare.com/coins/btcdown/overview>`__
  - `Binance leveraged token LINKUP (LINKUP) <https://www.cryptocompare.com/coins/linkup/overview>`__
  - `Binance leveraged token LINKDOWN (LINKDOWN) <https://www.cryptocompare.com/coins/linkdown/overview>`__
  - `Binance IDR Stable Coin (Binance IDR Stable Coin) <https://www.cryptocompare.com/coins/bidr/overview>`__
  - `Everipedia (IQ) <https://coinmarketcap.com/currencies/everipedia/>`__
  - `IQ.Cash (IQ) <https://coinmarketcap.com/currencies/iqcash/>`__
  - `pNetwork Token (PNT) <https://coinmarketcap.com/currencies/pnetwork/>`__
  - `Penta Network Token (PNT) <https://coinmarketcap.com/currencies/penta/>`__
  - `StormX (STMX) <https://coinmarketcap.com/currencies/stormx/>`__
  - `Arweave (AR) <https://coinmarketcap.com/currencies/arweave/>`__
  - `Celo (CELO) <https://coinmarketcap.com/currencies/celo/>`__
  - `Velas (VLX) <https://coinmarketcap.com/currencies/velas/>`__
  - `Kadena (KDA) <https://coinmarketcap.com/currencies/kadena/>`__
  - `All.me (ME) <https://www.cryptocompare.com/coins/me/overview>`__
  - `Dawn protocol (DAWN) <https://coinmarketcap.com/currencies/dawn-protocol/>`__
  - `Lucy (LUCY) <https://coinmarketcap.com/currencies/lucy/>`__
  - `BTEcoin (BTE) <https://www.coingecko.com/en/coins/btecoin>`__
  - `King DAG (KDAG) <https://coinmarketcap.com/currencies/king-dag/>`__
  - `The Force Protocol (FOR) <https://coinmarketcap.com/currencies/the-force-protocol/>`__
  - `Balancer (BAL) <https://coinmarketcap.com/currencies/balancer/>`__
  - `Bitchery (BCHC) <https://coinmarketcap.com/currencies/bitcherry/>`__
  - `bZx protocol (BZRX) <https://coinmarketcap.com/currencies/bzx-protocol/>`__
  - `Meta (MTA) <https://coinmarketcap.com/currencies/meta/>`__
  - `WazirX token (WRX) <https://coinmarketcap.com/currencies/wazirx/>`__
  - `xDAI STAKE (STAKE) <https://coinmarketcap.com/currencies/xdai/>`__
  - `yearn.finance (YFI) <https://coinmarketcap.com/currencies/yearn-finance/>`__
  - `MimbleWimbleCoin (MWC) <https://coinmarketcap.com/currencies/mimblewimblecoin/>`__

* :release:`1.5.0 <2020-06-10>`
* :bug:`986` Allows the unsetting of the RPC endpoint
* :feature:`918` Premium users can now set watchers for their vaults. When the watched vault gets below or above a certain collateralization ratio they get an email alert.
* :bug:`836` Allows the use of non-checksummed eth addresses in the frontend.
* :bug:`1016` rotki users can now delete their rotki premium API keys via API Keys -> rotki Premium.
* :feature:`1015` rotki now lets the user manually refresh and take a snapshot of their balances, even if the balance save frequency has not lapsed. This functionality is accessible through the Save Indicator (floppy disk icon on the app bar).
* :feature:`707` rotki now supports makerdao vaults. The vaults of the user are autodetected and they can see all details of each
  vault in the DeFi borrowing section. Premium users can also see historical information and total interest owed or USD lost to liquidation.
* :feature:`917` rotki now has a new and improved Dashboard. Users can view their total net worth as well as totals per source of balances (exchanges, blockchains, and manual entries), as well as filter the full asset listing.
* :bug:`995` Importing from cointracking.info should now work again. Adjust to the latest cointracking.info CSV export format.
* :feature:`971` rotki's initial loading and welcome screens are now integrated with an improved UI and a scrolling robin in the background to welcome the user.
* :feature:`988` General and Accounting settings have been consolidated into one Settings page, accessed via the User Menu, where users can access them as separate tabs.
* :feature:`763` rotki users can now change their password in the app's settings in the "User & Security" tab.
* :bug:`962` Fix infinite loop in Coinbase trades query
* :feature:`-` rotki users now have two options to further enhance their privacy. If a user wants to temporarily obscure values in the application, they can do so by turning `Privacy Mode` on and off in the User Menu. Additionally, if a user wants to scramble their data (e.g. before sharing screenshots or videos), they can do so via the `Scramble Data` setting in the application's General Settings.
* :bug:`966` rotki now supports the new Kraken LTC and XRP trade pairs
* :feature:`-` Added support for the following tokens

  - `Aave Interest bearing DAI (aDAI) <https://www.coingecko.com/en/coins/aave-dai>`__
  - `Loki (LOKI) <https://coinmarketcap.com/currencies/loki/>`__
  - `HyperDAO (HDAO) <https://coinmarketcap.com/currencies/hyperdao/>`__
  - `VeChain Thor (VTHO) <https://www.cryptocompare.com/coins/vtho/overview>`__
  - `JUST (JST) <https://coinmarketcap.com/currencies/just/>`__
  - `3x Short Bitcoin Cash Token (BCHBEAR) <https://coinmarketcap.com/currencies/3x-short-bitcoin-cash-token/>`__
  - `3x Long Bitcoin Cash Token (BCHBULL) <https://coinmarketcap.com/currencies/3x-long-bitcoin-cash-token/>`__
  - `3x Short Bitcoin SV Token (BSVBEAR) <https://coinmarketcap.com/currencies/3x-short-bitcoin-sv-token/>`__
  - `3x Long Bitcoin SV Token (BSVBULL) <https://coinmarketcap.com/currencies/3x-long-bitcoin-sv-token/>`__
  - `Connectome (CNTM) <https://www.coingecko.com/en/coins/connectome>`__
  - `Loon Network (LOON) <https://www.cryptocompare.com/coins/loon/overview>`__
  - `Celo Gold (CGLD) <https://coinmarketcap.com/currencies/celo/>`__
  - `TNC Coin (TNC) <https://coinmarketcap.com/currencies/tnc-coin/>`__
  - `Handshake (HNS) <https://coinmarketcap.com/currencies/handshake/>`__
  - `DEAPcoin (DEP) <https://coinmarketcap.com/currencies/deapcoin/>`__
  - `VideoCoin (VID) <https://coinmarketcap.com/currencies/videocoin/>`__
  - `Unicorn Technology International (UTI) <https://www.cryptocompare.com/coins/uti/overview>`__

* :release:`1.4.2 <2020-04-29>`
* :bug:`927` rotki should no longer fail to handle HTTP Rate limiting if your web3 providing node rate limits you.
* :bug:`950` If too many BTC accounts are used rotki will no longer delay for a long time due to balance query rate limiting. Proper batching of queries to both bitcoin.info and blockcypher is now happening.
* :bug:`942` Properly save all historical balances to the DB when a user has input manually tracked balances.
* :bug:`946` Handle the malformed response by kraken that is sent if a Kraken user has no balances.
* :bug:`943` If Kraken sends a malformed response rotki no longer raises a 500 Internal server error. Also if such an error is thrown during setup of any exchange and a stale object is left in the rotki state, trying to setup the exchange again should now work and no longer give an error that the exchange is already registered.
* :bug:`930` Etherscan API keys are now properly included in all etherscan api queries. Also etherscan API key is no longer compulsory.
* :feature:`922` Speed up ethereum chain balance queries by utilizing the eth-scan contract to batch multiple ether and token balance queries into a single call.
* :bug:`928` Action buttons in overlays ('Sign In', 'Create', etc.) are now never hidden by the privacy dialog regardless of resolution, app scaling, or zoom.
* :feature:`908` Adds the ability to view the full amount on tables when hovering over a hint (asterisk) indicating that the display number has been rounded.
* :bug:`924` LINK is now properly supported for Gemini balance and trade queries.
* :feature:`912` Adds total net value to the dashboard, fiat, and manual balances table. Makes account balance totals to reflect the filtered results.

* :feature:`-` Added support for the following tokens

  - `Cartesi token (CTSI) <https://coinmarketcap.com/currencies/cartesi/>`__
  - `Revain (REV) <https://coinmarketcap.com/currencies/revain/>`__
  - `Ubique chain of things (UCT) <https://coinmarketcap.com/currencies/ubique-chain-of-things/>`__
  - `YOU COIN (YOU) <https://coinmarketcap.com/currencies/you-coin/>`__

* :release:`1.4.1 <2020-04-22>`
* :bug:`-` Improve internal DSR mechanics so that even with hardly anyone using the DSR as of this release, rotki can still find DSR chi values to provide historical reports of DSR profit.
* :bug:`904` For Kraken users take into account the worst-case API call counter and make sure the maximum calls are not reached to avoid prolonged API bans.
* :bug:`895` Fixes manually tracked balances value column header not updating properly.
* :bug:`899` If a user's ethereum account held both old and new REP the new REP's account balance should now be properly automatically detected.
* :bug:`896` If the current price of an asset of a manually tracked balance can not be found, a value of zero is returned instead of breaking all manually tracked balances.
* :feature:`838` Added additional information about API Keys that can be set up by the user and grouped the API connections page into 3 categories: rotki Premium / Exchanges / External Services.
* :feature:`-` Added support for the following tokens

  - `Rupiah token (IDRT) <https://coinmarketcap.com/currencies/rupiah-token/>`__
  - `Exchange Union (XUC) <https://coinmarketcap.com/currencies/exchange-union/>`__
  - `Compound DAI (cDAI) <https://coinmarketcap.com/currencies/compound-dai/>`__
  - `Compound BAT (cBAT) <https://etherscan.io/address/0x6c8c6b02e7b2be14d4fa6022dfd6d75921d90e4e>`__
  - `Compound ETH (cETH) <https://etherscan.io/address/0x4ddc2d193948926d02f9b1fe9e1daa0718270ed5>`__
  - `Compound Augur (cREP) <https://www.coingecko.com/en/coins/compound-augur>`__
  - `Compound USD coin (cUSDC) <https://www.coingecko.com/en/coins/compound-usd-coin>`__
  - `Compound Wrapped BTC (cWBTC) <https://www.coingecko.com/en/coins/compound-wrapped-btc>`__
  - `Compound 0x (cZRX) <https://www.coingecko.com/en/coins/compound-0x>`__

* :release:`1.4.0 <2020-04-16>`
* :feature:`807` Enables the addition and querying of manually tracked balances.
* :bug:`874` Fixed a bug where if invalid credentials were given to setup an exchange a 500 error was returned. The error is now handled gracefully.
* :bug:`852` PUT or DELETE on ``/api/1/blockchains/eth`` without etherscan keys configured no longer results in 500 internal server error.
* :feature:`869` The application menu now has some customized menu items. Users can now access the `Usage Guide`, `FAQ`, `Issues & Feature Requests`, and `Logs Directory` from within the Help menu. Additionally, there is a `Get rotki Premium` menu item for easy access to the premium subscription purchase page. Finally, both backend and frontend logs (``rotkehlchen.log`` and ``rotki-electron.log`` respectively) are now found in these standard locations per OS:

  * Linux: ``~/.config/rotki/logs``
  * OSX: ``~/Library/Application Support/rotki/logs``
  * Windows: ``<WindowsDrive>:\Users\<User>\Roaming\rotki\logs\``
* :feature:`862` Added a new API endpoint ``/api/1/ping`` as quick way to query API status for client/frontend initialization.
* :feature:`860` Added a new API endpoint ``/api/1/assets/all`` to query information about all supported assets.
* :bug:`848` Querying ``/api/1/balances/blockchains/btc`` with no BTC accounts tracked no longer results in a 500 Internal server error.
* :bug:`837` If connected to an ethereum node, the connection status indicator should now properly show that to the user.
* :bug:`830` If using alethio detecting tokens from an address that contains more than 10 tokens should now work properly
* :bug:`805` rotki can now accept passwords containing the " character
* :feature:`764` Gemini exchange is now supported. Trades, deposits, withdrawals and balances from that exchange can now be queried.
* :feature:`-` Add support for the South African Rand  (ZAR - R) as a fiat currency
* :feature:`-` Added support for the following tokens

  - `Standard Tokenization Protocol (STPT) <https://coinmarketcap.com/currencies/standard-tokenization-protocol/>`__
  - `IRISnet (IRIS) <https://coinmarketcap.com/currencies/irisnet/>`__
  - `Hive (HIVE) <https://coinmarketcap.com/currencies/hive-blockchain/>`__
  - `Hive dollar (HBD) <https://coinmarketcap.com/currencies/hive-dollar/>`__
  - `Swipe (SXP) <https://coinmarketcap.com/currencies/swipe/>`__
  - `Elamachain (ELAMA) <https://coinmarketcap.com/currencies/elamachain/>`__
  - `Starchain (STC) <https://coinmarketcap.com/currencies/starchain/>`__
  - `3X Short Bitcoin Token (BEAR) <https://coinmarketcap.com/currencies/3x-short-bitcoin-token/>`__
  - `3X Long Bitcoin Token (BULL) <https://coinmarketcap.com/currencies/3x-long-bitcoin-token/>`__
  - `3X Short Ethereum Token (ETHBEAR) <https://coinmarketcap.com/currencies/3x-short-ethereum-token/>`__
  - `3X Long Ethereum Token (ETHBULL) <https://coinmarketcap.com/currencies/3x-long-ethereum-token/>`__
  - `3X Short TRX Token (TRXBEAR) <https://coinmarketcap.com/currencies/3x-short-trx-token/>`__
  - `3X Long TRX Token (TRXBULL) <https://coinmarketcap.com/currencies/3x-long-trx-token/>`__
  - `3X Short EOS Token (EOSBEAR) <https://www.cryptocompare.com/coins/eosbear/overview>`__
  - `3X Long EOS Token (EOSBULL) <https://www.cryptocompare.com/coins/eosbull/overview>`__
  - `3X Short XRP Token (XRPBEAR) <https://www.cryptocompare.com/coins/xrpbear/overview>`__
  - `3X Long XRP Token (XRPBULL) <https://www.cryptocompare.com/coins/xrpbull/overview>`__
  - `3X Short BNB Token (BNBBEAR) <https://coinmarketcap.com/currencies/3x-short-bnb-token/>`__
  - `3X Long BNB Token (BNBBULL) <https://coinmarketcap.com/currencies/3x-long-bnb-token/>`__
  - `HEX (HEX) <https://www.coingecko.com/en/coins/hex>`__
  - `Binance KRW (BKRW) <https://www.cryptocompare.com/coins/bkrw/overview>`__


* :release:`1.3.0 <2020-03-20>`
* :feature:`779` OSX: User can now exit the application by simply pressing [X]
* :bug:`794` If etherscan rate limits the user it should now be handled correctly after their new changes ... again
* :feature:`643` rotki will now autodetect the tokens owned by each of your ethereum accounts. Integration with alethio is possible, and you can add an Alethio API key.
* :bug:`790` SegWit addresses (Bech32) can now be added to BTC balances.
* :feature:`-` rotki should now remember your window size, position, and maximized state after closing the app.
* :bug:`783` Fixes the update indicator to indicate to users if their client is out of date.
* :feature:`-` Added support for the following tokens

  - `Bosagora (BOA) <https://coinmarketcap.com/currencies/bosagora/>`__
  - `Nervos Network (CKB) <https://coinmarketcap.com/currencies/nervos-network/>`__
  - `Molecular Future Token (MOF) <https://coinmarketcap.com/currencies/molecular-future/>`__
* :feature:`-` Add support for the newly added kraken FX trade pairs

* :release:`1.2.1 <2020-03-10>`
* :bug:`770` Adds loading screen while waiting for the backend to start.
* :bug:`772` Getting a rate limit error from Etherscan should be now handled properly.
* :feature:`-` Support TRX in kraken, since it got listed.

* :release:`1.2.0 <2020-03-01>`
* :feature:`705` Support MakerDAO's DAI Savings Rate (DSR)
* :bug:`502` The OSX rotki app icon should no longer be blurry.
* :bug:`698` rotki should now also display the version in the UI for Windows and OSX.
* :bug:`709` rotki no longer crashes after second time of opening the application in Windows.
* :bug:`716` The rotki logs for linux now go into a proper directory: ``~/.config/rotki/logs``
* :feature:`461` You can now label your blockchain accounts and tag them with any number of custom tags to group them into categories. Tags can be customized.
* :bug:`739` If there is an error during DBUpgrade or if the user uses old software to run a new DB we don't crash and burn with a 500 error but instead show a proper message.
* :bug:`731` Fixed cointracking file import.
* :bug:`726` Fail gracefully and don't throw a 500 server error if blockchain balance query fails.
* :bug:`724` If latest block remote query fails do not revert to etherscan but persist with using the provided ethereum node after warning the user.
* :feature:`-` Added support for the following tokens

  - `LTO Network (LTO) <https://coinmarketcap.com/currencies/lto-network/>`__
  - `Verasity (VRA) <https://coinmarketcap.com/currencies/verasity/>`__
  - `Chai (CHAI) <https://etherscan.io/token/0x06af07097c9eeb7fd685c692751d5c66db49c215/>`__
  - `Coti (COTI) <https://coinmarketcap.com/currencies/coti/>`__
  - `MovieBloc (MBL) <https://coinmarketcap.com/currencies/moviebloc/>`__
  - `Alibaba Coin (ABBC) <https://coinmarketcap.com/currencies/abbc-coin/>`__
  - `WaykiChain (WICC) <https://coinmarketcap.com/currencies/waykichain/>`__

* :release:`1.1.1 <2020-02-06>`
* :bug:`693` Fix crash in OSX .dmg package version that occurred with v1.1.0

* :release:`1.1.0 <2020-02-05>`
* :feature:`626` rotki now accepts addition of API keys for external services such as etherscan or cryptocompare.
* :feature:`46` Coinbase Pro is now supported. Trades, deposits, withdrawals and balances in that exchange can now be queried.
* :feature:`583` The UI's notifications can finally be copy pasted.
* :feature:`168` Users can now force-refresh exchange/blockchain balances via the UI and ignore the cache.
* :feature:`354` Introduces a modern, easily extendable material design UI based on Vue.js and Vuetify.
* :feature:`404` Removed ZMQ as the messaging layer between backend - frontend and introduced a full-fledged REST API instead.
* :bug:`465` Asset icons and names show consistently in the UI after the vue.js rewrite.
* :feature:`-` Added support for the following tokens

  - `Orchid (OXT) <https://coinmarketcap.com/currencies/orchid/>`__
  - `DREP (DREP) <https://coinmarketcap.com/currencies/drep/>`__
  - `Origin Protocol (OGN) <https://coinmarketcap.com/currencies/origin-protocol/>`__
  - `Token Club (TCT) <https://coinmarketcap.com/currencies/tokenclub/>`__
  - `Tap (XTP) <https://coinmarketcap.com/currencies/tap/>`__
  - `Xensor (XSR) <https://coinmarketcap.com/currencies/xensor/>`__

* :release:`1.0.7 <2020-01-04>`
* :bug:`605` Adding a premium API key via the front-end now works properly again.
* :bug:`602` Fixed a bug that lead to the coinbase exchange integration not working.

* :release:`1.0.6 <2019-12-31>`
* :bug:`589` If there is an error an unexpected error during sign-in properly catch it and add a log entry.
* :bug:`588` The electron log is now written in the proper directory depending on the Operating system.
* :bug:`587` If a user has a disabled taxfree period setting rotki no longer fails to sign the user in.
* :bug:`561` Export unique asset symbols during CSV exporting and not long name descriptions.
* :feature:`-` Add support for the Turkish Lyra  (TRY - ₺) as a fiat currency
* :feature:`-` Add support for the Russian ruble (RUB - ‎₽) as a fiat currency
* :feature:`-` Add support for the Swiss Franc (CHF - Fr.) as a fiat currency
* :feature:`-` Added support for the following tokens

  - `Troy (TROY) <https://coinmarketcap.com/currencies/troy/>`__
  - `Hycon (HYC) <https://coinmarketcap.com/currencies/hycon/>`__

* :release:`1.0.5 <2019-11-30>`
* :feature:`547` Support Multicollateral DAI upgrade and Single Collateral DAI renaming to SAI.
* :bug:`545` Trades from all Kraken pairs should now be processed properly again. For example all SC trade pairs should now work again.
* :bug:`543` User will not get unexpected balance results in the same rotki run due to same cache being used for different arguments.
* :feature:`541` If the user allows anonymous usage analytics are submitted to a server for analysis of the application's active users.
* :feature:`-` Rebranding Rotkehlchen to rotki inside the application. All website and api links should now target rotki.com
* :bug:`534` Old external trades can now be edited/deleted properly again.
* :bug:`527` If cryptocompare query returns an empty object rotki client no longer crashes.

* :feature:`-` Added support for the following tokens

  - `ArpaChain (ARPA) <https://coinmarketcap.com/currencies/arpa-chain/>`__
  - `Kava (KAVA) <https://coinmarketcap.com/currencies/kava/>`__
  - `Medibloc (MED) <https://coinmarketcap.com/currencies/medibloc/>`__
  - `FNB Protocol (FNB) <https://coinmarketcap.com/currencies/fnb-protocol/>`__
  - `Pledge coin (PLG) <https://coinmarketcap.com/currencies/pledge-coin/>`__
  - `SIX Network (SIX) <https://coinmarketcap.com/currencies/six/>`__
  - `W Green Pay (WGP) <https://coinmarketcap.com/currencies/w-green-pay/>`__
  - `FLETA (FLETA) <https://coinmarketcap.com/currencies/fleta/>`__
  - `PAX Gold (PAXG) <https://coinmarketcap.com/currencies/pax-gold/>`__
  - `Hdac (HDAC) <https://coinmarketcap.com/currencies/hdac/>`__

* :release:`1.0.4 <2019-10-04>`
* :feature:`498` Users can now import data from Cointracking into rotki. Create a CSV export from Cointracking and import it from the Import Data menu.
* :bug:`500` Fix cryptocompare price queries for LBRY credits.
* :feature:`505` Support the new cryptocompare v2 historical price [API](https://blog.cryptocompare.com/historical-data-api-update-4ee44c549a8f).
* :feature:`499` All actions (trades, deposits, withdrawals, ethereum transactions, margin positions) are now saved in the DB.
* :feature:`-` Support WorldWideAssetExchange token for Bittrex after it got renamed to `WAXP <https://international.bittrex.com/Market/Index?MarketName=BTC-WAXP>`__ in that exchange.
* :feature:`-` Added support for the following tokens

  - `Perling (PERL) <https://coinmarketcap.com/currencies/perlin/>`__
  - `HedgeTrade (HEDG) <https://coinmarketcap.com/currencies/hedgetrade/>`__
  - `Hedera Hashgraph (HBAR) <https://coinmarketcap.com/currencies/hedera-hashgraph/>`__
  - `Morpheus Network (MRPH) <https://coinmarketcap.com/currencies/morpheus-network/>`__
  - `Chiliz (CHZ) <https://coinmarketcap.com/currencies/chiliz/>`__
  - `Binance USD (BUSD) <https://coinmarketcap.com/currencies/binance-usd/>`__
  - `Band Protocol (BAND) <https://coinmarketcap.com/currencies/band-protocol/>`__
  - `Beam Token (BEAM) <https://coinmarketcap.com/currencies/beam/>`__

* :release:`1.0.3 <2019-08-30>`
* :feature:`453` If a newer version exists the user is notified at the start of the application and is given a link to download it.
* :feature:`487` USDT can now also be monitored as an ethereum token.
* :feature:`26` rotki is now available as a .dmg installer for OSX.
* :bug:`426` Opening the rotki electron app in OSX now works properly the first time.
* :feature:`296` Add support for the Coinbase exchange.
* :bug:`480` Calculating accounting with empty history no longer throws an exception.
* :bug:`469` Fixes error with OTC trades.
* :bug:`463` Converts tax report start and end time to local time.
* :bug:`467` Removing ETH tokens for which a cryptocompare query failed to find a price now work properly.
* :feature:`458` Binance users now also have their deposit/withdrawal history taken into account during profit/loss calculation.
* :feature:`457` Bittrex users now also have their deposit/withdrawal history taken into account during profit/loss calculation.
* :bug:`451` An assertion will no longer stop balances from being saved for some FIAT assets.

* :feature:`-` Added support for the following tokens

  - `Pixel <https://coinmarketcap.com/currencies/pixel/>`__
  - `Bittrex Credit Tokens <https://bittrex.zendesk.com/hc/en-us/articles/360032214811/>`__
  - `Cocos-BCX <https://coinmarketcap.com/currencies/cocos-bcx/>`__
  - `Akropolis <https://coinmarketcap.com/currencies/akropolis/>`__

* :release:`1.0.2 <2019-08-04>`
* :feature:`-` Added support for the following tokens

  - `Contentos <https://coinmarketcap.com/currencies/contentos/>`__
* :feature:`442` If a user provides a Kraken API key with insufficient permissions we no longer accept it and also provide them with a proper error message.
* :bug:`443` Fix bug in deserialization of non-exact floating point kraken timestamp values which could lead to a crash during tax report generation.

* :release:`1.0.1 <2019-08-02>`
* :feature:`425` Users can now provide arguments to the backend via a config file. For more information check the `docs <https://rotkehlchen.readthedocs.io/en/latest/usage_guide.html#set-the-backend-s-arguments>`__.
* :feature:`-` Added support for the following tokens

  - `Luna Coin <https://coinmarketcap.com/currencies/luna-coin/>`__
  - `Luna Terra <https://coinmarketcap.com/currencies/terra/>`__
  - `Spin Protocol <https://coinmarketcap.com/currencies/spin-protocol/>`__
  - `Blockcloud <https://coinmarketcap.com/currencies/blockcloud/>`__
  - `Bloc.Money <https://coinmarketcap.com/currencies/bloc-money/>`__
  - `Chromia  <https://coinmarketcap.com/currencies/chromia/>`__
* :feature:`428` Better handle unexpected data from external sources.
* :bug:`76` Handle poloniex queries returning null for the fee field.
* :bug:`432` If historical price for a trade is not found gracefully skip the trade. Also handle cryptocompare query edge case.
* :bug:`429` Properly handle 429 http response from blockchain.info by backing off by the suggested number of seconds and then trying again.

* :release:`1.0.0 <2019-07-22>`
* :bug:`420` There are no more negative percentages at tax report generation progress
* :bug:`392` Revisiting usersettings properly updates per account tables if an account has been deleted before.
* :bug:`325` Tracking accounts/tokens in user settings will now be immediately reflected on the dashboard.
* :bug:`368` Fixes broken navigation after visiting Statistics page.
* :bug:`361` Rotkehlchen no longer misses the last trade when processing history inside a timerange.
* :bug:`349` Copy paste should now work on OSX.
* :feature:`332` Add notifications area for actionable warnings/errors.
* :feature:`350` Add support for remote ethereum nodes and not just local ones.
* :feature:`329` Maintain a list of supported assets and converters from/to each exchange or service.
* :feature:`194` Add setting for date display format.
* :bug:`334` Handle too many requests error for the exchangerates api.
* :bug:`323` Properly display usd value For JPY and some other assets in kraken where XXBT is the quote asset.
* :bug:`320` The user settings pane is now always responsive, even when loaded a second time.
* :feature:`313` Premium feature: The statistic pane now has two different graphs to explore the distribution of value of the user. One shows the distribution of the total net value across different locations and the other across all assets the user holds.
* :feature:`312` Premium feature: The statistic pane now has a graph where users can check how any asset's amount and total usd value progresses over time.
* :bug:`314` Exchangerates api is now queried with priority and as such there are no more delays at the startup of the application due to unresponsive FOREX api calls.
* :feature:`272` Added a statistics pane. Premium users can now see a graph of their net value over time there.
* :bug:`299` IOTA historical price queries now work properly.
* :bug:`288` After a user re-login querying fiat prices will no longer throw exceptions.
* :bug:`273` Fallback to fetching NANO Price using XRB (Raiblocks) symbol before the rebranding.
* :bug:`283` OTC Trades table is now properly rendered again
* :feature:`268` Version name is now included in rotkehlchen binaries and other artifacts.

* :release:`0.6.0 <2019-01-21>`
* :feature:`92` Cache and have multiple APIs to query for fiat price queries.
* :feature:`222` Add a progress indicator during the tax report generation.
* :bug:`134` When rotkehlchen makes too many requests to Binance and gets a 429 response it now backs off and waits a bit.
* :bug:`241` When incurring margin trade loss the lost asset's available amount is now also reduced.
* :bug:`240` Poloniex settlement buys now incur the correct amount of BTC loss when processed.
* :bug:`218` Tax report details in the UI should no longer show NaN values in some columns.
* :bug:`231` Selling an asset that will fork, before it does now also reduces the forked asset amount.
* :bug:`232` Multiple rotkehlchen users will no longer share same cache files.
* :feature:`229` Rotkehlchen can now work and migrate to sqlcipher v4.
* :bug:`206` Fixes an error when adding a bitcoin account for the first time.
* :bug:`209` Fixes error during login due to invalid date being saved.
* :bug:`223` Fix error in profit/loss calculation due to bugs in the search of the FIFO queue of buy events.
* :feature:`221` Rotkehlchen is now shielded against inconsistencies of cryptocompare FIAT data.
* :bug:`219` Poloniex BTC settlement loss calculation is now correct.
* :bug:`217` Tax report CSV exports should now agree with the app report.
* :bug:`211` Handle the BCHSV fork in Kraken properly.

* :release:`0.5.0 <2018-11-10>`
* :bug:`201` Having ICN in Kraken from 31/10 to 31/11 2018 will not lead rotkehlchen to crash.
* :feature:`186` Pressing Enter at signin/create new account and other popups will submit them just like clicking the form button.
* :bug:`197` Rotkehlchen no longer crashes at restart if a "No" tax_free_period is given
* :bug:`185` Ethereum node connection indicator should always properly indicate the connection status to the underlying ethereum node
* :bug:`184` If Rotkehlchen brand name in top left is clicked, open browser to rotkehlchen.io instead of showing the sign-in popup
* :bug:`187` Exchange balance tables no longer become unresponsive if visited multiple times.
* :feature:`178` New logout api call. Users can now logout of a rotkehlchen session.
* :bug:`181` Take 0 net balance into account when doing balance queries and not crash.
* :bug:`156` Overflow should now scroll completely and properly on mac.
* :feature:`138` Add an option to allow for anonymizing of all sensitive rotkehlchen logs.
* :feature:`132` Added a UI widget showing if rotkehlchen is connected to an ethereum node
* :bug:`173` Price querying for IOTA should now work properly with cryptocompare

* :release:`0.4.0 <2018-09-23>`
* :feature:`144` Rotkehlchen now starts fully supporting Bitmex and allows querying Bitmex history for tax calculations.
* :bug:`163` Properly handle errors in the tax report calculation and in other asynchronous tasks.
* :bug:`155` Check if the local ethereum node is synced before querying balances from it.
* :feature:`153` Add a ``version`` command to display the rotkehlchen version.
* :bug:`159` Gracefully exit if an invalid argument is provided.
* :bug:`151` If an asset stored at Bittrex does not have a BTC market rotkehlchen no longer crashes.
* :feature:`148` Add icons for all tokens to the UI.
* :feature:`74` Add experimental support for Bitmex. Supporting only simple balance query for now.
* :bug:`135` Fix bug in converting binance sell trades to the common rotkehlchen format
* :bug:`140` Don't log an error if the manual margin file is not found

* :release:`0.3.2 <2018-08-25>`
* :feature:`95` Add a UI widget to display the last time the balance data was saved in the DB.
* :bug:`126` Refuse to generate a new tax report if one is in progress and also clean previous report before generating a new one.
* :bug:`123` Return USD as default main currency if DB is new
* :bug:`101` Catch the web3 exception if using a local client with an out of sync chain and report a proper error in the UI
* :bug:`86` Fixed race condition at startup that could result in the banks balance displaying as NaN.
* :bug:`103` After removing an exchange's API key the new api key/secret input form is now properly re-enabled
* :bug:`99` Show proper error if kraken or binance api key validation fails due to an invalid key having been provided.

* :release:`0.3.1 <2018-06-25>`
* :bug:`96` Periodic balance data storage should now also work from the UI.

* :release:`0.3.0 <2018-06-24>`
* :feature:`90` Add configuration option for it and periodically save balances data in the database
* :bug:`91` Provide more accurate name for the setting for the date from which historical data starts
* :bug:`89` Many typing bugs were found and fixed
* :bug:`83` Fix a bug that did not allow adding or removing ethereum tokens from the tracker
* :feature:`79` Do not crash with exception if an exchange is unresponsive, but instead warn the user.
* :bug:`77` Fix bug caused by reading `taxfree_after_period` from the database

* :release:`0.2.2 <2018-06-05>`
* :bug:`73` Fixer.io api switched to be subscription based and its endpoints are now locked, so we switch to a different currency converter api.
* :bug:`68` All kraken pairs should now work properly. Users who hold XRP, ZEC, USD, GP, CAD, JPY, DASH, EOSD and USDT in kraken will no longer have any problems.

* :release:`0.2.1 <2018-05-26>`
* :bug:`66` Persist all eth accounts in the database as checksummed. Upgrade all existing DB accounts.
* :bug:`63` Unlocking a user account for an application is no longer slow if you have lots of historical price cache files.
* :bug:`61` Overcome etherscan's limit of 20 accounts per query by splitting the accounts list

* :release:`0.2.0 <2018-05-13>`
* :feature:`51` Add customization for the period of time after which trades are tax free.
* :bug:`50` rotkehlchen --help now works again
* :feature:`45` Add option to customize including crypto to crypto trades.
* :feature:`42` Move the accounting settings to their own page.

* :release:`0.1.1 <2018-04-27>`
* :bug:`37` Fix a bug where adding an ethereum account was throwing an exception in the UI.

* :release:`0.1.0 <2018-04-23>`
