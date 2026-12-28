use crate::api::schemas::assets::{AssetsLevenshteinSearch, NftHandling};
use crate::blockchain::SupportedBlockchain;
use crate::database::sql_utils::SQLITE_SAFE_VARIABLE_LIMIT;
use crate::database::{sql_utils::escape_like_pattern, user_db::NftSearchData};
use crate::globaldb::GlobalDB;
use crate::types::{AssetType, ChainID};
use rusqlite::types::Value;
use serde::Serialize;
use std::collections::{BinaryHeap, HashSet};
use strsim::levenshtein;

const MAX_LEV_DISTANCE: usize = 100;
/// Upper bound on the capacity reserved up front for the ranked results.
///
/// `limit` comes straight from the request, so reserving `limit + 1` slots let a caller ask for an
/// allocation large enough to abort the process. The heap still holds up to `limit` entries; past
/// this size it grows with the results actually found, which the database bounds.
const MAX_PREALLOCATED_RESULTS: usize = 256;

#[derive(Serialize)]
pub(super) struct SearchResultEntry {
    identifier: String,
    name: Option<String>,
    symbol: Option<String>,
    asset_type: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    evm_chain: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    custom_asset_type: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    collection_name: Option<String>,
}

struct RankedSearchResult {
    lev_distance: usize,
    is_fiat: bool,
    is_native: bool,
    entry: SearchResultEntry,
}

impl PartialEq for RankedSearchResult {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == std::cmp::Ordering::Equal
    }
}

impl Eq for RankedSearchResult {}

impl PartialOrd for RankedSearchResult {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

// Max-heap ordering: "greater" = worse result, so the heap's top is always the
// worst item among the current top-K candidates. When a better item arrives we
// evict the worst and insert the new one.
impl Ord for RankedSearchResult {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        let self_key = (
            u8::from(!self.is_fiat),
            u8::from(!self.is_native),
            self.lev_distance,
        );
        let other_key = (
            u8::from(!other.is_fiat),
            u8::from(!other.is_native),
            other.lev_distance,
        );
        self_key
            .cmp(&other_key)
            .then_with(|| self.entry.identifier.cmp(&other.entry.identifier))
    }
}

/// A heap for at most `limit` ranked results, with room for one extra entry while one is replaced.
fn search_heap(limit: usize) -> BinaryHeap<RankedSearchResult> {
    BinaryHeap::with_capacity(limit.saturating_add(1).min(MAX_PREALLOCATED_RESULTS))
}

fn push_to_bounded_heap(
    heap: &mut BinaryHeap<RankedSearchResult>,
    item: RankedSearchResult,
    limit: usize,
) {
    if heap.len() < limit {
        heap.push(item);
    } else if let Some(worst) = heap.peek() {
        if item < *worst {
            heap.pop();
            heap.push(item);
        }
    }
}

fn is_hex_address(address: &str) -> bool {
    address.starts_with("0x") || address.starts_with("0X")
}

pub(super) fn is_hyperliquid_token_address(address: &str) -> bool {
    address
        .strip_prefix("0x")
        .or_else(|| address.strip_prefix("0X"))
        .is_some_and(|value| {
            value.len() == 32 && value.chars().all(|char| char.is_ascii_hexdigit())
        })
}

fn is_native_token(identifier: &str) -> bool {
    [
        SupportedBlockchain::Bitcoin,
        SupportedBlockchain::BitcoinCash,
        SupportedBlockchain::EthereumBeaconchain,
        SupportedBlockchain::Kusama,
        SupportedBlockchain::Polkadot,
        SupportedBlockchain::Solana,
        SupportedBlockchain::ZksyncLite,
        SupportedBlockchain::ArbitrumOne,
        SupportedBlockchain::Avalanche,
        SupportedBlockchain::Base,
        SupportedBlockchain::BinanceSc,
        SupportedBlockchain::Ethereum,
        SupportedBlockchain::Gnosis,
        SupportedBlockchain::Optimism,
        SupportedBlockchain::PolygonPos,
        SupportedBlockchain::Scroll,
    ]
    .iter()
    .any(|blockchain| blockchain.native_token_id() == identifier)
}

