# Native PulseChain support in rotki

**Feasibility study · 20 December 2026 UTC · chain 369 (0x171) · rotki develop at `3fb09b99aa`**

## Decision

**Keep PulseChain history experimental and explicitly selected.** The original 300-method cost guard stopped two large imports. The extended runs in [section 10](#10-extended-sync-results) test a larger budget. A clean database checkpoint confirms that rotki processed what the service returned. It cannot certify that the service listed every transaction. Opt-in PLS and known-token balances remain feasible without new infrastructure.

**[Update from the bounded rotki prototype](#9-bounded-fusionscan-prototype)** · Splitting FusionScan queries recovered both stress accounts’ internal and ERC20 listings. The two lists alone identified 10,128 and 3,168 distinct parents. Neither full database sync finished within the initial request budget. A smaller interrupted import resumed to the same 75 parents, ten internal transfers and 75 receipts as a clean run. The extended runs completed with 10,153 and 3,176 parents respectively. Sections 9 and 10 use rotki’s real synchronization code. Section 3 describes the earlier standalone experiments.

The strongest standalone result came from **FusionScan plus public RPC**, independent of the native explorer API. The three completed address imports yielded 12, 276 and 749 distinct parents in 5.48, 37.03 and 137.12 seconds, with matching receipts. A fourth, token-heavy account reached 9,763 parents and still had incomplete internal history. Otterscan missed log-only transfers in both directions. Its internal operations list also included 25 reverted calls in two successful transactions. The native explorer filtered a requested block out of page 1 while returning it on page 2.

See the [explorer diagnosis](#why-the-native-explorer-loses-transfers), [Otterscan controls](#otterscan-compared-with-blocks-receipts-and-traces), [provider tests](#alternative-indexers-and-application-evidence), [benchmarks](#full-range-retrieval-benchmarks) and [release conditions](#architecture-and-release-decision-after-standalone-tests).

| Scope | Evidence and release condition |
|---|---|
| PLS and known ERC20 balances | Feasible now with a small scanner change. The inherited scanner works. The current rotki scanner fails both token methods. |
| Generic transfers, gas and WPLS | Reuse the Sonic L1 path. Validate manual hash import, internal transfers and wrap event counts before exposing these capabilities. |
| Account history | FusionScan plus RPC passed three full-range comparisons. The prototype recovered both stress listings. See section 10 for full imports and the remaining coverage risks. |
| Historical balances and accounting | Require a fork cutoff and explicit opening quantities. Unpriced assets and unknown acquisition costs must remain visible. |
| PulseX, LP pricing, farms and bridges | Separate work after the generic chain. Swap topics match Uniswap V2, liquidity topics differ. |

No new rotki service, hosted index or contract deployment is needed for the balance scope. The history adapter described below is conditional on resolving the observed failures.

### Method and references

Compared the local merged changes for Ink PR #13065 (`2ff2d95a23`) and Sonic PR #12913 (`b65a49f99c`) with today's tree. Used read-only HTTP GETs, JSON-RPC POSTs, Python ABI encoding and decoding, rotki's actual transaction deserializer, and immutable SQLite reads of the packaged global DB. Inputs were public contracts and externally owned accounts (EOAs) sampled from public block data for the history tests. No rotki profiles, user-supplied addresses, private data, credentials or paid plans were used. This is a short observation from one network, with no uptime guarantee or end-to-end app test. Live prices are samples of API behavior.

Ink supplies a useful registration and test checklist. Its ETH and L1-fee handling and PRO indexer choice do not apply. Sonic supplies the manager, ordinary EVM fees, distinct native asset, wrapped-token and accounting patterns. Its merged tree and current inquirer use the shared scanner. The historical commit narrative alone is misleading for scanner selection. Sonic's separate Beets work is a useful scope boundary.

### Public inputs

| Alias | Checksummed address |
|---|---|
| WPLS | `0xA1077a294dDE1B09bB078844df40758a5D0f9a27` |
| PLSX | `0x95B303987A60C71504D99Aa1b13B4DA07b0790ab` |
| Copied WETH | `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` |
| Copied DAI | `0x6B175474E89094C44Da98b954EedeAC495271d0F` |
| Copied USDC | `0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48` |
| Bridged USDC | `0x15D38573d2feeb82e7ad5187aB8c1D52810B1f07` |
| Copied DAI/WETH pair | `0xA478c2975Ab1Ea89e8196811F51A7B7Ade33eB11` |
| R2, PulseX V2 router | `0x165C3410fC91EF562C50559f7d2289fEbed552d9` |

## 1. Public RPC and historical state

Candidates came from [Chainlist](https://chainid.network/chain/369/) and [additional public endpoints](https://chainlist.org/chain/369). Measured two rounds of five sequential `eth_blockNumber` requests per responsive provider, with independent HTTP connections, several minutes apart. The four responders returned `eth_chainId = 0x171` and agreed on block hashes at 18,000,000 and 28,350,000. Observed heads advanced from approximately 28,356,108 to 28,356,147.

| HTTPS endpoint | Head successes, median | Old state | Old transaction and receipt | WPLS Withdrawal logs over 10 / 10,000 blocks |
|---|---|---|---|---|
| [rpc.pulsechain.com](https://rpc.pulsechain.com) | 10/10, 94 ms | Passed | Both returned, including JSON-RPC batch | 14 / 9,965 |
| [pulsechain-rpc.publicnode.com](https://pulsechain-rpc.publicnode.com) | 10/10, 100.5 ms | HTTP 403, personal token required | Both null, including batch | 14 / 9,965 |
| [369.rpc.thirdweb.com](https://369.rpc.thirdweb.com) | 10/10, 272 ms | Passed | Both returned | 14 / error, 1,000-block limit |
| [builder.pulsonic.cloud/rpc](https://builder.pulsonic.cloud/rpc) | 10/10, 113 ms | Historical state unavailable | Both null | Both rejected, 100,000-block lookback |
| rpc-pulsechain.g4mm4.io and rpc.pulsechainstats.com | Each 0/2 | DNS resolution failed here, stopped after two failures | — | — |

* Old state tested `eth_getBalance` on copied WETH and WPLS, plus `eth_call` for copied DAI's `balanceOf(pair)` at 17,232,999, 17,233,000, 17,233,001, 18,000,000 and 25,000,000. Both positive providers agreed. All four served latest state. An old header alone proves little about retained state or transaction lookup.
* Use copied WETH at block 18,000,000 for the archive probe, **2972392263.410584793215145542 PLS** (raw `2972392263410584793215145542`). Use [this block 18,000,000 transaction](https://scan.pulsechain.com/tx/0xcfacebe3ad3dcd88343142381a8057099123ba5ee6b951472ef016fa7af5e2aa) for the separate pruning probe. Official and PublicNode both served the first transaction and receipt of 28,350,000.
* Log ranges begin at 18,000,000, inclusive. For **all contracts** filtered by the ERC20 Transfer topic and indexed R2 sender, official RPC returned 5 and 1,990 logs over 10 and 10,000 blocks. A 100,000-block call timed out after 7 s. PublicNode required a contract address even over ten blocks and rejected 100,000 as above its 50,000-block cap. A full-history topic scan spanning roughly 11.1 million blocks at 10,000 per request costs over 2,200 requests per address for both directions, before NFT topics, receipts or retries. That estimate applies to fixed-width scans. Section 3 tests a much cheaper address-only topic filter for sparse histories.
* Start with official RPC and PublicNode as defaults. Reuse runtime archive and pruning checks. Keep Thirdweb optional pending sustained quota and provider review, since it returned HTTP 429 on follow-up tracing/search probes. Treat archive loss as an explicit partial result. The official endpoint was the only tested one combining archive reads, old receipts, traces and Otterscan search.

## 2. Balance contracts

Checked runtime bytecode, historical code boundaries via binary search, and actual calls on official RPC and PublicNode. The first-code heights below also passed a check one block earlier. ABI names refer to `rotkehlchen/data/global.db`.

| Address | First code, runtime bytes | Observed behavior |
|---|---|---|
| Multicall3 `0xcA11bde05977b3631167028862bE2a173976CA11` | 14,353,601 · 3,808 | Inherited, byte-identical to Ethereum. `aggregate` and `tryAggregate(false,…)` succeeded with DAI, WETH and WPLS balanceOf calls. Existing MULTICALL2 ABI covers both. |
| rotki `0x54eCF3f6f61F63fdFE7c27Ee8A86e54899600C92` | 25,517,408 · 1,252 | Different runtime from Ethereum. `ether_balances` matched direct reads. Both `tokens_balance` and `token_balances` failed with -32000, `invalid opcode: MCOPY`, on both providers. Nested aggregate reverted. Only the native subcall succeeded under tryAggregate. Calls at 18,000,000 returned empty bytes. |
| Legacy `0x86F25b64e1Fe4C5162cDEeD5245575D32eC549db` | 9,665,853 · 2,270 | Inherited, byte-identical to Ethereum. BALANCE_SCAN methods `etherBalances`, `tokensBalance` and `tokenBalances` returned decoded arrays on both nodes. |
| Multicall2 `0x5BA1e12693Dc8F9c48aAD8770482f4739bEeD696` | Inherited · 2,515 | Code matched Ethereum. No dependency on this second multicall is needed. |

**Use the inherited scanner and Multicall3.** A nested `aggregate → tokensBalance(pair,[DAI,WETH,WPLS])` on official RPC returned raw DAI amounts of `7659341341888921905715197` at the fork, `195787165424817571278366` at 18,000,000 and `28876643121563726960757` at the sampled head, matching direct calls. A non-token target returned zero in the legacy array. Test malformed tokens and realistic chunk sizes before shipping.

Make scanner method names configurable with current defaults. Select the legacy names in PulseChain only. Cover native reads in `chain/evm/node_inquirer.py:405`, single and batched encode/decode in `chain/evm/tokens.py:409,466–481`, and the protocol helper in `chain/ethereum/interfaces/balances.py:304` before using it. Changing just the DB address leaves incompatible selectors. If the legacy path proves inadequate, batch direct balanceOf calls with tryAggregate, retain failed items as unknown and retry individually where useful.

## 3. Indexers and history integrity

### Provider coverage

The [Blockscout PRO configuration](https://api.blockscout.com/api/json/config) returned HTTP 200 and 107 keys in `chains`. It included 1 and 57073, excluded 369 and 146. [Chainscout](https://chains.blockscout.com/api/chains?chain_ids=369) listed 369 with `hostedBy=self`. The [provider's discovery procedure](https://www.blog.blockscout.com/multichain-tax-calculator-pro-api/) separates these lists. Keyless PRO calls to both `/369/api` and `/1/api` with `module=block&action=eth_block_number` returned the same HTTP 402 API-key/payment challenge. **369 is absent from advertised PRO coverage.** No authenticated plan was tested. Keep it out of `BLOCKSCOUT_SUPPORTED_CHAINS`.

The [Etherscan v2 list](https://api.etherscan.io/v2/chainlist) contained 55 entries and no 369. [Routescan's 369 proxy](https://api.routescan.io/v2/network/mainnet/evm/369/etherscan/api?module=proxy&action=eth_blockNumber) returned HTTP 200 with status 0 and “chain not supported”. The local Routescan adapter only allows Ethereum.

### Pulse explorer results

All calls used [api.scan.pulsechain.com/api](https://api.scan.pulsechain.com/api?module=block&action=eth_block_number) without a key. HTTP 200 alone was insufficient. Start and end are inclusive in the successful fixed-window controls.

| Probe | Result |
|---|---|
| Range spelling | Rotki's `startblock/endblock` failed to constrain results. WPLS internal rows began at 17,235,538 for a request starting at 18,000,000. A pair token query ending at 18,000,050 returned 28,355,427. Camel case also failed. **Use `start_block/end_block`** and verify every row. |
| Normal `txlist` | R2, 18,000,000–18,000,009, ascending, offset 250 returned six hashes, matching the six direct RPC transactions. All six parsed through `deserialize_evm_transaction` using ChainID.PULSECHAIN. Single block 18,000,000 returned two. The 28,350,000–28,350,009 sample returned eight. |
| Normal pagination | Two pages of two had the same four hashes as one page of four, with different within-block ordering. Six pages of one repeated `0xc4a2ced9…` on pages 1 and 2, losing `0xc559e9f4…`. A 100-block ascending request timed out at 9 s. Descending returned 51 rows in 2.74 s. A 1,000-block descending request timed out at 9 s. |
| Internal `txlistinternal` | WPLS, 18,000,000–18,000,009. Offsets 10,000, 500 and 250 each returned 264 rows on page 1 (250 inbound plus 14 outbound). At 250, pages 2 and 3 returned 202 and zero. Combined multiset matched all 466 non-root traces by hash, from, to and value across ten RPC `trace_block` calls. Page 1 contained 23 of 31 nonzero transfers. Over 100 blocks the first page had 332 rows at offset 250. |
| Internal by hash | [Parent 0x278cdfb6…](https://scan.pulsechain.com/tx/0x278cdfb6c3c43dbaeb17e405a5181fc63fc968a524ea4bf4f10f7027afe9ba1c) returned 72 rows both without pagination and with page 1, offset 2. All 72 indexes were distinct. Rows use `transactionHash`, `index`, `callType` and `isError`. The current parser accepted 264/264 first-page rows but assigned trace ID zero to every one. The DB key also contains addresses, value and gas fields, so only otherwise identical rows risk collision. |
| ERC20 `tokentx` positive | Copied pair, 28,355,282–28,355,427, descending. Pages 1 and 2 of two matched one page of four and four RPC logs, DAI and WETH in each of two parent transactions. Restricting to the first block yielded two, excluding both endpoints yielded zero. Offset 10 took 6.74 s, offset 250 timed out at 9 s. |
| ERC20 false negative | R2, 18,000,000–18,000,009, descending, offsets 10 and 250 returned HTTP 200, status 0, “No token transfers found”. RPC returned five nonzero WPLS Transfer logs **from R2** across five hashes. The single-block 18,000,000 test also returned empty despite two logs. Ascending requests timed out at 9 s. Do not equate an empty list with verified coverage. |
| Independent repeats | Descending at offset 25, the copied pair returned zero for 18,001,193–18,001,285, despite two outgoing DAI and two incoming WETH logs ([one parent](https://scan.pulsechain.com/tx/0x7463afa1104cddc7d7af4e46534c29d25c162719532808e7a4574b48622afc1d)). R2 at 28,350,000–28,350,009 returned zero against 44 outgoing and 59 incoming WPLS logs. All these amounts were positive. This also affects recent history and incoming transfers. |
| NFT and auxiliary methods | `tokennfttx`, `token1155tx` and `contract.getcontractcreation` returned HTTP 400 “Unknown action”. Pair `contract.getabi` worked. V2 WPLS address internal transactions returned 200, transactions and token transfers timed out at 12 s. Dedicated NFT discovery remains unproven. |
| Time | `block.getblocknobytime` returned an object with string `blockNumber`. At both 1683759171 and +1 second, before/after gave 17,233,000 / 001. At 1691553045 and +1 second they gave 18,000,000 / 001. “After” was strict even on an exact timestamp. At 1609459200, “before” returned Ethereum-era block 11,565,019. |
| Rate and failures | Five spaced time lookups in 2.09 s, then twelve in 1.16 s, all 17 HTTP 200/status 1, no rate or retry headers. This small burst gives no sustained quota. Seven WPLS normal requests with rotki's range spelling hit a 23 s read timeout. A longer curl request returned 502. Do not infer throttling from a timeout. |

### Why the native explorer loses transfers

The [running backend](https://api.scan.pulsechain.com/api/v2/config/backend-version) reported `v5.3.3-pulsechain`. Its [indexing status](https://api.scan.pulsechain.com/api/v2/main-page/indexing-status) reported both ratios 1 and both completion flags true. The public [PulseChain fork](https://gitlab.com/pulsechaincom/blockscout) at [bf70cd33](https://gitlab.com/pulsechaincom/blockscout/-/blob/bf70cd33/mix.exs) says 4.1.2. I could not tie a public commit to the running build. Treat the code as an explanation to test, not proof of the deployed SQL.

**The token endpoint behaves as if it paginates the entire address first, then filters the selected page by block.** At test time the copied pair's six newest transfers occurred in pairs at 28,356,864, 28,356,736 and 28,356,595, verified by RPC. Holding `start_block=end_block=28356736`, `sort=desc` and the address constant produced the following results on `account.tokentx`. Every response was HTTP 200 in 0.19–0.24 s.

| Page | Offset | Transfers returned |
|---|---|---|
| 1 | 2 | 0, repeated after the other calls |
| 2 | 2 | 2, both from `0xe2b5f5fa…` |
| 1 | 4 or 6 | 2, the same two |
| 3 | 2 | 0 |

This rules out missing indexed rows, bad block spelling and a timeout for that counterexample. To repeat after the head moves, use the second newest distinct height and match the offset to the count at the newest height. The fork's [list_token_transfers](https://gitlab.com/pulsechaincom/blockscout/-/blob/bf70cd33/apps/explorer/lib/explorer/etherscan.ex#L435-496) puts limit and offset in an ordered subquery and the block predicates on its outer join. A small or empty first page can therefore hide data on a later page. Smaller date windows cannot repair it. The [normal query](https://gitlab.com/pulsechaincom/blockscout/-/blob/bf70cd33/apps/explorer/lib/explorer/etherscan.ex#L386-408) orders only by block, consistent with unstable ties. The [internal query](https://gitlab.com/pulsechaincom/blockscout/-/blob/bf70cd33/apps/explorer/lib/explorer/etherscan.ex#L138-228) unions separately limited directions, consistent with oversized pages. The precise live cap and cause of slow queries remain unknown. No database plan or server logs were available.

* **V2** returned 50 pair transfers followed by 50 more using the returned `block_number=28332954&index=132` cursor, 100 distinct transaction/log pairs. Arbitrary historical seeks on the pair and R2 timed out at 12–18 s. The [known R2 parent](https://api.scan.pulsechain.com/api/v2/transactions/0xc559e9f4d632a889f147bab9da6f39854476b435738c12b60493b6f44ddba5d9/token-transfers) returned logs 154 and 155, including the missing WPLS transfer. The transaction, its internals and [block transactions](https://api.scan.pulsechain.com/api/v2/blocks/18000000/transactions) also worked. These help verify known hashes. They do not prove bounded discovery.
* **GraphQL** at [POST /api/v1/graphql](https://api.scan.pulsechain.com/api/v1/graphql) allowed schema introspection. `transaction(hash:…){internalTransactions(first:5){edges{node{index value}}}}` worked for the same parent. The root `tokenTransfers` returned three WPLS records using `tokenContractAddressHash`. There was no wallet token-transfer connection on Address or wallet argument on that root. R2's first three address transactions timed out at 13 s. `/graphql` returned 404 and `/api/graphql` returned 400. Neither interface supplies an independent fallback for the full import.

### Otterscan compared with blocks, receipts and traces

[Official RPC](https://rpc.pulsechain.com) reported Erigon 2.4.1 and `ots_getApiLevel=8`. I selected transactions **before** running address searches, from `eth_getBlockByNumber(block,true)`, `eth_getBlockReceipts` and `trace_block` at 18,000,000–007 and 28,356,500–507. All 1,284 transaction hashes matched the receipt sets. Receipt and trace block hashes matched the headers. PublicNode and Thirdweb independently matched all 289 receipts at 18,000,000, 28,356,500, 28,356,504 and 28,356,507 on transaction and block hashes, status and ordered log address/data/topics/index. Neither supplied the recent `trace_transaction` control. Trace ground truth is independent of the search method but shares the official node.

EOA here means no code at the sampled height. No identities were inferred. For each address and expected parent in block N I looked for its exact hash using `ots_searchTransactionsBefore(address,N+1,3)` and `ots_searchTransactionsAfter(address,N-1,3)`. The first 33 completed address/parent probes covered 30 distinct EOAs. Categories overlap and one parent can involve many EOAs. A further recent delegated-call probe returned invalid JSON and is excluded, never scored as an empty result.

| Address role and independent evidence | Older / recent cases | Before hits | After hits |
|---|---:|---:|---:|
| Direct PLS sender, positive value, no input, no logs, root only | 2 / 2 | 4/4 | 4/4 |
| Direct PLS recipient, same transfers | 2 / 2 | 4/4 | 4/4 |
| Internal PLS recipient outside root endpoints, positive CALL, successful ancestry | 2 / 2 | 4/4 | 4/4 |
| Sender of failed transaction, receipt status 0 | 2 / 2 | 4/4 | 4/4 |
| Sender of successful contract call with logs | 2 / 2 | 4/4 | 4/4 |
| PulseX V1/V2 router caller with Swap log | 2 / 2 | 4/4 | 4/4 |
| Direct ERC20 transfer sender | 0 / 2 | 2/2 | 2/2 |
| Direct transfer recipient in calldata and log, absent from call tree | 0 / 1 | 0/1 | 0/1 |
| Positive ERC20 Transfer recipient absent from call tree and top-level input | 2 / 2 | 0/4 | 0/4 |
| Nested transferFrom owner who sent the parent | 1 / 0 | 1/1 | 1/1 |
| Nested transferFrom owner outside the call tree | 1 / 0 | 0/1 | 0/1 |

* [Direct token transfer](https://scan.pulsechain.com/tx/0x8a696dae06c4c0cc30f55edc52fc5b605daa92805b292fa3f53f39e82fb655c6) found only the sender. [Mixed distribution](https://scan.pulsechain.com/tx/0xbb322e88ded388e070b9830d31028fe7fd3185d290091d6b94c06cdb337c2d1c) found two internal PLS recipients and missed two log-only recipients in the same transaction. [Older log-only example](https://scan.pulsechain.com/tx/0x00cd23719de5231edcd5b9ab574d1c6463986e9c6da943b66b81e911d199a108) and [delegated owner](https://scan.pulsechain.com/tx/0x7c0a0f3db94f4d0184fc8fa82264b000f0b5982434e644604485863efa89cda6) show this also affects historical queries.
* **Separate top-level transferFrom test.** Selected a candidate from [FusionScan's method filter](https://scan.pulsefusion.io/api/v2/transactions?method=0x23b872dd). [Block 28,338,800](https://scan.pulsechain.com/tx/0x32eec0b7521f30c2dbe7f07a26ff378f5fe98f9130400b0ff7c3ea6a8af01f05) had three distinct code-free participants. RPC verified the selector, a single root trace, successful receipt and matching token, owner, recipient and positive amount. Both directions found the spender. Both missed the owner and recipient. FusionScan's token query found both token participants and correctly omitted the spender.
* **Busy block pagination.** WPLS was the stress control. In 18,000,000–009, call endpoints in `trace_block` identified 119 distinct parents. Six Before pages and six After pages at size 5 each found 119/119, no duplicates or extras. Largest pages were 47 and 51. Start at upper+1 or lower−1, then pass the minimum or maximum returned block unchanged as the next exclusive cursor. Keep the whole boundary block. Size 100 returned −32000, maximum 25. Reject nonadvancing cursors, repeated hashes or inconsistent transaction/receipt pairs. A short page alone does not establish completion.
* **False terminal flag.** `ots_searchTransactionsBefore(R2,17417420,9)` returned nine parents down to 17,417,322 and **lastPage=true**. Continuing at 17,417,322 returned two more. RPC receipts confirmed a [successful call to R2](https://scan.pulsechain.com/tx/0x126288c00c1a5a821cb9808cbf0dd8b2bf59c06c04260e8070cd65f261401917) at 17,416,217 and [router creation](https://scan.pulsechain.com/tx/0x24ec3d14b663d5a4fd8c160448b813e6a8057532621646606fd0598a63fb0adc) at 17,413,388. Size 10 also said last page and missed creation. The [block prefetch loop](https://gitlab.com/pulsechaincom/erigon-pulse/-/blob/master/turbo/jsonrpc/otterscan_api.go#L437-477) computes whether more blocks remain before the caller stops consuming whole blocks at the transaction limit. This explains the observation when several hits share a block. Never rely on this flag alone. A separate continuation probe past the oldest result for each of the three completed benchmark accounts returned zero rows. Those three audit calls are outside the timed runs.
* **Interpretation.** The [search implementation](https://gitlab.com/pulsechaincom/erigon-pulse/-/blob/master/turbo/jsonrpc/otterscan_api.go) and [touch tracer](https://gitlab.com/pulsechaincom/erigon-pulse/-/blob/master/turbo/jsonrpc/otterscan_trace_touch.go) explain the sample. Call endpoints can match even when execution fails. An address inside data or a log does not qualify by itself. A hit supplies a parent and receipt, not a balance change. A receipt cannot reveal a parent that was never discovered. Recheck paging and receipt semantics on each client version.

**Do not turn Otterscan operations directly into accounting entries.** In two status-1 transactions at 28,356,504 I compared non-root value CALLs against `trace_block`, checked errors on the frame and every ancestor and repeated with `trace_transaction` (55 and 450 frames). The [operations tracer](https://gitlab.com/pulsechaincom/erigon-pulse/-/blob/master/turbo/jsonrpc/otterscan_trace_operations.go) records entry without a success flag or path.

| Parent | OTS operations | Committed calls | Reverted calls included by OTS | FusionScan by hash, success / error |
|---|---:|---:|---:|---:|
| [0x7222be01…](https://scan.pulsechain.com/tx/0x7222be01a542d28d5d123b079dfcf2f2f5b49d5aeccaa671df417e91de553fda) | 26 | 2 | 24 | 2 / 24 |
| [0xce2f26fd…](https://scan.pulsechain.com/tx/0xce2f26fd4226ad1eaf5963ac2cf0684e5c81f240ecbbf02eda37df3395ecb531) | 11 | 10 | 1 | 10 / 1 |

A successful receipt does not fix those 25 false positives. Use a provider that preserves failure information or full traces with ancestor checks. Exclude root duplication and delegated value echoes. Explicitly handle creation, destruction and repeated equal-value transfers before promising full native history.

### Alternative indexers and application evidence

**[FusionScan](https://scan.pulsefusion.io/developers) is the one credible alternative found.** Its [backend](https://scan.pulsefusion.io/api/v2/config/backend-version) identifies as `explorer-ng/0.2`, with a different version, pagination and results from PulseScan. This demonstrates a different API implementation. Operator and upstream node independence were not verified. All tests used anonymous HTTPS. Its [plans page](https://scan.pulsefusion.io/developers/plans) describes a shared per-IP budget. No guaranteed free throughput was established.

| Live FusionScan test | Result |
|---|---|
| [/api account.txlist](https://scan.pulsefusion.io/api?module=account&action=txlist&address=0x165C3410fC91EF562C50559f7d2289fEbed552d9&startblock=18000000&endblock=18000009&page=1&offset=8&sort=asc) | Use **startblock/endblock**. R2 matched 6/6 direct hashes. Snake case on the pair leaked rows beginning at 10,060,850. `block.getblocknobytime` before 1691553045 returned string "18000000". `block.eth_block_number` returned a JSON-RPC envelope. |
| WPLS address internals, same ten blocks | 31 rows matched the complete nonzero trace multiset by parent, sender, recipient and value. Zero-value traces were absent. Filtering the two reverted-parent controls by `isError` gave exact committed multisets. A by-hash request with offset 2 still returned 26 rows. Test large parent limits separately. |
| R2 tokens, old and recent windows used above | All five and all 103 WPLS Transfer logs were present. The API also mapped five Deposits in the old window and 44 Deposits plus 59 Withdrawals in the recent one to token movements. All 10 and 206 hash/log-index pairs matched those three RPC topics. Both copied-pair windows returned four records each. Use results for parent discovery and decode the real receipt once. |
| Pagination | Ascending normal, internal and token calls at offsets 2, 5 and 3 took 4, 7 and 4 requests through the final short or empty page. Multisets equalled the single-page controls of 6, 31 and 10. |
| EOA spot checks | Single-block queries found both tested log-only parents, the direct recipient, the absent delegated owner, both internal recipients tested, both sampled router callers and two failed parents with error flags. |
| NFT controls | RPC-selected recipient queries found ERC721 at 18,000,002 (`0xfa904085706b…`), ERC1155 Single at 18,000,039 (`0xf69fc74c9417…`) and Batch at 28,347,396 (`0xc1642daded1f…`). Each returned one matching parent. This tests discovery, not every item in every batch. |
| Coverage | [Indexing status](https://scan.pulsefusion.io/api/v2/main-page/indexing-status) reported complete blocks, internal ratio 0.2694 and unfinished indexing. V2 WPLS internals said `complete:false`, contiguous through 7,638,088, yet served recent rows. An unbounded classic query explicitly reported indexed intervals 1–7,638,088 and 9,781,469–28,356,879. **The latter covers the entire benchmark**, so the gap predates the fork. V2 advanced filters separately signalled scan budget and partial internal history with an empty list. Do not equate any global flag with per-range coverage. |

| Other candidate | Verification and consequence |
|---|---|
| Independent Blockscout deployments | [Chainscout](https://chains.blockscout.com/api/chains?chain_ids=369) identified the self-hosted chain. `scan.pulsechain.box/api/v2/blocks/18000000` returned 530, its api subdomain failed resolution. [Lightbeam](https://www.lightbeam.xyz/) served its UI but both the same V2 block path and classic block action returned 404. No second working stock Blockscout API was established. |
| [Envio HyperSync networks](https://docs.envio.dev/docs/HyperSync/hypersync-supported-networks) | Found 82 numeric HyperSync hosts, none for 369. [Ethereum control](https://1.hypersync.xyz/height) returned 200, height 26,672,809. `369.hypersync.xyz/height` and `pulsechain.hypersync.xyz/height` failed to connect. No usable chain endpoint demonstrated. |
| [GoldRush](https://goldrush.dev/chains/) | No PulseChain listing found. The Covalent v1 chains and chains/status calls plus both [369](https://api.covalenthq.com/v1/369/block_v2/latest/) and [Ethereum](https://api.covalenthq.com/v1/1/block_v2/latest/) block probes returned 401. Authentication precedes chain verification. Private coverage remains unknown. |
| [PulseScanner](https://api.pulsescanner.io/api?module=block&action=eth_block_number) | Public site challenged the client with 403. The API returned HTTP 200/status 0, missing or invalid key, for head and all three classic account actions. No authenticated result or free allowance verified. |
| [Valve](https://explore.valve.city/) and [VFAT](https://scan.vf.at/chain/369) | With chainid 369 and the ten-block 18M window, Valve returned 100 R2 rows beginning at 28,356,929, rejected address token history and did not implement internal history. VFAT returned invalid account module for all three classic calls. This only tests the public compatibility routes. |
| Other PulseChain services | [Giga](https://scan.gigatheminter.com/) gave 429 on block probes. [Morbius](https://scan.morbius.io/) returned 402 deployment disabled. [369 Scanner](https://www.369scanner.com/about) returned 404 for /api and describes browser RPC plus holder lists from PulseScan and FusionScan. Its [daily data](https://www.369scanner.com/data) covers aggregates. |

[Koinly](https://koinly.io/integrations/pulsechain/) and [Coinpanda](https://coinpanda.io/integrations/pulsechain/) advertise wallet import and CSV. Neither linked guide identifies a reproducible upstream or guarantees complete internal transfers. [pBank](https://pbank.info/) credits Blockscout API. These are implementation clues only. No account was created and no address was submitted to a portfolio or tax service.

### Full-range retrieval benchmarks

Fixed inclusive range **17,233,001–28,356,800**, 11,123,800 heights. Single runs from this environment with fresh local state, serial requests per account, public services that may cache, and elapsed wall time including pacing and failed attempts. Account selection and independent checks are outside the timers. Accounts were drawn from public block activity, code-free at the fixed tip and stratified using the change in nonce since the fork. Nonce measures outgoing activity only. The sample covers different workloads and cannot establish how common each is. The medium and high examples have repetitive contract activity and little token exposure. They include 169 and 2 failed direct transactions respectively.

Reproduce without a wallet list by reading these zero-based positions from full blocks. Low is the sender at 18,000,002 index 6, medium the recipient at 28,356,501 index 42 and high the sender at 28,356,501 index 10. The two stress samples come from 28,356,500 index 6, respectively the call recipient at trace path `[16,0,0,13]` and the recipient at block log index 51. All probes used public chain records only.

**Path A · official RPC alone.** Walk Before from tip+1 with page size 25, retry an invalid response at 12 and then 5, clip inherited rows and retain paired receipts. Stop at the fork or terminal page, with a 60-request safety limit. Query all contracts via three `eth_getLogs` filters, placing the 32-byte padded address at topic position 1, 2 or 3 with preceding nulls. Locally require Transfer at positions 1/2 or TransferSingle/Batch at 2/3. Union by hash, then fetch the missing parents and receipts in batches of ten. For a cost test only, request `ots_getInternalOperations` in batches of ten for successful transactions with input or gas used other than 21,000. Cap at 400 operations calls. Wait 160 ms per HTTP request plus 320 ms per operations batch. These timings **do not** certify correct internal transfers.

| EOA, outgoing count | OTS parents + additional log parents | Discovery including receipts, HTTP / RPC methods / seconds | With operations, HTTP / methods / seconds | Result |
|---|---:|---:|---:|---|
| Low, 8 | 11 + 1 | 6 / 6 / 3.07 | 7 / 12 / 4.58 | 6/6 operations calls, 0 search failures |
| Medium, 272 | 276 + 0 | 26 / 26 / 39.49 | 34 / 105 / 68.82 | 79/79, 8 invalid search responses recovered |
| High, 747 | 749 + 0 | 48 / 48 / 74.78 | 88 / 448 / 160.88 | 400/741, stopped at cap, 10 invalid searches recovered |
| Internal-heavy, 42 | 390 so far | 45 / 45 / 76.14 | — | 21 failures, stalled at 25,187,804 before reaching any of the known 42 sends |

The three terminal searches recovered all outgoing nonces 0–7, 0–271 and 0–746. That check says nothing about missing incoming transactions. Fixed-size searches without retries had already returned empty HTTP 200 bodies on page 2 for the token-heavy EOA and page 4 for high. The official node rejected `trace_filter` with −32601. A correct trace-based pass would have to replace the defective operations step. Its full cost was not measured.

The three topic scans took just three requests per terminal account, yielding 8, 66 and 741 **raw topic matches** respectively, mostly unrelated events. This improves substantially on the 10,000-block estimate for sparse accounts in section 1. The low account's one additional parent alone contained 1,000 logs. For the direct token-recipient control a one-million-block query found the hash in 3.54 s, while the full span exceeded a 7 s timeout. The token-heavy sample produced malformed JSON after 10.09 s on the first topic. Wide queries are provider-specific and data-dependent. Narrowing ranges cannot bound the number of receipts needed for thousands of matches.

**Path B · FusionScan discovery plus official RPC receipts.** This is a separate timed retrieval. Query `account` actions txlist, txlistinternal, tokentx, tokennfttx and token1155tx ascending from page 1. Use offset 100 for internals and 1,000 otherwise, with 250 ms spacing. Combine the parent hashes, reuse normal transaction fields, fetch any other parents by hash and fetch **all** receipts in batches of ten, with about one second of intentional pacing between batches. Count every explorer GET and every RPC POST as one HTTP request. The method count includes one operation per GET and every member of each RPC batch.

| EOA | Normal / internal / ERC20 rows | Distinct parents | Discovery GETs / seconds | Total HTTP / methods | Total seconds | Response bytes |
|---|---:|---:|---:|---:|---:|---:|
| Low | 11 / 0 / 3 | 12 | 5 / 3.90 | 8 / 18 | 5.48 | 699,204 |
| Medium | 275 / 63 / 0 | 276 | 5 / 5.74 | 34 / 282 | 37.03 | 1,835,872 |
| High | 749 / 733 / 0 | 749 | 12 / 53.50 | 87 / 761 | 137.12 | 13,229,596 |

* All three reached terminal pages with zero NFT rows, no HTTP failures in this run and identical parent sets to Path A. Every direct parent matched on sender, recipient, value, nonce and input. All **1,037** receipt comparisons matched on transaction and block hashes, status, gas used and ordered logs. Medium's 63 internal movements and the 395 high-account movements in the first 400 operations checks agreed as multisets. That is corroboration only, given the revert controls. These were full address imports through receipt retrieval. They exclude application writes, decoding, pricing, opening balances and any additional full-parent trace lookups a decoder needs.
* **Failure case.** At offset 1,000, both high and token-heavy internal queries returned HTTP 200/status 0 with a query timeout. Retrying at 100 recovered all 733 rows for high in eight calls. For token-heavy, 94 outgoing transactions corresponded to 97 normal rows and 9,186 distinct ERC20 hash/log-index pairs across ten pages, representing 8,949 token parents. Five-action discovery at 1,000 took 14 requests and 103.31 s including the failed internal query. At 100 it obtained 800 internal rows before timing out on page 9, another 74.14 s. The union already contained **9,763 distinct parents**. Stopped incomplete before hydration. Even with ten receipts per POST that requires at least 977 additional POSTs for receipts alone under this scheme, an estimate, not a timed completion.
* **Limits of validation.** The two paths agreeing on three wallets is useful evidence of feasibility. Neither proves there is no shared omission. Full enumeration of eleven million blocks was deliberately avoided. The independent small-window controls, failed runs, source limitations and one-provider dependence prevent a production completeness claim.

### Architecture and release decision after standalone tests

**The standalone experiments did not establish reliable automatic history.** The keyless FusionScan path made small and medium imports practical and completed one high-count case. It is the strongest candidate for a future integration. The stressed case failed both the standalone request budget and retrieval test. The later rotki trials in sections 9–10 revisit those failures. The RPC-only route needs one unusually capable node, incomplete searches can look empty, and correct internal tracing is expensive. Do not build a parallel indexing service, a cascading chain of fallbacks or a bespoke Otterscan implementation to get around this.

1. **If coverage improves, reuse the existing EVM indexer boundary.** Start with a chain-scoped FusionScan adapter on `externalapis/etherscan_like.py`, preserving shared HTTP, rate limiting, indexer statistics, DB batches and decoder paths. Make only proven differences explicit, including range dialect, method-specific limits, error envelopes and coverage. Extract shared configuration if another chain passes the same tests. A generic Otterscan indexer would need coupled parent, receipt, log and trace discovery across otherwise separate actions. Its observed semantics do not justify adding it.
2. **Fail a range on missing evidence.** Keep independent normal, internal, ERC20, ERC721 and ERC1155 progress. Require a supported block interval and stable end hash, detect duplicates, malformed responses, stalled cursors, partial flags, timeouts and range leakage. Retry transient errors within a budget. Classify genuinely unavailable periods as `IndexerRangeNotCovered`. Surface incomplete status instead of writing coverage or silently skipping a bad row. `chain/evm/node_inquirer.py:2821–2835` primes only the first item for fallback. Later failures must propagate. `chain/evm/transactions.py:671` clamps recent coverage to indexer timestamps but assumes older ranges are covered. Validate older windows before reaching it. Verify the provider's own block/timestamp read and bypass unsupported proxy methods.
3. **Preserve execution semantics.** The current deserializer parsed all 6 normal and 31 internal FusionScan fixtures, but `serialization/deserialize.py:696` converts path strings such as `3_0` to integer 30, indistinguishable from path `30`. No collision was observed in that fixture. Preserve the trace path or establish a stable lossless mapping consistent across address and parent queries. Check `isError` before parsing and require trustworthy ancestor semantics. Never treat a wallet slice as all internals for that parent. Audit replacement in `chain/evm/transactions.py:910–970,1205–1258` and the `TX_INTERNALS_QUERIED` guard at 1785–1831. A failure must leave known-good rows intact.
4. **Minimize disclosure and upkeep.** Keep PulseChain explicit. Disclose the one selected indexer and its purpose before using it. Use configured RPCs for receipts by hash. No background broadcasting to every candidate, automatic cross-service comparison of user addresses, API key forwarding or silent paid fallback. Keep independent comparisons on public fixtures in tests. No provider met the bar for a default history backend.
5. **Reopen only with evidence.** Require documented or machine-readable post-fork coverage, stable anonymous capacity, reproducible recovery of both failed accounts within a chosen cost budget, large-parent and dense single-block controls, trace-path and revert fidelity, and repeated cross-day reconciliation. If those conditions cannot be met, ship balances only and keep transaction history unavailable.

## 4. Ethereum fork and safe account detection

The [execution client configuration](https://gitlab.com/pulsechaincom/go-pulse/-/blob/master/params/pulse.go) names block 17,233,000 as PrimordialPulse. The [fork implementation](https://gitlab.com/pulsechaincom/go-pulse/-/blob/master/pulse/pulse.go) applies sacrifice credits and replaces the deposit contract. I compared execution headers with Ethereum PublicNode and balances with Ethereum dRPC.

| Height | UTC on PulseChain | Evidence |
|---|---|---|
| 17,232,999 | 2023-05-10 22:36:11 | Last shared block, 160 transactions, same state root and hash `0xe5667f9cafb115b1dcfc36b0b569a5601f01dfa000698140a1298ef4f87e2e37`. Its first transaction fetched from Pulse RPC reports chain 1. |
| **17,233,000** | **2023-05-10 22:52:51, Unix 1683759171** | First divergent block, 0 transactions, hash `0x9c8280d1182c2648af6390d8ea4a00d5f4bb8d44bf39161cd8983ea5a5fb9fd0`. Ethereum's sibling at 22:36:23 had 137 transactions and hash beginning `0x6be1534a`. Both point at the shared parent. |
| 17,233,001 | 2023-05-11 06:23:15 | Child of the Pulse fork block, zero transactions, same post-fork state root. Earliest height to search for ordinary user transactions. |

Copied WETH's native balance was `3544659712418078442330158` base units on Ethereum at the shared parent and on PulseChain at both parent and fork. This sample carried over 1 ETH to 1 PLS in units, with completely different valuations. The pair's DAI balance also matched exactly. WETH, the pair and Multicall3 had nonce 1 before, at and long after the fork. In contrast, the Ethereum deposit contract `0x00000000219ab540356cBB839Cbe05303d7705Fa` went from 6,358 code bytes and a positive balance to no code and zero on PulseChain at the fork. **A blanket copy of Ethereum holdings would miss state exceptions and credits.**

* **Enforce a common cutoff.** Use 1683759171 as the economic start and end-of-block 17,233,000 as opening state. Skip wholly earlier requests, clamp ordinary activity to 17,233,001 onward and validate returned heights. Apply this to direct block ranges, time ranges, manual hash imports, parent retrieval, spam checks, redecode and account discovery. Never synthesize a transaction for the empty fork block. WETH's pre-fork 17,232,990–17,232,999 window actually returned 19 normal and 421 internal rows on page 1. Chain-scoped DB keys alone would still duplicate Ethereum economics.
* **Start manual-only.** Allow explicit PulseChain tracking even for untouched balances. Exclude it from default cross-chain discovery, all-EVM submission and retries until a single chain-specific activity predicate is available. The shared path is `chain/aggregator.py` via `check_chains_and_add_accounts → _check_single_chain_activity → node_inquirer.has_activity`. Filter before fan-out to avoid unnecessary address disclosure. Preserve this guard for explicitly selected detection chains. A positive balance, nonzero nonce, copied Safe/code, opening allocation, incoming dust or spam must never suffice. Later require a verified outgoing post-fork transaction for an EOA, or demonstrated post-fork execution for a smart account. Leave incoming-only accounts available manually. Missing provider evidence is unknown and retryable.
* **Separate holdings from accounting.** Current RPC totals already include inheritance. Never add an opening amount to those totals again. For historical reconstruction use a one-time, reproducible post-state balance per tracked account and asset at the fork, including tokens since sold. Candidate sources include seeded tokens, post-fork activity, user additions and optionally locally known Ethereum holdings as hints only. Verify each on chain 369 with archive reads. No exhaustive enumeration of untouched copied tokens was demonstrated.
* **Keep provenance and cost distinct.** A balance seed belongs in the historical balance calculation, independent of income or trade events. Key it by chain, account, asset and fork block, invalidate affected buckets on correction, handle removal/re-add and re-sync idempotently. Reconcile opening + post-fork deltas against a later archive balance. Separate credits from copied quantities where provable. Flag unknown basis and missing valuations for review and allow manual corrections. Avoid globally granting PLS lots on ETH acquisitions. `accounting/cost_basis/prefork.py` handles specific older forks and cannot model these account-specific quantities. Do not silently import ETH basis, fabricate a launch USD price or assume a tax classification.

## 5. PLS, token prices and identity

Tested [CoinGecko IDs and platforms](https://api.coingecko.com/api/v3/coins/list?include_platform=true), [simple USD quotes](https://api.coingecko.com/api/v3/simple/price?ids=pulsechain,pulsex,wrapped-pulse-wpls,dai-on-pulsechain,usd-coin-pulsechain&vs_currencies=usd&precision=full), [DefiLlama current](https://coins.llama.fi/prices/current/coingecko:pulsechain,coingecko:wrapped-pulse-wpls,coingecko:pulsex), [historical](https://coins.llama.fi/prices/historical/1704067200/coingecko:pulsechain,coingecko:wrapped-pulse-wpls,coingecko:pulsex) and [first observations](https://coins.llama.fi/prices/first/coingecko:pulsechain,coingecko:pulsex). Historical columns are nearest quotes returned for UTC Jan 1 at 00:00, not exact trade prices. USD values rounded. A dash means no returned quote or no verified platform mapping.

| Asset and proposed CoinGecko ID | CoinGecko current | Llama current | Llama 2024 | Llama 2026 |
|---|---:|---:|---:|---:|
| PLS · `pulsechain` | 0.00000379653 | — | 0.00006222 | 0.0000128412 |
| WPLS · `wrapped-pulse-wpls` | 0.00000512853 | 0.00000512858 | 0.00006146 | 0.0000129208 |
| PLSX · `pulsex` | 0.00000353661 | 0.00000353499 | 0.00001645 | 0.0000106858 |
| Copied DAI · `dai-on-pulsechain` | 0.00150725 | 0.00150761 | — | 0.00136353 |
| Copied USDC · contract only | — | 0.000660396 | — | 0.000697953 |
| Copied WETH · contract only | — | 0.00000510259 | — | 0.0000129113 |
| Bridged USDC · `usd-coin-pulsechain` | 0.999695 | 0.999687 | 0.998344 | 0.996822 |

* Llama omitted current PLS for both `coingecko:pulsechain` and the chain zero address. Native CoinGecko pricing is therefore important. The sampled WPLS quote was about 35% above PLS. Keep distinct sources and investigate venue freshness before using wrapped parity. Neither fork time nor May 15, 2023 gave Llama PLS. First PLS observation was May 18 at 22:55:45 UTC (1684450545), WPLS and PLSX at 1684485683. CoinGecko's public PLS history returned USD 0.00000447517 on Dec 1, 2026 and HTTP 401/error 10012 for Jan 1, 2024.
* `externalapis/defillama.py:_get_asset_id` prefers a configured CoinGecko ID. Otherwise ERC20s resolve as `pulsechain:<checksummed address>` via the existing chain name. Both forms were tested where mapped. Keep the existing confidence check. Neither generic Uniswap pricing nor new infrastructure is needed for the initial list.
* The [Kraken pair list](https://api.kraken.com/0/public/AssetPairs) contained no PLS market, public Coinbase PLS-USD candles returned 404, and CryptoCompare current and historical calls required a key (401). No authenticated coverage claimed. Rotki's Alchemy, Moralis, Birdeye and Uniswap token paths lack 369 mappings. Guard Alchemy's native symbol path against ticker collisions. Kraken and Coinbase use explicit location mappings. CryptoCompare should stay unmapped pending verification.
* The packaged DB already has an Arbitrum PlutusDAO token with symbol PLS. Create or verify a distinct native identifier `PLS` before updating assets. Use `eip155:369/erc20:<address>` for each token. Keep copied, bridged and Ethereum tokens separate, even when symbol, decimals, address and code match. The two USDCs both reported six decimals. Llama priced Ethereum USDC at 0.999894 and Ethereum DAI at 1.000196 in the same request. Treating copied USDC as Ethereum USDC would inflate that holding about 1,514 times.
* `inquirer.py:_maybe_replace_asset` and batch preprocessing normalize to collection main assets. `history/price.py` also follows underlying assets and collections. Audit `multiasset_mappings`, `underlying_tokens_list`, exchange mappings, protocol tags and existing custom tokens before shipping. Never bulk-clone Ethereum metadata or price caches. Regression-test current and historical queries side by side, including no quote, mixed portfolios and manual prices.

## 6. Decoder reuse and PulseX

Use generic EVM gas, native and token transfers and receipt decoding first. Add 369 to `CHAINS_WITHOUT_NATIVE_ETH` so automatic WETH setup cannot use Ethereum's wrapper. Follow Sonic's `modules/ws/decoder.py` with `WethDecoderBase` configured for PLS and WPLS. The WPLS contract first appeared at 17,235,538. A [deposit receipt](https://scan.pulsechain.com/tx/0xea7932a7934b0b5da8c944db01910b458868281db444053a43b9ca5e504c6c94) showed Deposit then Transfer, while a [withdrawal receipt](https://scan.pulsechain.com/tx/0x79c4697f9b820766b3b03ef4bcd4fff704f975c646eb4cbc504c2205b15d80c3) showed Transfer then Withdrawal. Both transfers had nonzero endpoints. Verify direct wraps and router-mediated transfers separately, avoiding duplicate legs. Copied WETH is a separate contract.

For PulseX, checked [published addresses](https://hexikani.github.io/pulsechain-docs/pulsex.html) with router `factory()`, `WPLS()`, factory `getPair`, pair `factory/token0/token1/symbol/getReserves`, and logs. Both routers reverted on `WETH()`. Both pairs identified PLSX then WPLS and reported PLP. CREATE2 recomputation using each factory's `INIT_CODE_PAIR_HASH()` matched both pairs.

| Version | Router | Factory | PLSX/WPLS pair |
|---|---|---|---|
| V1 | `0x98bf93ebf5c380C0e6Ae8e192A7e2AE08edAcc02` | `0x1715a3E4A142d8b698131108995174F37aEBA10D` | `0x1b45b9148791d3a104184Cd5DFE5CE57193a3ee9` |
| V2 | R2 above | `0x29eA7545DEf87022BAdc76323F373EA1e707C523` | `0x149B2C629e652f2E89E11cd57e5d4D77ee166f9F` |

* Blocks 20,000,000–20,000,999 contained 444 V1 and 262 V2 standard V2 Swap logs. [V1 example](https://scan.pulsechain.com/tx/0xc3c21c21e89f5f29c123d174bca28cfd5fc6475033599eff3ccbb5eee2ef24ea) targeted a different router with selector `0x5ae401dc`. [V2 example](https://scan.pulsechain.com/tx/0x877c2e9714f9e225d0998316be2f8cffe4720c632fd48f21226fe65a2d884944) called R2 with `0x7ff36ab5`. The V1 and V2 init hashes were `0x59fffffddd756cba9095128e53f3291a6ba38b21e3df744936e7289326555d62` and `0x5dff1ac2d132f5ac2841294c6e9fc0ebafae8d447fac7996ef21c21112f411f1`, respectively. Verify pool identity by factory and pair, since router-only matching misses aggregated swaps and shared topics admit unrelated pools.
* Standard V2 Mint/Burn searches returned zero for both pools in 18,000,000–18,049,999. Both explorer ABIs and live logs confirmed an extra indexed `senderOrigin`. In the first 10,000 blocks of that range, `Mint(address,uint256,uint256,address)` gave 79/7 logs and `Burn(address,uint256,uint256,address,address)` gave 129/14 for V1/V2. [V2 mint](https://scan.pulsechain.com/tx/0xb7606daee9615797afe733438905603f72033fd9c668eb3130a9ee75d58e184d) and [V2 burn](https://scan.pulsechain.com/tx/0xeb46f6ea4b78d8fa9c629d02776eba78aeb6974310fc43e35a52d23c445d6361) are fixtures.
* Factor reusable matching out of `chain/evm/decoding/uniswap/v2/{decoder,utils}.py`. The current class hardcodes Uniswap counterparty and init hash. Helpers assume ETH/WETH and call `exclude_amms.pop(counterparty)`. Parameterize those assumptions, use PulseX topics and counterparties, and cache validated pool identity. Do not enable all inherited Ethereum protocol decoders. Defer LP pricing, farms, incentives and bridge matching to their own verified integrations.

## 7. Implementation map for the current tree

Python paths below are relative to `rotkehlchen/`. “Review” means existing logic may already suffice and should be tested before editing.

| Area | Files and changes |
|---|---|
| Identity | `types.py:234,284` already defines ChainID.PULSECHAIN and label. Add SupportedBlockchain.PULSECHAIN, display name, image, explicit PLS native ID, supported chain IDs, EVM and non-Bitcoin literals and blockchain-to-chain mapping. Enable both transaction-specific literals only when ready. Review `api/rest.py:get_supported_chains`, `api/services/{transactions,history}.py` and schema filters. No new chain-specific REST endpoint needed. |
| Manager and balances | New `chain/pulsechain/` package modeled on Sonic with constants, node_inquirer, manager, tokens, transactions, accountant, decoding/decoder and modules including package initializers. Wire `rotkehlchen.py`, `chain/{accounts,balances,aggregator}.py`, empty protocol balance tuple, `chain/evm/contracts.py` ABI typing, scanner methods above. Add `A_PLS`, `A_WPLS` to `constants/assets.py`, native 18-decimal and wrapped mappings in `assets/utils.py`, and `chain/evm/decoding/weth/constants.py`. No Ink L2 fee list. |
| History | Only if the history gates pass, add `externalapis/fusionscan.py`, `chain/evm/{node_inquirer,types,transactions}.py`, `externalapis/utils.py` earliest timestamp, `db/evmtx.py` genesis handling and import guard. Add a dedicated EvmIndexer, chain-only default, available-indexer entry and matching `db/constants.py:InternalTxSource` value. Review `db/settings.py`, `api/v1/{fields,schemas}.py`, `indexer_stats.py`, no-indexer notifications, parser normalization and re-decode overrides. Preserve existing defaults elsewhere. |
| Locations and export | `locations/{constants,chains}.py`, `data/locations.json` under “evm chains”, `accounting/export/explorers.py`. Today's tree uses the location catalog, superseding the PRs' fixed character rows. Fresh DBs seed via `db/dbhandler.py`. The current `db/upgrades/v53_v54.py` seeds the same catalog. Its docstring targets 1.45 and the latest changelog release here is 1.44.3. Add upgrade assertions, handle existing development DBs with missing built-ins and recheck release status before implementation. No automatic schema bump for chain data. |
| Assets and RPC distribution | Packaged `data/global.db` (schema 19, assets 42) had zero 369 token, contract and default-node rows and no native PLS identifier. Coordinate the versioned assets update, seed native and curated token rows in assets/common_asset_details/evm_tokens, add the two contract_data rows with existing ABI names and verified heights, and update default_rpc_nodes plus `data/nodes.json`. Check `chain/evm/{contracts,nodes}.py` packaged fallback and fresh DB path. Existing installations need the versioned node list consumed by `db/updates.py:update_rpc_nodes` and asset updates, preserving custom nodes. Test offline startup, reset and upgrade. |
| Accounting | Review `tasks/historical_balances.py`, `balances/historical.py`, `db/history_events.py`, `accounting/{constants,cost_basis/prefork}.py`, `history/price.py` and `inquirer.py`. If opening quantities require new storage, design and migrate it separately with `db/schema.py`, settings and upgrade tests. |
| Colibri | `colibri/src/types.rs` already converts Pulsechain, 369 and pulsechain. Extend `colibri/src/blockchain/types.rs` SupportedBlockchain, uppercase serialization, native ID PLS, chain lookup and tests. Verify asset lookup and chain-scoped caching. |
| Frontend | `frontend/common/src/blockchain/index.ts`, then under `frontend/app/src/modules/` update `assets/asset-urls.ts`, `core/common/use-supported-chains.ts` early integration and capability checks, account choices and history availability. The all-evm-chains fixture already has 369. Add self-hosted icons under `frontend/app/public/assets/images/protocols/`, locale text and regenerate `frontend/app/backend-strings.generated.js`. [Explorer transaction route](https://scan.pulsechain.com/tx/0xcfacebe3ad3dcd88343142381a8057099123ba5ee6b951472ef016fa7af5e2aa) returned HTML 200. Verify transaction, token, address and block navigation in the browser. |
| Indexer UI | Update `settings/types/{evm-indexer,prioritized-list-id}.ts`, `settings/evm/evm-indexer-utils.ts`, `shell/components/PrioritizedListEntry.vue`, `history/events/components/{redecode-indexer-order.ts,RedecodeConfirmationDialog.vue}` and co-located specs. Show only supported options for PulseChain. Do not offer a PRO key as a remedy for Pulse explorer failure. |
| Tests and docs | Extend `tests/fixtures/{blockchain,rotkehlchen}.py`, `tests/utils/{blockchain,ethereum,pulsechain}.py`, `tests/api/blockchain/test_evm.py`, types, aggregator, locations, upgrade, data update, global DB consistency, historical balances and decoder suites. Add adapter tests for every failure above. Frontend specs include `get-token-chain`, `use-supported-chains`, `use-history-transaction-accounts`, settings and redecode. Update `docs/changelog.rst` and API, WebSocket and developer changelogs as contracts change. |

## 8. Suggested rollout and acceptance tests

1. **Hold automatic history.** The current candidates failed the release tests in section 3. If provider behavior changes, compare a candidate adapter with fixed RPC windows and a logarithmic spread of wider windows, from fork through recent activity. Measure requests, elapsed time, duplicates, missed parents and nonzero internal transfers. Include sparse, dense, same-block, empty, failed, rate-limited and lagged responses. Require exact agreement or an explicit incomplete result. Repeat across days before assigning default node weights.
2. **Ship a narrow opt-in balance integration if the UI can express it.** Reuse the supported-EVM versus transaction-capable distinction, as for Avalanche. Audit assumptions that every other EVM chain supports history. Test explicit add/remove, relogin, unknown prices, untouched inherited state, scanner failure and no cross-chain additions. If capability gating becomes invasive, keep the integration internal until step 3 is feasible.
3. **Enable generic history and accounting together after reconciliation.** Test fork ±1, pre-fork hash rejection, range retry without gaps, duplicate traces, transfers, gas and wraps. Prove opening quantities are applied once, survive rebuild and do not duplicate ETH or seed other accounts. Exercise no archive and missing quotes. Keep automatic discovery disabled until its own negative controls pass.
4. **Add PulseX independently.** First swaps on verified pairs, then liquidity, and only later positions, pricing and bridges. Require direct, routed and unrelated-pool controls. Use the project's VCR process with developer-recorded public fixtures and offline replay. These investigation probes did not create cassettes.

### Reproduce the key discrepancy

From the repository root with the backend dependencies installed, this read-only sample compares the explorer result against the outbound RPC Transfer filter. It also prints page lengths and nonzero counts for the internal test. Results can change as the public index is repaired.

```bash
uv run python - <<'PY'
import requests
from eth_utils import keccak

router = '0x165C3410fC91EF562C50559f7d2289fEbed552d9'
wrapped = '0xA1077a294dDE1B09bB078844df40758a5D0f9a27'
lo, hi = 18000000, 18000009
for action, address, sort, pages in [
    ('tokentx', router, 'desc', (1,)),
    ('txlistinternal', wrapped, 'asc', (1, 2, 3)),
    ('txlist', router, 'asc', (1,)),
]:
    for page in pages:
        response = requests.get('https://api.scan.pulsechain.com/api', params=dict(
            module='account', action=action, address=address, sort=sort,
            start_block=lo, end_block=hi, page=page, offset=250,
        ), timeout=45)
        response.raise_for_status()
        payload = response.json()
        rows = payload['result']
        assert isinstance(rows, list) and payload['status'] in ('0', '1')
        assert all(lo <= int(row['blockNumber']) <= hi for row in rows)
        print(action, page, payload['message'], len(rows), sum(int(r['value']) > 0 for r in rows))

response = requests.post('https://rpc.pulsechain.com', json=dict(
    jsonrpc='2.0', id=1, method='eth_getLogs', params=[dict(
        fromBlock=hex(lo), toBlock=hex(hi), topics=[
            '0x' + keccak(text='Transfer(address,address,uint256)').hex(),
            '0x' + router[2:].lower().zfill(64),
        ],
    )],
), timeout=45)
response.raise_for_status()
logs = response.json()['result']
print('RPC WPLS transfers from R2', sum(
    log['address'].lower() == wrapped.lower() and int(log['data'], 16) > 0 for log in logs
))
PY
```

## 9. Bounded FusionScan prototype

**20 December 2026 UTC · branch `prototype/pulsechain-fusionscan` · base `3fb09b99aa`**

**Initial run.** Keep the adapter experimental. Both previously failing stress accounts reached the end of internal and ERC20 discovery using rotki’s range splitter. Both exceeded the first 300-method safety ceiling during database synchronization. For smaller imports the existing architecture worked, including recovery from a deliberate interruption. The current evidence supports bounded, explicitly requested use in development. It does not justify automatic history, a paid dependency or a separate indexing service.

### What ran

* The prototype calls [FusionScan’s classic API](https://scan.pulsefusion.io/api) and [PulseChain public RPC](https://rpc.pulsechain.com). It uses the two public stress fixtures from section 3, with nonce deltas 94 (`token`) and 42 (`internal`). No user accounts, API credentials or existing profile are accepted. All phase times exclude fixture derivation, database creation and final digest generation.
* `FusionScan(EtherscanLikeApi)` shares HTTP handling, throttling, ascending block pagination, deserialization and transaction grouping. A small opt-in hook in `rotkehlchen/externalapis/etherscan_like.py` exposes raw pages before filtering, raises on corrupt entries and keeps each block together at batch boundaries. Existing indexers keep their prior handling by default.
* The runner uses `EvmTransactions.single_address_query_transactions()`, the normal, internal, ERC20, ERC721 and ERC1155 range paths, `_query_range_in_splittable_chunks()`, `DBQueryRanges`, Web3 transaction and receipt batches and `get_receipts_for_transactions_missing_them()`. It queries actual rows in a disposable SQLCipher database. Each phase rebuilds the inquirer with fresh caches and retains the same DB until the command exits.
* The harness substitutes a history-only inquirer with a single indexer and a single Web3 provider, including for Ethereum. It calls rotki’s batch implementations directly to prevent unbounded per-hash fallback. PulseChain uses real chain ID 369 with temporary process-local mappings for range names and location and the legacy internal source tag in this temporary database. Those mappings and the harness are unsuitable for application registration. No asset, manager, schema, UI, decoder or accounting changes. The adapter explicitly disables activity checks.
* **Measurement.** GET counts include time and header lookups, retries and rejected responses. POST counts are actual RPC batches. RPC counts are individual JSON-RPC methods inside those POSTs. Timing includes pacing, failures and database writes. Per synchronization phase the harness allows 50 GETs and 300 RPC methods by default, waits 250 ms per POST and limits FusionScan to two requests per second with burst two. These are experimental safety limits. The discovery-only command measures each action separately with zero RPC calls after fixture selection. Results are observations from this environment, with possible upstream caching.
* **Success** requires the rotki query to succeed, all five stored time intervals to cover the requested window exactly and one receipt per persisted parent. An individual normal range can finish while receipts are missing. That independent worklist is retried and the runner reports the overall sync incomplete. An incomplete final phase exits nonzero. Resumption is tested within the same invocation, since the disposable DB is removed at exit.

### Timeout classification and pagination

Both full-range `txlistinternal` requests at offset 1,000 returned HTTP 200 with the following body fields. The spelling is significant.

```json
{"status":"0","message":"NOTOK","result":"Query Timeout occured. Please select a smaller result dataset"}
```

With the same offset, ending at height 22,830,876 succeeded for both accounts, returning 596 rows in 9.14 s and 320 in 5.09 s respectively. The full range at offset 100 returned the first 100 rows in 1.59 s and 2.24 s. Ending at 20,036,838 gave valid empty results. This identifies a useful signal to **try a smaller query**. It cannot identify the server’s cause or guarantee a successful split.

Only that exact JSON error on the five account actions receives the new `RequestTooLargeError` mapping. The shared HTTP 414 mapping and bounded 429 backoff still apply. The adapter allows four matching timeouts per inquirer, then raises a recoverable error. The existing splitter stops at 3,600 seconds. A connection timeout, unknown error, missing result, explicit incomplete coverage or malformed page cannot become an empty success. The only recognized empty account envelope is status `0`, message `No transactions found`, result `[]`.

The splitter tried the older half first. Converting both bounds using `closest=before` yielded inclusive block intervals 17,233,001–22,830,876 and 22,830,876–28,356,800. Internal pages after the timeout used offset 100. Other actions used 1,000. The inherited cursor restarts at the last height of a full page. The adapter defers every row at that height until it reappears, checks the boundary identities, and rejects a saturated single block, a stalled cursor, missing continuation, oversized page or more than 24 pages per chunk. A full single block fails explicitly even if the exact row count might equal the limit. No second pagination engine was added.

### Full-range stress results

Discovery from 17,233,001 through 28,356,800, excluding transaction and receipt retrieval, returned the same counts on two runs. This isolates the two expensive lists. Each internal count excludes rows marked failed. Each ERC20 count is the number of unique parents. The union excludes any further parents unique to the other three actions.

| Public fixture | Accepted internals | Internal GETs | Seconds, first / repeat | ERC20 parents | ERC20 GETs | Seconds, first / repeat | Union |
|---|---:|---:|---:|---:|---:|---:|---:|
| Token-heavy | 1,214 | 21 | 43.01 / 41.31 | 8,949 | 10 | 29.11 / 17.40 | 10,128 |
| Internal-heavy | 987 | 18 | 35.47 / 34.34 | 2,185 | 3 | 8.14 / 4.82 | 3,168 |

The internal GET totals include four time conversions and the rejected large request. Token discovery reused the timestamp cache. In the first pass there were zero repeated accepted internal keys or token parents across batches. All 8,949 token hashes matched the earlier standalone set from 9,186 log rows. The new internal set contained all 645 successful entries in the earlier 800-row prefix. The other 155 were marked failed. This checks consistency with prior responses. It cannot detect a transaction consistently omitted by the indexer.

**Database synchronization on the same full span** gave the following results. Numbers in the database column are cumulative parents / internals / receipts. Costs are per attempt. A retry of an incomplete range is distinct from an incremental sync following a successful import.

| Fixture and phase | GET + POST | RPC methods | Seconds | Database | Last saved internal Unix second | Outcome |
|---|---:|---:|---:|---:|---:|---|
| Token-heavy, cold | 10 + 30 | 300 | 31.80 | 197 / 100 / 100 | 1728459795 | Budget reached |
| Token-heavy, resume | 9 + 30 | 297 | 30.68 | 296 / 199 / 199 | 1729814705 | Budget reached |
| Internal-heavy, cold | 10 + 30 | 299 | 36.02 | 143 / 100 / 100 | 1732654165 | Budget reached |
| Internal-heavy, resume | 9 + 30 | 297 | 31.43 | 242 / 199 / 199 | 1736756065 | Budget reached |

The next batch would exceed the method limit in each case. Both retained the normal and empty ERC721 range, advanced internal progress, left ERC20 uncompleted and deferred ERC1155. No success was reported. Receipt work remained pending. These were **deliberate cost stops**. The first runs did not measure time to completion. Section 10 reports the follow-up. The full database runs preceded the last defensive checks on boundary replay, timestamps and duplicate paths. The repeat discovery and the matched incremental case below used the final checks.

For a cold import retaining all discovered parents, receipts alone would require at least 10,128 and 3,168 RPC methods. Even packing them at the standard 25-receipt backfill size would take 406 and 127 POSTs respectively. This is a calculation, not measured completion time. Fetching missing transaction bodies, timestamps and smaller batches adds cost. Spam filtering may reduce work and also changes what is imported. The 300-method cap was too low even for receipts alone.

### Supported-chain comparison and incremental sync

The control used the existing `Routescan` implementation on Ethereum, [Ethereum PublicNode](https://ethereum-rpc.publicnode.com) and the same synchronization harness. `eth41` is the public sender at block 24,000,000, transaction index 41. The historical code query returned HTTP 403, so sender status is known and delegation status is unverified. The control was chosen for similar resulting database size. Ethereum starts at 23,940,000, PulseChain at the fork child. Both increments add **300 blocks and one new parent**.

| Chain and phase | End block | GET + POST | RPC methods | Seconds | Database | Outcome |
|---|---:|---:|---:|---:|---:|---|
| PulseChain, cold | 21,423,968 | 7 + 14 | 107 | 9.13 | 51 / 7 / 51 | Complete |
| Ethereum, cold | 23,999,700 | 6 + 9 | 78 | 3.13 | 44 / 18 / 44 | TransactionNotFound |
| Ethereum, retry | 23,999,700 | 5 + 2 | 2 | 1.53 | 45 / 18 / 45 | Complete |
| PulseChain, increment | 21,424,268 | 7 + 2 | 2 | 4.04 | 52 / 7 / 52 | Complete |
| Ethereum, increment | 24,000,000 | 7 + 2 | 2 | 1.24 | 46 / 19 / 46 | Complete |
| PulseChain, unchanged | 21,424,268 | 1 + 0 | 0 | 0.23 | 52 / 7 / 52 | Complete |
| Ethereum, unchanged | 24,000,000 | 1 + 0 | 0 | 0.09 | 46 / 19 / 46 | Complete |

* **Requests and latency.** To first completion, PulseChain used 21 HTTP requests versus Ethereum’s 22 including retry. The matched increment took nine on each. PulseChain was materially slower in these runs, 9.13 versus 4.66 seconds to first completion and 4.04 versus 1.24 seconds on the increment. It also used 107 versus 80 RPC methods to first completion. The PulseChain initial response bodies totaled 4,200,145 bytes versus 474,459 on Ethereum. Only two PulseChain parents appeared in the normal list versus 41 Ethereum parents. The different mix of token-only discovery, receipt sizes, rate limits and public-node behavior limits generalization.
* **Reliability.** Ethereum needed a retry in this comparison. The busier Ethereum sender at index 123 also returned `TransactionNotFound` twice on token retrieval. The first attempt took 24.05 s, 6 GETs, 18 POSTs and 221 methods, leaving 1,044 / 25 / 137. A retry took 10.07 s, 3 GETs, 13 POSTs and 293 methods, leaving 1,044 / 25 / 412 and exhausting the receipt budget. This is a stress control with a different mix, including 1,032 normal rows. No general reliability ranking follows from these samples or from the single-provider harness.
* **Implementation cost.** The range engine, storage and batch algorithms were sufficient on both chains. PulseChain needs provider-specific result validation, fork exclusion, internal path handling and a pagination guard. Those are additional maintenance burdens. There is no evidence here of a need for a second synchronization engine.

Two short windows near the fixed tip also exercised the recent-range header check via FusionScan’s proxy. Both started at 28,346,800, ended initially at 28,356,499 and then extended to 28,356,800. Both completed and a repeat left the database unchanged.

| Phase | Token-heavy database | GET + POST / methods / seconds | Internal-heavy database | GET + POST / methods / seconds |
|---|---|---|---|---|
| Cold window | 8 / 1 / 8 | 8 + 5 / 17 / 5.92 | 1 / 0 / 1 | 8 + 2 / 2 / 4.30 |
| Increment | 10 / 1 / 10 | 8 + 2 / 4 / 4.32 | 3 / 1 / 3 | 8 + 5 / 5 / 5.92 |
| Unchanged | 10 / 1 / 10 | 2 + 0 / 0 / 0.40 | 3 / 1 / 3 | 2 + 0 / 0 / 0.50 |

### Recovery and integrity checks

| Check | Evidence and limits |
|---|---|
| Failed ranges remain open | A mocked second half timed out at the split floor after a successful empty first half. No whole range was saved. The next attempt succeeded. Unknown errors, malformed hashes, pre-fork data and explicit partial coverage also left the database range unset. Live budget stops left internal prefixes and outstanding work. |
| Batch progress | A batch threshold of three fell inside the second of three public blocks. The strict iterator returned batches of four and one, keeping that height intact. An injected failure after the first complete block persisted only that block. Retry included its boundary and found all five parents. |
| Fork | The adapter skips a wholly earlier range and clamps a crossing query to height 17,233,001. It rejects returned rows below the requested floor and checks RPC parent heights. The fork block is empty. Manual imports and alternative application entry points are outside the prototype. |
| Reverts | For the 14 internal rows in the historical recovery window, separate `trace_transaction` calls matched path, sender, recipient and value. Examining the frame and every ancestor identified ten committed and four reverted calls, matching all 14 status flags. The stored count was ten. The adapter uses `isError` and rejects ambiguous success records. The benchmark does not pay for a trace call per parent. |
| Duplicates | Ten token log projections yielded five parent hashes, including replay of a boundary block. The receipt retains distinct logs. Identical internal rows collapse, two equal-value calls at different paths survive, and ambiguous integer path collisions fail the page. These are offline controls with public examples and deliberate perturbations. |
| Pagination | Repeating the previous page, dropping a deferred boundary row or returning an empty continuation failed in two calls. The page and request caps limit further loops. Correct-looking short pages and unreported omissions remain a trust assumption. |
| Resume | A forced network budget error, a fresh inquirer using the same DB, an uninterrupted import and a real incremental import converged as detailed below. This tests query interruption, without exercising OS termination or disk failure. |

The historical `token` fixture through 21,431,986 supplied the recovery test. The incremental path started at the fork child and ended its first phase at 21,424,268.

| Path | GET + POST | RPC methods | Seconds | Database | Outcome |
|---|---:|---:|---:|---|---|
| Clean import to final height | 7 + 18 | 158 | 11.05 | 75 / 10 / 75 | Complete |
| Initial shorter import | 7 + 14 | 109 | 9.15 | 52 / 7 / 52 | Complete |
| Advance by 23 parents | 7 + 9 | 49 | 6.56 | 75 / 10 / 75 | Complete |
| Force 60-method ceiling on clean DB | 6 + 6 | 60 | 5.00 | 22 / 10 / 20 | ERC20 prefix through 1726318855, outstanding receipts |
| Resume to same target | 5 + 13 | 108 | 6.74 | 75 / 10 / 75 | Complete |
| Repeat resumed target | 1 + 0 | 0 | 0.25 | 75 / 10 / 75 | Unchanged |

The clean, incremental, resumed and repeated imports had identical SHA-256 digest `b0c694e9d09a1a11bc0207909f6724dd48ad239e90f71555f81d90ccf721f362`. The runner streams the three queries in hex hash order, sorts the Python row representations within each parent, and hashes them in order. The digest covers transaction hashes, heights and receipt statuses, internal IDs, participants, values and gas fields, and receipt logs with indices, addresses, data and topics. It excludes generated database identifiers, other transaction fields and application accounting. A matching digest checks consistency across routes. It cannot certify completeness against undiscovered history.

### Separate finding on trace IDs

`rotkehlchen/serialization/deserialize.py:696` parses the trace ID with `int(data.get('traceId', '0') or 0)`. Python accepts underscores in decimal strings. The observed path `1_0_0_10` and a controlled alternative `10010` both produce 10010. Missing and empty paths become zero. Some longer paths can exceed the SQLite signed integer range.

I passed that pair through the existing Routescan, Etherscan and Blockscout account deserializers using offline responses. All three produced `[10010, 10010]`. The shared code therefore has the same exposure whenever it receives this path format. All 800 FusionScan rows in the old stress prefix had underscores. None of the 101 Ethereum Routescan rows sampled across seven public signers did. No live collision was demonstrated on an existing integration. The Etherscan and Blockscout controls test the parser only.

`rotkehlchen/db/schema.py` keys internal rows by parent, integer trace ID, sender, recipient, value, gas and gas used. `rotkehlchen/db/evmtx.py` uses `INSERT OR IGNORE`. Colliding paths alone do not prove row loss. If the remaining key fields also coincide, a distinct transfer can disappear. **No shared trace conversion or schema fix is included.** The adapter rejects ambiguous paths within a complete parent page and out-of-range integers. It cannot recover original paths from the stored integer. Resolve path representation, migration and consistency between address and full-parent queries separately before shipping.

### Diff, maintenance and decision gates

The six Python files below are relative to the branch base. The investigation document is counted separately.

| File | Added | Removed | Purpose |
|---|---:|---:|---|
| `rotkehlchen/externalapis/etherscan_like.py` | 35 | 31 | Shared page iterator, opt-in strict parsing and batch progress |
| `tools/pulsechain/__init__.py` | 0 | 0 | Package marker |
| `tools/pulsechain/fusionscan.py` | 224 | 0 | Unregistered adapter |
| `tools/pulsechain/benchmark.py` | 423 | 0 | Disposable DB, public fixtures, metering and comparison |
| `rotkehlchen/tests/unit/test_fusionscan_prototype.py` | 234 | 0 | Offline regression controls |
| `tools/pulsechain/verify.py` | 113 | 0 | Public archive, scanner, trace and search controls |
| **Total** | **1,029** | **31** | **35 shared additions, 224 experimental adapter lines, 536 benchmark and verification lines, 234 unit test lines** |

1. Keep the provider-specific code small and isolated. Regression-test timeout spelling, empty and partial envelopes, offsets, inclusive block boundaries, revert flags and head lag whenever the explorer changes. Recheck with the public fixtures after changes to rotki batching, source attribution or range handling. The disposable harness uses private methods and process-local mappings that would be replaced by normal chain wiring in a production proposal.
2. Before considering a release, require a separate trace identity decision, credible evidence of full-range coverage and a sustainable request budget for representative large imports. The service can return an apparently valid short or empty page. No test here rules out that failure or proves that a current header implies a current address index. Never mark an explicitly failed query successful to improve completion rates.
3. **No production go-ahead.** Small bounded syncs are technically viable with no extra infrastructure or subscription. Affordable, complete unattended history across varied accounts and provider conditions remains unproven. No new provider, automatic detection, infrastructure, PulseX or other protocol work is proposed for this phase.

### Reproduction and validation

Run each command from the repository root in an isolated process. Only the named public fixtures are used. The live commands contact public services. Repeated end times reuse the temporary DB. A suffix such as `/60` sets the method cap for just that phase. Stress commands can exit with the reported incomplete result. Header checks for ranges close to the test date may age out, changing request counts.

```bash
uv run python -m tools.pulsechain.benchmark discover-token 1683786195 1797783685
uv run python -m tools.pulsechain.benchmark discover-internal 1683786195 1797783685
uv run python -m tools.pulsechain.benchmark token 1683786195 1797783685 1797783685
uv run python -m tools.pulsechain.benchmark internal 1683786195 1797783685 1797783685
uv run python -m tools.pulsechain.benchmark token 1683786195 1726450995 1726454115 1726454115
uv run python -m tools.pulsechain.benchmark eth41 1764855107 1765580735 1765580735 1765584371 1765584371
uv run python -m tools.pulsechain.benchmark eth123 1683786195 1765584371 1765584371
uv run python -m tools.pulsechain.benchmark token 1797680385 1797780535 1797783685 1797783685
uv run python -m tools.pulsechain.benchmark internal 1797680385 1797780535 1797783685 1797783685
uv run python -m tools.pulsechain.benchmark token 1683786195 1726533305
uv run python -m tools.pulsechain.benchmark token 1683786195 1726454115 1726533305 1726533305
uv run python -m tools.pulsechain.benchmark token 1683786195 1726533305/60 1726533305 1726533305
```

### Replaying the tests

The original 133-test run used `-m 'not vcr'` because the separate cassette repository was absent. The final run included all 12 recordings and three new negative cases. **148 passed, 0 failed, 0 skipped, 0 deselected**, with five expected fixture warnings about temporarily enabling indexers on Gnosis and Optimism. This includes 18 offline prototype cases. The recordings cover existing chains. They do not constitute a FusionScan recording. No new cassettes were recorded. `uv run make lint` passed.

Start with rotki’s Linux backend prerequisites, SQLCipher development libraries, uv, free-threaded Python 3.14 and Bash. The GitHub CLI and Git are used here only to retrieve the existing recordings. Run in a fresh checkout. For an existing cassette checkout set `CASSETTES_DIR` to its root and omit the clone. Leave `RECORD_CASSETTES` unset.

```bash
uv sync --python 3.14t --group lint
export CASSETTES_DIR="$PWD/.venv/test-caching"
gh repo clone rotki/test-caching "$CASSETTES_DIR" -- --filter=blob:none --no-checkout
git -C "$CASSETTES_DIR" sparse-checkout set cassettes/unit/test_evm_transactions cassettes/external_apis/{test_etherscan,test_blockscout,test_routescan}
git -C "$CASSETTES_DIR" checkout --detach dd8fa4642c6a3ce6e5dfe18fea3ec6a7dd9ad42f
CI=1 CASSETTES_DIR="$PWD/.venv/test-caching" uv run pytest -q rotkehlchen/tests/unit/test_fusionscan_prototype.py rotkehlchen/tests/unit/test_evm_transactions.py rotkehlchen/tests/external_apis/test_{etherscan,blockscout,routescan}.py
uv run make lint
```

For just the new offline controls without a cassette checkout use `CI=1 CASSETTES_DIR="$PWD/.venv/test-caching" uv run pytest -q rotkehlchen/tests/unit/test_fusionscan_prototype.py`. For independent live checks run `uv run python -m tools.pulsechain.verify` with assertions enabled. It reads public state, compares a direct DAI balance with nested scanner calls, checks 14 internals against their entire trace ancestry and probes both Otterscan directions on a log-only recipient. At test time the historical balance was 195787165424817571278366 base units. Latest Multicall3 success flags were true for the legacy scanner and false for the current one. Four calls reverted and both searches missed the parent. One separate live attempt ended on an expired RPC TLS certificate. A new verified connection succeeded. Keep certificate verification enabled.

## 10. Extended sync results

**The original stop was local. Both initial imports finished with a realistic allowance.** FusionScan’s timeout response was real and recoverable. The earlier “RPC budget” error was generated by `meter()` before sending a batch that would cross the investigation cap. It was neither a quota measured on the server nor a limit in rotki. The 300-method runs stopped at 297 or 299 in some cases because the remaining allowance could not fit the next entire batch. All the previous checkpoints are listed in section 9.

### Execution

For 10,128 discovered parents three RPC methods per parent would be about 30,384 methods, before overlap and caching. For this trial both fixtures were allowed **36,000 methods per long phase**, 50 indexer GETs and a time limit checked before each request at 1,800 seconds. This is a conservative test allowance, not a suggested production quota. The CLI enables a process-local batch threshold of 25 for method limits above 300, matching rotki’s existing `RECEIPTS_QUERY_BATCH_SIZE`. The usual threshold is ten. The production constants and splitting algorithm are unchanged. Paging and block grouping still precede transaction batching. Each command runs one address serially. The two commands overlapped in wall time against the same services. The measurements include the 250 ms delay on each POST and exclude fixture setup and the final diagnostic digest. Bytes are the sum of response body sizes as returned by requests after decoding HTTP content encodings.

```bash
uv run python -u -m tools.pulsechain.benchmark internal 1683786195 1797783685/36000 1797783685/36000 1797793995 1797793995
uv run python -u -m tools.pulsechain.benchmark token 1683786195 1797783685/36000 1797783685/36000 1797793995 1797793995
```

The first target covers heights 17,233,001–28,356,800. The second invocation of that target within the same process would resume any outstanding work. Both completed on their first attempt, so the second phase tested a no-op. The third phase advances to 28,357,800. It uses the original 300-method limit and the default grouping. A fourth phase repeats that target. The two exact end timestamps were confirmed against RPC. The latest stored DB range for each action ended at 1797783685 after import and 1797793995 after the increment. All eight phase checks returned true.

| Fixture and phase | GET + POST | RPC methods | Seconds | Parents / internals / receipts | Response bytes |
|---|---:|---:|---:|---:|---:|
| Token-heavy initial | 36 + 869 | 21,479 | 504.36 | 10,153 / 1,214 / 10,153 | 530,697,600 |
| Same end | 2 + 0 | 0 | 0.51 | 10,153 / 1,214 / 10,153 | 22,986 |
| Advance 1,000 blocks | 8 + 2 | 2 | 4.49 | 10,154 / 1,214 / 10,154 | 113,368 |
| Repeat increment | 2 + 0 | 0 | 0.38 | 10,154 / 1,214 / 10,154 | 5,994 |
| Internal-heavy initial | 26 + 297 | 7,330 | 188.66 | 3,176 / 987 / 3,176 | 148,081,070 |
| Same end | 2 + 0 | 0 | 0.54 | 3,176 / 987 / 3,176 | 22,986 |
| Advance 1,000 blocks | 8 + 0 | 0 | 3.89 | 3,176 / 987 / 3,176 | 6,349 |
| Repeat increment | 2 + 0 | 0 | 0.39 | 3,176 / 987 / 3,176 | 5,994 |

* **Retries and limitations.** Each cold import encountered the exact internal timeout once. The existing splitter retried as two smaller ranges and the adapter reduced the internal offset. The first attempts are included in 17 and 14 internal GETs respectively. There were zero HTTP failures, zero 429 backoffs, zero RPC retries and zero whole-phase retries during these measurements. The instrumentation counts HTTP calls at the requests session boundary. It does not instrument TCP. The availability observations in section 9 are separate.
* **Method accounting.** The token-heavy initial sync used 10,128 transaction lookups, 10,153 receipt lookups and 1,198 RPC headers. Internal-heavy used 3,168, 3,176 and 986. Two additional header reads per cold import were explorer GETs. The inquirer populates the timestamp cache from token pages. Existing parent and receipt rows prevent duplicate work. Receipt-only backfill covers normal parents that never required a separate transaction lookup.
* **Progress.** The digest remained constant at an unchanged end. Token-heavy moved from `77c440dc265593327ef9aa20793a0234d60656dc8bf2cbf8b9f2797b5703da42` to `a4db7f8e450690e80df7b1dfde4d99b76dcf89b8aff31810a6e076c890942a15`. Internal-heavy stayed at `28a794c246240b8e70bb27f8f1abc72b994798c292bd13d491acd40bcb66fe24`. Internal counts matched the earlier discovery-only results. The historical 60-method interruption experiment in section 9 separately tests retry on an incomplete database.
* **Independent increment check.** The classic token query and RPC agreed on one unique transaction/log pair for the token-heavy account ([parent](https://scan.pulsechain.com/tx/0x6b850eac2935b348de8ade214980aa3289f37afc8077fa6b50486bace265f232)) and zero for internal-heavy. This control only checks standard ERC20 Transfer events. It excludes other transaction types and nonstandard token behavior.
* **Reproduction caveat.** During the long runs the reporting code used one counter name for both explorer and RPC headers. The totals above separate them using the request log. The committed code prefixes RPC subcounts and adds stricter rejection of malformed hashes, contradictory internal types and partial responses. The long imports were not repeated after these defensive changes. The 75-parent comparison, live controls and offline suite were rerun. Future head checks, upstream data, provider latency, retry counts and memory use can change. If a phase fails, inspect the printed cause, ranges and receipt counts. Repeat its end within the invocation to use saved progress. After exit rerun the command from a cold DB. There is no persistent profile.

To repeat the last token comparison after backend setup run the following in the repository root.

```bash
uv run python - <<'PY'
import requests
from eth_utils import keccak
from tools.pulsechain.benchmark import fixture
from tools.pulsechain.verify import rpc
with requests.Session() as session:
    for label in ('token', 'internal'):
        a = fixture(label)
        rows = session.get('https://scan.pulsefusion.io/api', params=dict(
            module='account', action='tokentx', address=a, startblock=28356800,
            endblock=28357800, sort='asc', page=1, offset=1000,
        ), timeout=25).json()['result']
        topic = '0x' + a[2:].lower().zfill(64)
        logs = [entry for args in ([topic], [None, topic]) for entry in rpc(
            session, 'eth_getLogs', dict(
                fromBlock=hex(28356800), toBlock=hex(28357800),
                topics=['0x' + keccak(text='Transfer(address,address,uint256)').hex(), *args],
            ),
        ) if len(entry['topics']) == 3]
        assert isinstance(rows, list)
        print(label, len(rows), len(logs), {l['transactionHash'] for l in logs})
        assert {(r['hash'], int(r['logIndex'])) for r in rows} == {
            (l['transactionHash'], int(l['logIndex'], 16)) for l in logs
        }
PY
```

### Decision after extended runs

Bounded complete processing of the returned history is technically feasible on both stress fixtures. Initial cost scales with distinct parents even with free discovery. The two runs consumed 905 and 323 HTTP requests, respectively, and about 531 MB and 148 MB of decoded payload. These figures support efficient incremental polling after a successful import but do not establish an affordable default for many accounts or a reliable free quota. No rotki service, mandatory subscription or extra provider was needed. Avoid a parallel scanner.

Keep the adapter unregistered until the address index is independently reconciled over more windows and days, trace identities are lossless and progress remains safe under lag, partial responses and cancellation. A valid-looking empty or truncated page can still hide data. If a gap is reproducible and cannot be signaled to the caller, abandon automatic history for this path. Consider explicit balance-only tracking independently.
