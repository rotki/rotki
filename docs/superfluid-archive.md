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
The historical balance and cost basis engines still need to be tested against these
observations when stream support lands.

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

## Reproduce

From the repository root, run the following commands. The first command uses the local
fixture. The capture needs an Arbitrum archive endpoint supporting EIP-1898 canonical
block hash queries and a log endpoint supporting 10-million-block ranges.
Override them with `ARBITRUM_ARCHIVE_RPC` and `ARBITRUM_LOG_RPC`.

```sh
uv run pytest -q rotkehlchen/tests/unit/decoders/test_superfluid_archive.py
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
