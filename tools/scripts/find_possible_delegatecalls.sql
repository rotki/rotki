-- Run locally on the unlocked user database. Keep the results private.
-- A proxy can expose its incoming value to a DELEGATECALL, but can also forward
-- that same amount in an ordinary CALL. These rows are review candidates only.
-- Refresh the full parent transaction for evidence. Never delete on this match.
-- A provider that omits trace IDs cannot confirm individual legacy rows.
SELECT t.chain_id, '0x' || lower(hex(t.tx_hash)) AS tx_hash, i.trace_id,
       i.from_address, i.to_address, i.value, i.gas, i.gas_used
FROM evm_internal_transactions AS i
JOIN evm_transactions AS t ON i.parent_tx = t.identifier
WHERE i.source = 0 AND i.value != '0' AND i.value = t.value
  AND i.from_address = t.to_address AND i.to_address IS NOT NULL
ORDER BY t.chain_id, t.timestamp, t.tx_hash, i.trace_id;
