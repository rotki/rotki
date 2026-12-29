# Arbitrum USDCx reference cases for #14034

The [fixture](../rotkehlchen/tests/data/superfluid_arbitrum.json) contains 28 end-of-block
observations for four accounts across three independent windows. Arbitrum One supplied the
headers, indexed logs and redemption receipts. Blast and Nodies returned identical
historical contract state. State amounts and rates are decimal strings in raw units. Receipt logs
retain hex data. USDCx uses 18 decimals and USDC uses 6.
Timestamps are Unix seconds. Each log retains its transaction hash and block-wide log index.

## What to compare

Seed each window once from its first point. Replay the remaining logs in order. Check the
result even at points without logs. The [offline test](../rotkehlchen/tests/unit/decoders/test_superfluid_archive.py)
pins the accounts and block sequence separately from the captured data. It runs rotki's
flow decoder and compares a test-only inventory calculation against 30 account balances
after initialization. Four intermediate observations have no associated transactions.
The [production replay](../rotkehlchen/tests/unit/accounting/test_superfluid.py)
feeds decoded events and indexed logs to both engines. It checks each account's
quantity and remaining basis incrementally, then compares restored and clean replays.
It uses fixed unit prices to isolate accounting from historical price availability.

- **Both endpoints** covers a [500-second stream](https://arbiscan.io/tx/0xb0a06c89d0352da273d504270d045fb87892818ce40890d221bbdb042efc9419).
  The recipient has 0.004133333333333168 USDCx at block 408604632 and 0.008333333333333
  at closure. The later 0.1 transfer is separate. The sender starts with 4 and burns 2 after
  closure. The final combined inventory is 2.
- **Rate changes and overlap** includes two outgoing rate changes, transfers in the same
  transactions, a 24 USDCx spend and an [incoming stream](https://arbiscan.io/tx/0x3d3b070113da326b23e9edf582a1788dfca1fd46268ece6b9c248407d8c6f52e)
  while the outgoing stream remains open. The final net rate is +0.000009512937595130
  USDCx/s. Keep the two streams separate for accounting.
- **Stream to unwrap** starts with 5,736.699771689496539978 USDCx. The account receives
  65,355.783557363000823807 streamed units across a [rate change](https://arbiscan.io/tx/0x745df0ef82af0aeeb312e27567ce275129caa8d8708a1f8d9c24c8f9aa8c5ded)
  and burns 71,092 across seven transactions. The [final unwrap](https://arbiscan.io/tx/0x278bc21cacaeb8cfaec41ce4f870017f3b3065933e36719e775c028dbfbf97b2)
  exchanges 5,994 USDCx for 5,994 USDC and leaves 0.483329052497363785 USDCx.
  Block 370000000 is a mid-stream restart point. Omitting the change at block 396415845
  should fail the rate comparison there, before the next balance comparison.

The archive supplies `getFlow` per pair, `getNetFlow` per account and
`realtimeBalanceOfNow` per account. These windows have zero owed deposits. Compare
inventory to available balance plus the locked deposit. Treating the deposit as a spend
would overstate outgoing payments.

For all eight unwraps the fixture includes the USDCx burn, USDC payment and
`TokenDowngraded` log. The test replays these logs in a synthetic transaction with zero
fees and checks for a matched `RETURN_WRAPPED` and `REDEEM_WRAPPED` pair with the
expected owner and amount. Only the burn reduces USDCx inventory. Opening cost,
taxable income and recognition dates cannot be inferred from these balances.

For another protocol such as Sablier, reuse the block, timestamp, transaction identity
and independent observations. Keep the protocol's own state and log interpretation
separate. Track claimable amounts separately from wallet inventory when a withdrawal
is required. A continuous wallet credit is specific to these Superfluid cases.

## How rotki accounts for these streams

Ordinary transaction, internal transfer and ERC20 transfer indexes can miss a
`FlowUpdated` emitted when someone else starts a stream. For accounts with decoded
Superfluid activity, transaction sync queries the CFA contract by indexed sender and
receiver. Either decoded endpoint can trigger discovery, including the receiver after
the sender is removed. Sync imports transactions and receipts for normal decoding.
A wallet whose only activity is an otherwise invisible incoming flow needs a known
transaction, such as a manually imported start or a decoded unwrap, before the next
sync can backfill it.

The user database caches raw changes and the last scanned block and timestamp by chain
and account. A failed filter or receipt import keeps the previous limit. Replay matches
each decoded change against this index in log order. A deleted, ignored, customized or
inconsistent update stops accrual at that point. A later verified absolute rate can
start a new interval. Purging transactions also clears the corresponding coverage.

A verified rate credits or debits wallet inventory continuously. The engines share
sparse, calculated history rows at changes of rate and other activity in the same asset.
This allows all wallets in a shared cost pool to spend what has accrued so far.
A balance query between rows adds the exact elapsed fraction, including at approvals.
Relative charts subtract accrual through the opening timestamp even when a rate changes
at that instant. The last verified block can temporarily close an open interval for
inventory purposes. Advancing that limit replaces this provisional row and does not
create an income date.

External receipts follow the receive/reward rule, taxable by default, at each economic
settlement. Reporting cutoffs alone do not realize income. External payments follow
spend rules. Transfers between tracked wallets and matched redemptions carry acquisition
dates and basis forward. When a cycle of tracked wallets streams the same token, only
the rate in excess of the common circulating rate moves lots over the shared interval.
At a fixed price of 3, eight streamed units give 24 of income.
With two ordinary units acquired at 1, the ten redeemed units carry 26 of basis. A sale
at 5 realizes a further 24. A missing cached quote for the token and its one-to-one
underlying leaves inventory intact, records a missing-price issue and prevents a gain
from being inferred on an affected sale. With HIFO, an unknown price can change which
lot is selected. Withdrawals from that pool carry the uncertainty until the pool empties
or a price correction triggers replay.

Replay uses local data only. It reconciles the calculated rows before selecting a
checkpoint, preserving unchanged identifiers and invalidating changed settlements.
Changing ownership or editing source events also invalidates the affected history.
No additional schema or per-second events are needed.

## Reproduce

Run the commands below from the repository root. Both tests use the local fixture.
The capture needs an Arbitrum archive endpoint supporting EIP-1898 canonical
block hash queries and a log endpoint supporting 10-million-block ranges.
Override them with `ARBITRUM_ARCHIVE_RPC` and `ARBITRUM_LOG_RPC`.

```sh
uv run pytest -q rotkehlchen/tests/unit/decoders/test_superfluid_archive.py rotkehlchen/tests/unit/accounting/test_superfluid*.py
uv run python -m tools.scripts.capture_superfluid > /tmp/superfluid-arbitrum.json
diff -u rotkehlchen/tests/data/superfluid_arbitrum.json /tmp/superfluid-arbitrum.json
```

The capture queries both indexed endpoints and deduplicates by block and log index.
It checks each retained log against the block header and pins each archive call to
that canonical hash. This matters for blocks 408617614 and 408617615, which share a
timestamp but have different rates and deposits.

The capture checks pairs that changed in each window. For a new window, check for
unchanged pre-existing streams separately. An unchanged net rate alone cannot establish complete
history because two opposing flows can cancel.