/// Runs on the blocking pool. Only hold the connection while reading each batch.
pub(super) fn search(
    globaldb: &GlobalDB,
    payload: AssetsLevenshteinSearch,
    search_needle: &str,
    ignored_assets: HashSet<String>,
    treat_eth2_as_eth: bool,
    nfts: Vec<NftSearchData>,
) -> rusqlite::Result<Vec<SearchResultEntry>> {
    let has_substring = !search_needle.is_empty();
    let limit = payload.limit;
    let filter_chain = payload.evm_chain.as_deref().and_then(|name| {
        // Evmlike chains (zksync lite) have no tokens of their own since they
        // use the L1 tokens, so search as if on ethereum
        if name == "zksync_lite" {
            Some(ChainID::Ethereum)
        } else {
            ChainID::from_name(name)
        }
    });
    let asset_type_db = payload
        .asset_type
        .as_deref()
        .and_then(AssetType::from_name)
        .map(AssetType::serialize_for_db);
    let mut native_token_id = filter_chain
        .and_then(|c| SupportedBlockchain::from_chain_id(c as u64))
        .map(|c| c.native_token_id().to_string());
    if payload.asset_type.as_deref() == Some("solana token") {
        native_token_id = Some(SupportedBlockchain::Solana.native_token_id().to_string());
    }

    // Skipped entirely when only nfts are wanted: the two searches are independent, so there is no
    // reason to scan the globaldb for results that would all be discarded.
    let mut heap = search_heap(limit);
    if payload.nft_handling != NftHandling::ShowOnly {
        let conn_guard = globaldb.conn.blocking_lock();

        // Step 1: find candidate identifiers with a minimal scan — no extra JOINs,
        // no LOWER() (SQLite LIKE is already case-insensitive for ASCII).
        let candidate_ids: Vec<String> = if has_substring {
            let like_value = format!("%{}%", escape_like_pattern(search_needle));
            let mut stmt = conn_guard.prepare(
                "SELECT identifier FROM assets WHERE name LIKE ? ESCAPE '\\'
                 UNION
                 SELECT identifier FROM common_asset_details WHERE symbol LIKE ? ESCAPE '\\'",
            )?;
            let mut rows = stmt.query(rusqlite::params![like_value, like_value])?;
            let mut ids = Vec::new();
            while let Some(row) = rows.next()? {
                ids.push(row.get::<_, String>(0)?);
            }
            ids
        } else {
            // Address-only: direct lookup in the appropriate token table.
            let address = payload.address.as_ref().unwrap(); // safe: validated above
            let query = if is_hyperliquid_token_address(address) {
                "SELECT identifier FROM hyperliquid_tokens WHERE address = ?"
            } else if is_hex_address(address) {
                "SELECT identifier FROM evm_tokens WHERE address = ?"
            } else {
                "SELECT identifier FROM solana_tokens WHERE address = ?"
            };
            let mut stmt = conn_guard.prepare(query)?;
            let normalized_address =
                is_hyperliquid_token_address(address).then(|| address.to_ascii_lowercase());
            let mut rows = stmt.query(rusqlite::params![normalized_address
                .as_deref()
                .unwrap_or(address)])?;
            let mut ids = Vec::new();
            while let Some(row) = rows.next()? {
                ids.push(row.get::<_, String>(0)?);
            }
            ids
        };

        drop(conn_guard);

        // Step 2: fetch full data for candidates in bounded batches via PK
        // lookups, then apply any chain / type / address filters.
        let mut static_conditions: Vec<String> = Vec::new();
        let mut static_bindings: Vec<Value> = Vec::new();

        // When both substring and address are provided, apply the address
        // filter in step 2 (step 1 already narrowed by name/symbol).
        let need_solana_join = has_substring
            && payload
                .address
                .as_ref()
                .is_some_and(|address| !is_hex_address(address));
        let need_hyperliquid_join = has_substring
            && payload
                .address
                .as_ref()
                .is_some_and(|address| is_hyperliquid_token_address(address));
        if has_substring {
            if let Some(address) = payload.address.as_ref() {
                let col = if is_hyperliquid_token_address(address) {
                    "ht.address"
                } else if is_hex_address(address) {
                    "et.address"
                } else {
                    "st.address"
                };
                static_conditions.push(format!("{col} = ?"));
                static_bindings.push(Value::Text(if is_hyperliquid_token_address(address) {
                    address.to_ascii_lowercase()
                } else {
                    address.clone()
                }));
            }
        }

        let mut chain_type_conds: Vec<String> = Vec::new();
        if let Some(c) = filter_chain {
            chain_type_conds.push("et.chain = ?".to_string());
            static_bindings.push(Value::Integer(c as u32 as i64));
        }
        if let Some(ref at) = asset_type_db {
            chain_type_conds.push("a.type = ?".to_string());
            static_bindings.push(Value::Text(at.clone()));
        }
        if !chain_type_conds.is_empty() {
            if let Some(ref ntid) = native_token_id {
                static_conditions.push(format!(
                    "(({}) OR a.identifier = ?)",
                    chain_type_conds.join(" AND ")
                ));
                static_bindings.push(Value::Text(ntid.clone()));
            } else {
                static_conditions.push(format!("({})", chain_type_conds.join(" AND ")));
            }
        }

        let solana_join = if need_solana_join {
            "LEFT JOIN solana_tokens st ON st.identifier = a.identifier"
        } else {
            ""
        };
        let hyperliquid_join = if need_hyperliquid_join {
            "LEFT JOIN hyperliquid_tokens ht ON ht.identifier = a.identifier"
        } else {
            ""
        };
        let chunk_size = SQLITE_SAFE_VARIABLE_LIMIT
            .saturating_sub(static_bindings.len())
            .max(1);
        let mut found_eth = false;

        for candidate_chunk in candidate_ids.chunks(chunk_size) {
            let placeholders: String = std::iter::repeat_n("?", candidate_chunk.len())
                .collect::<Vec<_>>()
                .join(",");
            let mut step2_conditions: Vec<String> =
                vec![format!("a.identifier IN ({placeholders})")];
            step2_conditions.extend(static_conditions.iter().cloned());
            let mut step2_bindings: Vec<Value> = candidate_chunk
                .iter()
                .map(|id| Value::Text(id.clone()))
                .collect();
            step2_bindings.extend(static_bindings.iter().cloned());

            let where_clause = step2_conditions.join(" AND ");
            let step2_query = format!(
                "SELECT a.identifier, a.name, cad.symbol, et.chain, a.type, ca.type
                 FROM assets a
                 LEFT JOIN common_asset_details cad ON a.identifier = cad.identifier
                 LEFT JOIN evm_tokens et ON et.identifier = a.identifier
                 LEFT JOIN custom_assets ca ON ca.identifier = a.identifier
                 {solana_join}
                 {hyperliquid_join}
                 WHERE {where_clause}"
            );

            let conn_guard = globaldb.conn.blocking_lock();
            let mut candidates = Vec::with_capacity(candidate_chunk.len());
            let mut stmt = conn_guard.prepare(&step2_query)?;
            let mut rows = stmt.query(rusqlite::params_from_iter(step2_bindings.iter()))?;
            while let Some(row) = rows.next()? {
                let identifier: String = row.get(0)?;
                if ignored_assets.contains(&identifier) {
                    continue;
                }

                let name: Option<String> = row.get(1)?;
                let symbol: Option<String> = row.get(2)?;
                let chain: Option<u32> = row.get(3)?;
                let db_asset_type: String = row.get(4)?;
                let custom_asset_type: Option<String> = row.get(5)?;

                candidates.push((
                    identifier,
                    name,
                    symbol,
                    chain,
                    db_asset_type,
                    custom_asset_type,
                ));
            }
            drop(rows);
            drop(stmt);
            drop(conn_guard);
            for (identifier, name, symbol, chain, db_asset_type, custom_asset_type) in candidates {
                let asset_type = AssetType::deserialize_from_db(&db_asset_type)
                    .map(|at| at.serialize())
                    .unwrap_or(db_asset_type);
                let is_fiat = asset_type == "fiat";
                let is_native = is_native_token(&identifier);

                // Skip rows that cannot improve the bounded heap even with a
                // perfect levenshtein distance of 0.
                if heap.len() >= limit {
                    let worst = heap.peek().unwrap();
                    let best_possible = (u8::from(!is_fiat), u8::from(!is_native), 0usize);
                    let worst_key = (
                        u8::from(!worst.is_fiat),
                        u8::from(!worst.is_native),
                        worst.lev_distance,
                    );
                    if best_possible > worst_key {
                        continue;
                    }
                }

                let mut lev_distance = MAX_LEV_DISTANCE;
                if has_substring {
                    if let Some(name) = name.as_ref() {
                        lev_distance =
                            lev_distance.min(levenshtein(search_needle, &name.to_lowercase()));
                    }
                    if let Some(symbol) = symbol.as_ref() {
                        lev_distance =
                            lev_distance.min(levenshtein(search_needle, &symbol.to_lowercase()));
                    }

                    if treat_eth2_as_eth && (identifier == "ETH" || identifier == "ETH2") {
                        if !found_eth {
                            push_to_bounded_heap(
                                &mut heap,
                                RankedSearchResult {
                                    lev_distance,
                                    is_fiat: false,
                                    is_native: true,
                                    entry: SearchResultEntry {
                                        identifier: "ETH".to_string(),
                                        name: Some("Ethereum".to_string()),
                                        symbol: Some("ETH".to_string()),
                                        asset_type: AssetType::OwnChain.serialize(),
                                        evm_chain: None,
                                        custom_asset_type: None,
                                        collection_name: None,
                                    },
                                },
                                limit,
                            );
                            found_eth = true;
                        }
                        continue;
                    }
                }

                push_to_bounded_heap(
                    &mut heap,
                    RankedSearchResult {
                        lev_distance,
                        is_fiat,
                        is_native,
                        entry: SearchResultEntry {
                            identifier,
                            name,
                            symbol,
                            asset_type,
                            evm_chain: chain
                                .and_then(|chain| ChainID::deserialize_from_db(chain).ok())
                                .map(|chain| chain.to_name()),
                            custom_asset_type,
                            collection_name: None,
                        },
                    },
                    limit,
                );
            }
        }
    }
    for nft in nfts {
        let mut lev_distance = MAX_LEV_DISTANCE;
        if let Some(name) = nft.name.as_ref() {
            lev_distance = lev_distance.min(levenshtein(search_needle, &name.to_lowercase()));
        }
        if let Some(collection_name) = nft.collection_name.as_ref() {
            lev_distance =
                lev_distance.min(levenshtein(search_needle, &collection_name.to_lowercase()));
        }

        push_to_bounded_heap(
            &mut heap,
            RankedSearchResult {
                lev_distance,
                is_fiat: false,
                is_native: false,
                entry: SearchResultEntry {
                    identifier: nft.identifier,
                    name: nft.name,
                    symbol: None,
                    asset_type: "nft".to_string(),
                    evm_chain: None,
                    custom_asset_type: None,
                    collection_name: nft.collection_name,
                },
            },
            limit,
        );
    }
    // into_sorted_vec() drains the max-heap and returns items in ascending
    // (best-first) order — exactly the ordering callers expect.
    let result: Vec<SearchResultEntry> = heap
        .into_sorted_vec()
        .into_iter()
        .map(|item| item.entry)
        .collect();

    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn test_search_heap_reserves_at_most_the_preallocation_cap() {
        assert_eq!(search_heap(10).capacity(), 11);
        assert!(search_heap(usize::MAX).capacity() <= MAX_PREALLOCATED_RESULTS);
    }
}
