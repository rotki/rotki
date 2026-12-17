# Generate Balancer snapshots

Use a historical RPC that serves the relevant logs and the pinned block state.
The source manifest uses vault and gauge factory deployments from the
[Balancer exit app](https://legacy.balancer.fi/), Balancer's
[V1 deployment addresses](https://balancer.gitbook.io/balancer-v2/v1/smart-contracts/addresses),
and the CoW AMM factories.

From the rotki repository, set `BALANCER_SNAPSHOT_RPC` to an RPC for the chain and run

```sh
uv run python -m tools.balancer_snapshot.main \
  --chain 1 --block <pinned-block> \
  --snapshot-dir <rotki-data-checkout>/protocols/balancer/v1 \
  --index-dir rotkehlchen/data
```

Set `BALANCER_SNAPSHOT_LOG_RPC` when a separate RPC serves historical logs. Use
`--max-blocks` if that RPC limits each request to a fixed block span. An
Etherscan-compatible `--explorer` can also supply logs. For Etherscan V2, use the
`ETHERSCAN_API_KEY` environment variable.

Publish the JSON files in `rotki/data`. Package the corresponding binary indexes
with the app. Each index contains one 20-byte value per pool or gauge. For
reproduction, use the block recorded in the existing snapshot file. Rebuild the
snapshot and index together so that first-use discovery and the imported data
agree.

Use `--baseline` with a v2/v3 inventory exported from the Balancer exit app to
start the log scan after the inventory's recorded block. The input JSON keeps
the exit app's `meta`, `v2Pools`, `v3Pools`, and `gauges` fields. The generator
verifies the pool and gauge metadata via RPC at `--block`.

The source manifest also lists supplemental pool and gauge addresses identified
by cross-checking existing rotki caches. The generator reads their contract
metadata at the same pinned block as the addresses discovered from logs.
