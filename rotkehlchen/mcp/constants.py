from typing import Final, Literal

LogLevel = Literal['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
# How aggressively the analytics layer strips identifiers before data reaches the LLM:
# - ``strict``:   hash every identifier, label and name; redact all free text.
# - ``balanced``: hash addresses/tx hashes/group ids, but keep human-friendly account
#                 labels (e.g. exchange-account names) that are not themselves addresses.
# - ``raw``:      no filtering. Must be opted into explicitly at server start.
PrivacyMode = Literal['balanced', 'strict', 'raw']

SERVICE_NAME: Final = 'rotki MCP'

SERVER_INSTRUCTIONS: Final = """Use only rotki MCP tools to access or change rotki data.
Never open or edit the rotki database, run SQL on its files, or bypass MCP via scripts or REST.
If MCP is unavailable, stop and ask the user to check their connection. If a repair is unsupported,
explain the manual steps in rotki and give the user the issue_ui_route. Never ask for secrets.

Start with get_accounting_health for triage and explain_data_issue for a specific issue.
Check freshness and missing prerequisites before drawing conclusions. Use list_data_issues to
group related symptoms. Separate facts from hypotheses and investigate the earliest cause first.
- Negative balance or mismatch: trace_bucket to the first stop and inspect_transaction for missing
  or misdecoded events. Ask the user to sync missing history before considering re-decoding.
- Missing cost basis: check prior acquisitions, transfers and stopped balances. Never invent lots.
- Missing price: identify the event and date. Ask the user to check the price source in rotki.
- Unmatched transfers: use explain_bridge_match or explain_exchange_transfer_match and check both
  sides before suggesting a link. A missing candidate does not prove a transfer was a disposal.
- Invalid amounts, incomplete swaps or rebasing: inspect all transaction legs and applicable rules.
  Do not assume a receipt discrepancy is a decoding error.

Investigate without changes unless the user requests repair. For re-decoding or bridge linking,
use preview_remediation, show the diff and risks, and require the user's approval through
apply_remediation. Preserve customizations. Check verify_remediation before claiming success.
Dismissing an issue does not fix the underlying history."""
