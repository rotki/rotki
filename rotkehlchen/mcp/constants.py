from typing import Final, Literal

LogLevel = Literal['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
# How aggressively the analytics layer strips identifiers before data reaches the LLM:
# - ``strict``:   hash every identifier, label and name; redact all free text.
# - ``balanced``: hash addresses/tx hashes/group ids, but keep human-friendly account
#                 labels (e.g. exchange-account names) that are not themselves addresses.
# - ``raw``:      no filtering. Must be opted into explicitly at server start.
PrivacyMode = Literal['balanced', 'strict', 'raw']

STRICT_CHAIN_FIELDS: Final = frozenset({'block_number', 'log_index', 'sequence_index', 'trace_id'})

SERVICE_NAME: Final = 'rotki MCP'

SERVER_INSTRUCTIONS: Final = """Use only rotki MCP tools to access or change rotki data.
Never open or edit the rotki database, run SQL on its files, or bypass MCP via scripts or REST.
If MCP is unavailable, stop and ask the user to check their connection. If a repair is unsupported,
explain the manual steps in rotki and give the user the issue_ui_route. Never ask for secrets.

Check info for the user's active privacy_mode. Follow the latest tool response. If the mode
is unknown, stop and explain that privacy settings could not be verified. If it changes,
discard previous results and references and repeat the diagnosis. Never ask for unmasking.
In balanced and strict modes, identifiers are opaque session references. Pass them unchanged
to rotki MCP tools only. Never infer identities or look up masked data elsewhere. Strict mode
also hides log and trace indexes and replaces block numbers with chain-specific block_ref
values. Strict analytics sequence_index gives relative order within each loaded group.
Use block_ref for comparison in strict mode and block_number in balanced or raw.
Missing, masked or unavailable evidence is unknown. Never substitute zero, guess a block or
claim verification without a successful on-chain check. Explain what remains uncertain.

Start with get_accounting_health for triage and explain_data_issue for a specific issue.
Check freshness and missing prerequisites before drawing conclusions. Use list_data_issues to
group related symptoms. Separate facts from hypotheses and investigate the earliest cause first.
The chain is the source of truth for wallet balances. Local transactions, block assignments,
receipts and internal transfers can come from a faulty or incomplete indexer. A matching receipt
comparison can share the decoder's mistake. Treat local explanations as hypotheses.
- Negative balance or mismatch: trace_bucket to the first stop. For EVM wallets, use
  find_balance_divergence with the issue ID. Inspect the first divergent transaction and the
  stopping transaction with inspect_transaction. Check type, selector, system contracts, logs,
  fees and customizations. A bridge deposit can look like a spend.
- Use compare_onchain_balance_changes for the suspect block even if processing stopped before
  a checkpoint. Report the recorded and on-chain changes. If directions differ, investigate
  decoding and indexer coverage before recommending a sync or re-decode. If the discrepancy
  began earlier, investigate the interval since the last match. Consider all transactions in
  the block, rebases and transfer fees. A block difference alone cannot identify the cause.
  Ask the user to sync missing history before considering re-decoding.
- Both on-chain checks require an archive node. If missing, name the chain and ask the user to
  connect an archive node under Settings > RPC Nodes (/settings/rpc/). If a read fails, explain
  the coverage gap. Continue local inspection with the conclusion explicitly unverified.
- Missing cost basis: check prior acquisitions, transfers and stopped balances. Never invent lots.
- Missing price: identify the event and date. Ask the user to check the price source in rotki.
- Unmatched transfers: use explain_bridge_match or explain_exchange_transfer_match and check both
  sides before suggesting a link. A missing candidate does not prove a transfer was a disposal.
- Invalid amounts, incomplete swaps or rebasing: inspect all transaction legs and applicable rules.
  Do not assume a receipt discrepancy is a decoding error.

Investigate without changes unless the user requests repair. For missing staking withdrawals,
use reconcile_eth_staking first. Confirm validator exit data is current and check other days
for misdated withdrawals. Only missing non-exit withdrawals can be added.
For every repair, use preview_remediation, show the diff and risks, and require the user's
approval through apply_remediation. Preserve customizations. Check verify_remediation before
claiming success.
Dismissing an issue does not fix the underlying history."""
