use std::collections::{BinaryHeap, HashMap};
use std::sync::Arc;

use axum::{extract::Json, extract::State, http::StatusCode, response::IntoResponse};
use rusqlite::types::Value;
use serde::Serialize;
use strsim::levenshtein;

use crate::api::schemas::assets::{
    AssetsIdentifier, AssetsLevenshteinSearch, NftHandling, SpamPredictionsRequest,
};
use crate::api::utils::ApiResponse;
use crate::api::AppState;
use crate::blockchain::SupportedBlockchain;
use crate::database::sql_utils::escape_like_pattern;
use crate::database::user_db::{NftData, ReceiptContextRequest};
use crate::globaldb::{AssetMappings, CollectionInfo};
use crate::spam_detection::{predict_spam, SpamPrediction, SpamRecord};
use crate::types::{AssetType, ChainID};

/// Maximum number of tokens accepted in one spam prediction request.
const MAX_SPAM_PREDICTION_BATCH_SIZE: usize = 100;

const SQLITE_SAFE_VARIABLE_LIMIT: usize = 900;
const MAX_LEV_DISTANCE: usize = 100;
/// Upper bound on the capacity reserved up front for the ranked results.
///
/// `limit` comes straight from the request, so reserving `limit + 1` slots let a caller ask for an
/// allocation large enough to abort the process. The heap still holds up to `limit` entries; past
/// this size it grows with the results actually found, which the database bounds.
const MAX_PREALLOCATED_RESULTS: usize = 256;

#[derive(Serialize)]
#[serde(untagged)]
enum AssetData {
    Asset(AssetMappings),
    Nft(NftData),
}

pub async fn get_assets_mappings(
    State(state): State<Arc<AppState>>,
    Json(payload): Json<AssetsIdentifier>,
) -> impl IntoResponse {
    #[derive(Serialize)]
    struct Resp {
        assets: HashMap<String, AssetData>,
        asset_collections: HashMap<String, CollectionInfo>,
    }

    // Query assets from global database
    let (asset_mappings, asset_collections) = match state
        .globaldb
        .as_ref()
        .get_assets_mappings(&payload.identifiers)
        .await
    {
        Ok(result) => result,
        Err(e) => {
            log::error!("{}", e);
            return (
                StatusCode::BAD_REQUEST,
                Json(ApiResponse::<Resp> {
                    result: None,
                    message: "Failed to query identifiers from database".to_string(),
                }),
            );
        }
    };

    // Query NFTs from user database
    let nft_mappings = {
        let userdb = state.userdb.read().await;
        match userdb.get_nft_mappings(payload.identifiers.clone()).await {
            Ok(mappings) => mappings,
            Err(e) => {
                log::error!("Failed to query NFT mappings: {}", e);
                return (
                    StatusCode::BAD_REQUEST,
                    Json(ApiResponse::<Resp> {
                        result: None,
                        message: "Failed to query NFT mappings from database".to_string(),
                    }),
                );
            }
        }
    };

    let mut assets: HashMap<String, AssetData> = asset_mappings
        .into_iter()
        .map(|(k, v)| (k, AssetData::Asset(v)))
        .collect();

    assets.extend(
        nft_mappings
            .into_iter()
            .map(|(k, v)| (k, AssetData::Nft(v))),
    );

    (
        StatusCode::OK,
        Json(ApiResponse::<Resp> {
            result: Some(Resp {
                assets,
                asset_collections,
            }),
            message: "".to_string(),
        }),
    )
}

#[derive(Serialize)]
struct SearchResultEntry {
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
        self_key.cmp(&other_key)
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

fn is_hyperliquid_token_address(address: &str) -> bool {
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

pub async fn search_assets_levenshtein(
    State(state): State<Arc<AppState>>,
    Json(payload): Json<AssetsLevenshteinSearch>,
) -> impl IntoResponse {
    let substring_search = payload
        .value
        .as_ref()
        .map(|value| value.trim().to_lowercase());
    let has_substring = substring_search
        .as_ref()
        .is_some_and(|value| !value.is_empty());
    if !has_substring && payload.address.is_none() {
        return (
            StatusCode::BAD_REQUEST,
            Json(ApiResponse::<Vec<SearchResultEntry>> {
                result: None,
                message: "Either value or address need to be provided".to_string(),
            }),
        );
    }

    let (ignored_assets, treat_eth2_as_eth) = {
        let userdb = state.userdb.read().await;
        (
            userdb.get_ignored_assets(false).await.unwrap_or_default(),
            userdb
                .get_setting_bool("treat_eth2_as_eth", true)
                .await
                .unwrap_or(true),
        )
    };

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

    let search_needle = substring_search.as_deref().unwrap_or_default();
    let limit = payload.limit;
    if limit == 0 {
        return (
            StatusCode::OK,
            Json(ApiResponse::<Vec<SearchResultEntry>> {
                result: Some(Vec::new()),
                message: "".to_string(),
            }),
        );
    }

    // Skipped entirely when only nfts are wanted: the two searches are independent, so there is no
    // reason to scan the globaldb for results that would all be discarded.
    let assets_result: Result<BinaryHeap<RankedSearchResult>, rusqlite::Error> = if payload
        .nft_handling
        == NftHandling::ShowOnly
    {
        Ok(search_heap(limit))
    } else {
        async {
            let conn_guard = state.globaldb.conn.lock().await;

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

            if candidate_ids.is_empty() {
                return Ok(BinaryHeap::new());
            }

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
            let mut heap = search_heap(limit);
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
                        if best_possible >= worst_key {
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
                            lev_distance = lev_distance
                                .min(levenshtein(search_needle, &symbol.to_lowercase()));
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

            Ok(heap)
        }
        .await
    };

    let mut heap = match assets_result {
        Ok(heap) => heap,
        Err(e) => {
            log::error!("Failed to search assets in globaldb: {}", e);
            return (
                StatusCode::BAD_REQUEST,
                Json(ApiResponse::<Vec<SearchResultEntry>> {
                    result: None,
                    message: "Failed to search assets".to_string(),
                }),
            );
        }
    };

    if payload.nft_handling != NftHandling::Exclude && has_substring {
        let nfts = {
            let userdb = state.userdb.read().await;
            userdb
                .search_nfts_for_levenshtein(search_needle.to_string())
                .await
                .unwrap_or_default()
        };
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
    }

    // into_sorted_vec() drains the max-heap and returns items in ascending
    // (best-first) order — exactly the ordering callers expect.
    let result: Vec<SearchResultEntry> = heap
        .into_sorted_vec()
        .into_iter()
        .map(|item| item.entry)
        .collect();

    (
        StatusCode::OK,
        Json(ApiResponse::<Vec<SearchResultEntry>> {
            result: Some(result),
            message: "".to_string(),
        }),
    )
}

/// Filter out absent, blank, or placeholder name/symbol text (such as the asset identifier,
/// raw contract address, or legacy `chain:address` string) so it is not treated as real metadata.
fn usable_token_text(value: Option<String>, identifier: &str, address: &str) -> String {
    value
        .filter(|text| {
            let trimmed = text.trim();
            !trimmed.is_empty()
                && trimmed != identifier
                && !trimmed.eq_ignore_ascii_case(address)
                && !trimmed
                    .rsplit_once(':')
                    .is_some_and(|(_, suffix)| suffix.eq_ignore_ascii_case(address))
        })
        .unwrap_or_default()
}

/// Advisory spam estimate for each requested token.
///
/// Only local metadata and the referenced local transaction receipt are used. Tokens that
/// cannot be resolved to a local ERC20 token, whose local data cannot be read, or that lack
/// both a usable name and symbol get a `null` prediction so the caller keeps its rows and can
/// show that no estimate is available.
pub async fn get_spam_predictions(
    State(state): State<Arc<AppState>>,
    Json(payload): Json<SpamPredictionsRequest>,
) -> impl IntoResponse {
    let error = |message: String| {
        (
            StatusCode::BAD_REQUEST,
            Json(ApiResponse::<HashMap<String, Option<SpamPrediction>>> {
                result: None,
                message,
            }),
        )
            .into_response()
    };

    if payload.tokens.is_empty() || payload.tokens.len() > MAX_SPAM_PREDICTION_BATCH_SIZE {
        return error(format!(
            "tokens: length must be between 1 and {MAX_SPAM_PREDICTION_BATCH_SIZE}"
        ));
    }

    if payload.tokens.iter().any(|token| {
        token.identifier.is_empty() || token.tx_reference.as_deref().is_some_and(str::is_empty)
    }) {
        return error("Field cannot be an empty string".to_string());
    }

    if state.userdb.read().await.client.is_none() {
        return error("DB not unlocked".to_string());
    }

    let mut identifiers: Vec<String> = payload
        .tokens
        .iter()
        .map(|token| token.identifier.clone())
        .collect();
    identifiers.sort_unstable();
    identifiers.dedup();
    let mut metadata = match state.globaldb.get_spam_tokens_metadata(&identifiers).await {
        Ok(metadata) => metadata,
        Err(e) => {
            log::error!("Failed to query spam metadata: {e}");
            return error("Failed to query asset metadata from database".to_string());
        }
    };

    let requests = payload
        .tokens
        .into_iter()
        .filter_map(|token| {
            let token_metadata = metadata.get(&token.identifier)?;
            Some(ReceiptContextRequest {
                chain_id: token_metadata.chain,
                address: token_metadata.address.clone(),
                identifier: token.identifier,
                tx_reference: token.tx_reference,
            })
        })
        .collect();
    // One DB-worker round trip, so an unlock or logout waits for at most one batch query.
    let mut contexts = match state
        .userdb
        .read()
        .await
        .gather_receipt_contexts(requests)
        .await
    {
        Ok(contexts) => contexts,
        Err(e) => {
            log::error!("Failed to gather spam receipt contexts: {e}");
            return error("Failed to query transaction context from database".to_string());
        }
    };

    let collection_index = match state.globaldb.get_spam_collection_index().await {
        Ok(index) => Some(index),
        Err(e) => {
            log::error!("Failed to build spam collection conflict index: {e}");
            None
        }
    };

    let predictions: HashMap<String, Option<SpamPrediction>> = identifiers
        .into_iter()
        .map(|identifier| {
            let prediction = metadata
                .remove(&identifier)
                .zip(contexts.remove(&identifier))
                .and_then(|(token, mut context)| {
                    let name = usable_token_text(token.name, &token.identifier, &token.address);
                    let symbol = usable_token_text(token.symbol, &token.identifier, &token.address);
                    if name.is_empty() && symbol.is_empty() {
                        return None;
                    }
                    if let Some(index) = collection_index.as_deref() {
                        let (symbol_conflict, name_conflict) = index.conflicts(
                            token.chain,
                            &token.address,
                            (!name.is_empty()).then_some(name.as_str()),
                            (!symbol.is_empty()).then_some(symbol.as_str()),
                        );
                        context.insert(
                            "collection_symbol_conflict".to_string(),
                            symbol_conflict.map(|flag| if flag { 1.0 } else { 0.0 }),
                        );
                        context.insert(
                            "collection_name_conflict".to_string(),
                            name_conflict.map(|flag| if flag { 1.0 } else { 0.0 }),
                        );
                    }
                    Some(predict_spam(&SpamRecord {
                        name,
                        symbol,
                        decimals: token.decimals,
                        context,
                    }))
                });
            (identifier, prediction)
        })
        .collect();

    (
        StatusCode::OK,
        Json(ApiResponse::<HashMap<String, Option<SpamPrediction>>> {
            result: Some(predictions),
            message: "".to_string(),
        }),
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::blockchain::EvmInquirerManager;
    use crate::coingecko::Coingecko;
    use crate::create_globaldb;
    use crate::create_test_userdb;
    use crate::database::DBHandler;
    use axum::body::to_bytes;
    use serde_json::Value as JsonValue;
    use std::collections::HashSet;
    use tokio::sync::{Mutex, RwLock};

    /// Returns the state along with the temp dirs backing it. Dropping those
    /// removes the files, so callers must keep them alive for the whole test.
    async fn create_test_state() -> (Arc<AppState>, Vec<tempfile::TempDir>) {
        let (globaldb, globaldb_dir) = create_globaldb!().await.unwrap();
        let globaldb = Arc::new(globaldb);
        let (test_userdb, userdb_dir) = create_test_userdb!();
        let mut userdb = DBHandler::new();
        userdb.client = test_userdb.client;
        let data_dir = tempfile::tempdir().expect("Failed to create temp data dir");
        let coingecko = Arc::new(Coingecko::new(
            globaldb.clone(),
            "http://fake.coingecko.test".to_string(),
        ));
        let evm_manager = Arc::new(EvmInquirerManager::new(globaldb.clone()));
        let state = Arc::new(AppState {
            data_dir: data_dir.path().to_path_buf(),
            globaldb,
            coingecko,
            userdb: Arc::new(RwLock::new(userdb)),
            active_tasks: Arc::new(Mutex::new(HashSet::new())),
            evm_manager,
        });
        (state, vec![globaldb_dir, userdb_dir, data_dir])
    }

    async fn call_search(
        state: Arc<AppState>,
        payload: AssetsLevenshteinSearch,
    ) -> (StatusCode, JsonValue) {
        let response = search_assets_levenshtein(State(state), Json(payload))
            .await
            .into_response();
        let status = response.status();
        let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        (status, serde_json::from_slice(&bytes).unwrap())
    }

    async fn set_treat_eth2_as_eth(state: &Arc<AppState>, value: bool) {
        let userdb = state.userdb.read().await;
        if let Some(client) = &userdb.client {
            let value = if value { "True" } else { "False" }.to_string();
            client
                .conn(move |conn| {
                    conn.execute(
                        "INSERT OR REPLACE INTO settings(name, value) VALUES(?, ?)",
                        rusqlite::params!["treat_eth2_as_eth", value],
                    )?;
                    Ok(())
                })
                .await
                .unwrap();
        }
    }

    async fn normalize_eth_assets(state: &Arc<AppState>) {
        let conn = state.globaldb.conn.lock().await;
        conn.execute(
            "UPDATE assets SET name='Ethereum' WHERE identifier='ETH'",
            rusqlite::params![],
        )
        .unwrap();
        conn.execute(
            "UPDATE assets SET name='Ethereum2' WHERE identifier='ETH2'",
            rusqlite::params![],
        )
        .unwrap();
        conn.execute(
            "INSERT OR IGNORE INTO common_asset_details(identifier, symbol) VALUES('ETH', 'ETH')",
            rusqlite::params![],
        )
        .unwrap();
        conn.execute(
            "INSERT OR IGNORE INTO common_asset_details(identifier, symbol) VALUES('ETH2', 'ETH2')",
            rusqlite::params![],
        )
        .unwrap();
        conn.execute(
            "UPDATE common_asset_details SET symbol='ETH' WHERE identifier='ETH'",
            rusqlite::params![],
        )
        .unwrap();
        conn.execute(
            "UPDATE common_asset_details SET symbol='ETH2' WHERE identifier='ETH2'",
            rusqlite::params![],
        )
        .unwrap();
    }

    /// Adds a hyperliquid token under an identifier no asset list can ship, so that adding the
    /// real token to the packaged database cannot collide with this fixture's primary key.
    async fn add_hyperliquid_token(state: &Arc<AppState>) {
        let conn = state.globaldb.conn.lock().await;
        conn.execute(
            "INSERT INTO assets(identifier, name, type) VALUES (?, ?, ?)",
            rusqlite::params![
                "hyperc:0xdeadbeefdeadbeefdeadbeefdeadbeef",
                "$FIXTURE",
                AssetType::HyperliquidToken.serialize_for_db(),
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO common_asset_details(identifier, symbol) VALUES (?, ?)",
            rusqlite::params!["hyperc:0xdeadbeefdeadbeefdeadbeefdeadbeef", "FXTRSYM"],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO hyperliquid_tokens(identifier, address, decimals) VALUES (?, ?, ?)",
            rusqlite::params![
                "hyperc:0xdeadbeefdeadbeefdeadbeefdeadbeef",
                "0xdeadbeefdeadbeefdeadbeefdeadbeef",
                6,
            ],
        )
        .unwrap();
    }

    #[tokio::test]
    async fn test_search_assets_bad_request_if_value_and_address_missing() {
        let (state, _tmp_dirs) = create_test_state().await;
        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: None,
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: 10,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(
            body.get("message").and_then(|v| v.as_str()),
            Some("Either value or address need to be provided")
        );
    }

    /// Far past any real result count, but small enough that `limit + 1` does not overflow, so
    /// reserving it fails in the allocator rather than in the addition.
    const HUGE_LIMIT: usize = usize::MAX / 2;

    #[test]
    fn test_search_heap_reserves_at_most_the_preallocation_cap() {
        assert_eq!(search_heap(10).capacity(), 11);
        assert!(search_heap(usize::MAX).capacity() <= MAX_PREALLOCATED_RESULTS);
    }

    #[tokio::test]
    async fn test_search_assets_with_huge_limit_does_not_reserve_it() {
        let (state, _tmp_dirs) = create_test_state().await;
        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("eth".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: HUGE_LIMIT,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert!(!body["result"].as_array().unwrap().is_empty());
    }

    #[tokio::test]
    async fn test_search_nfts_only_with_huge_limit_does_not_reserve_it() {
        let (state, _tmp_dirs) = create_test_state().await;
        let (status, _body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("eth".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: HUGE_LIMIT,
                nft_handling: NftHandling::ShowOnly,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
    }

    #[tokio::test]
    async fn test_search_assets_respects_treat_eth2_as_eth_true() {
        let (state, _tmp_dirs) = create_test_state().await;
        normalize_eth_assets(&state).await;
        set_treat_eth2_as_eth(&state, true).await;

        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("eth2".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: 25,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(result
            .iter()
            .any(|entry| entry.get("identifier").and_then(|v| v.as_str()) == Some("ETH")));
        assert!(!result
            .iter()
            .any(|entry| entry.get("identifier").and_then(|v| v.as_str()) == Some("ETH2")));
    }

    #[tokio::test]
    async fn test_search_assets_respects_treat_eth2_as_eth_false() {
        let (state, _tmp_dirs) = create_test_state().await;
        normalize_eth_assets(&state).await;
        set_treat_eth2_as_eth(&state, false).await;

        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("eth2".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: 25,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(result
            .iter()
            .any(|entry| entry.get("identifier").and_then(|v| v.as_str()) == Some("ETH2")));
    }

    #[tokio::test]
    async fn test_search_assets_evmlike_chain_searches_ethereum() {
        // Evmlike chains (zksync lite) have no tokens of their own since they use
        // the L1 tokens, so filtering by them should search as if on ethereum
        let (state, _tmp_dirs) = create_test_state().await;
        normalize_eth_assets(&state).await;

        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("eth".to_string()),
                evm_chain: Some("zksync_lite".to_string()),
                asset_type: Some("evm token".to_string()),
                address: None,
                limit: 50,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        // native ETH is included despite the evm token type filter
        assert!(result
            .iter()
            .any(|entry| entry.get("identifier").and_then(|v| v.as_str()) == Some("ETH")));
        // all token results are ethereum ones
        assert!(result.iter().all(|entry| entry
            .get("evm_chain")
            .and_then(|v| v.as_str())
            .is_none_or(|chain| chain == "ethereum")));
    }

    #[tokio::test]
    async fn test_search_assets_address_only_works() {
        let (state, _tmp_dirs) = create_test_state().await;
        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: None,
                evm_chain: None,
                asset_type: None,
                address: Some("0x6B175474E89094C44Da98b954EedeAC495271d0F".to_string()),
                limit: 25,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(result.iter().any(|entry| {
            entry.get("identifier").and_then(|v| v.as_str())
                == Some("eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F")
        }));
    }

    #[tokio::test]
    async fn test_search_hyperliquid_token_by_symbol_and_address() {
        let (state, _tmp_dirs) = create_test_state().await;
        add_hyperliquid_token(&state).await;

        let (status, body) = call_search(
            state.clone(),
            AssetsLevenshteinSearch {
                value: Some("FXTRSYM".to_string()),
                evm_chain: None,
                asset_type: Some("hyperliquid token".to_string()),
                address: None,
                limit: 25,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(result.iter().any(|entry| {
            entry.get("identifier").and_then(|v| v.as_str())
                == Some("hyperc:0xdeadbeefdeadbeefdeadbeefdeadbeef")
                && entry.get("asset_type").and_then(|v| v.as_str()) == Some("hyperliquid token")
        }));

        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: None,
                evm_chain: None,
                asset_type: None,
                address: Some("0xDEADBEEFDEADBEEFDEADBEEFDEADBEEF".to_string()),
                limit: 25,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(result.iter().any(|entry| {
            entry.get("identifier").and_then(|v| v.as_str())
                == Some("hyperc:0xdeadbeefdeadbeefdeadbeefdeadbeef")
        }));
    }

    #[tokio::test]
    async fn test_search_assets_includes_nfts_when_requested() {
        let (state, _tmp_dirs) = create_test_state().await;
        {
            let conn = state.globaldb.conn.lock().await;
            conn.execute(
                "INSERT OR IGNORE INTO assets(identifier, name, type) VALUES (?, ?, ?)",
                rusqlite::params!["edge_nft_asset", "edge nft", "B"],
            )
            .unwrap();
            conn.execute(
                "INSERT OR IGNORE INTO common_asset_details(identifier, symbol) VALUES(?, ?)",
                rusqlite::params!["edge_nft_asset", "EDGE"],
            )
            .unwrap();
        }
        {
            let userdb = state.userdb.read().await;
            let client = userdb.client.as_ref().unwrap();
            client
                .conn(|conn| {
                    conn.execute(
                        "INSERT OR IGNORE INTO assets(identifier) VALUES (?), (?)",
                        rusqlite::params!["_nft_edge_case", "USD"],
                    )?;
                    conn.execute(
                        "INSERT OR IGNORE INTO blockchain_accounts(blockchain, account) VALUES (?, ?)",
                        rusqlite::params!["ETH", "0x1234567890123456789012345678901234567890"],
                    )?;
                    conn.execute(
                        "INSERT INTO nfts(identifier, name, last_price, last_price_asset, manual_price, is_lp, collection_name, usd_price, owner_address)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        rusqlite::params![
                            "_nft_edge_case",
                            "edge nft",
                            "0",
                            "USD",
                            "0",
                            "0",
                            "edge collection",
                            "0",
                            "0x1234567890123456789012345678901234567890",
                        ],
                    )?;
                    Ok(())
                })
                .await
                .unwrap();
        }

        let (status, body) = call_search(
            state.clone(),
            AssetsLevenshteinSearch {
                value: Some("edge nft".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: 50,
                nft_handling: NftHandling::Include,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(result.iter().any(|entry| {
            entry.get("asset_type").and_then(|v| v.as_str()) == Some("nft")
                && entry.get("identifier").and_then(|v| v.as_str()) == Some("_nft_edge_case")
        }));
        assert!(result
            .iter()
            .any(|entry| { entry.get("asset_type").and_then(|v| v.as_str()) != Some("nft") }));

        // show_only keeps the nfts and drops the assets that shared the result above. Filtering
        // that response would not do: both sets are ranked into one bounded heap, so an asset
        // ranking better than an nft can push it out before the caller ever sees it.
        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("edge nft".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: 50,
                nft_handling: NftHandling::ShowOnly,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(!result.is_empty());
        assert!(result
            .iter()
            .all(|entry| { entry.get("asset_type").and_then(|v| v.as_str()) == Some("nft") }));
    }

    #[tokio::test]
    async fn test_search_assets_does_not_fail_when_candidates_exceed_sql_limit() {
        let (state, _tmp_dirs) = create_test_state().await;
        {
            let conn = state.globaldb.conn.lock().await;
            for index in 0..1200 {
                let identifier = format!("bulk_asset_{index}");
                let name = format!("edgebulk asset {index}");
                conn.execute(
                    "INSERT OR IGNORE INTO assets(identifier, name, type) VALUES (?, ?, ?)",
                    rusqlite::params![identifier, name, "B"],
                )
                .unwrap();
            }
        }

        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("edgebulk".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: 10,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert_eq!(result.len(), 10);
    }

    #[tokio::test]
    async fn test_search_assets_prioritizes_fiat_then_native_tokens() {
        let (state, _tmp_dirs) = create_test_state().await;
        {
            let conn = state.globaldb.conn.lock().await;
            conn.execute(
                "UPDATE assets SET name='edgeprio' WHERE identifier='EUR'",
                rusqlite::params![],
            )
            .unwrap();
            conn.execute(
                "UPDATE assets SET name='edgeprio' WHERE identifier='ETH'",
                rusqlite::params![],
            )
            .unwrap();
            conn.execute(
                "INSERT OR IGNORE INTO assets(identifier, name, type) VALUES (?, ?, ?)",
                rusqlite::params!["edgeprio_non_native", "edgeprio", "B"],
            )
            .unwrap();
            conn.execute(
                "INSERT OR IGNORE INTO common_asset_details(identifier, symbol) VALUES(?, ?)",
                rusqlite::params!["edgeprio_non_native", "EPN"],
            )
            .unwrap();
        }

        let (status, body) = call_search(
            state,
            AssetsLevenshteinSearch {
                value: Some("edgeprio".to_string()),
                evm_chain: None,
                asset_type: None,
                address: None,
                limit: 10,
                nft_handling: NftHandling::Exclude,
            },
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body.get("result").and_then(|v| v.as_array()).unwrap();
        assert!(!result.is_empty());
        assert_eq!(
            result[0].get("identifier").and_then(|v| v.as_str()),
            Some("EUR")
        );

        let eth_pos = result
            .iter()
            .position(|entry| entry.get("identifier").and_then(|v| v.as_str()) == Some("ETH"))
            .unwrap();
        let non_native_pos = result
            .iter()
            .position(|entry| {
                entry.get("identifier").and_then(|v| v.as_str()) == Some("edgeprio_non_native")
            })
            .unwrap();
        assert!(eth_pos < non_native_pos);
    }

    const SPAM_TOKEN_IDENTIFIER: &str = "eip155:1/erc20:0x1111111111111111111111111111111111111111";
    const SPAM_TX_HASH: &str = "0x000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";

    async fn add_spam_token(state: &Arc<AppState>, identifier: &str, decimals: i64) {
        let address = identifier.rsplit(':').next().unwrap();
        let conn = state.globaldb.conn.lock().await;
        conn.execute(
            "INSERT OR REPLACE INTO assets(identifier, name, type) VALUES (?, ?, ?)",
            rusqlite::params![
                identifier,
                "Test Token",
                AssetType::EvmToken.serialize_for_db(),
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT OR REPLACE INTO common_asset_details(identifier, symbol) VALUES (?, ?)",
            rusqlite::params![identifier, "TST"],
        )
        .unwrap();
        conn.execute(
            "INSERT OR REPLACE INTO evm_tokens(identifier, token_kind, chain, address, decimals)
             VALUES (?, ?, ?, ?, ?)",
            rusqlite::params![identifier, "A", 1, address, decimals],
        )
        .unwrap();
    }

    async fn add_spam_receipt(state: &Arc<AppState>) {
        let userdb = state.userdb.read().await;
        let client = userdb.client.as_ref().unwrap();
        client
            .conn(|conn| {
                let tx_hash = (0..32).map(|i| i as u8).collect::<Vec<u8>>();
                conn.execute(
                    "INSERT INTO evm_transactions(
                        identifier, tx_hash, chain_id, timestamp, block_number, from_address,
                        to_address, value, gas, gas_price, gas_used, input_data, nonce
                     ) VALUES (1, ?, 1, 1, 1, '0xfrom', NULL, '0', '0', '0', '0', X'', 0)",
                    rusqlite::params![tx_hash],
                )?;
                conn.execute(
                    "INSERT INTO evmtx_receipts(tx_id, contract_address, status, type)
                     VALUES (1, NULL, 1, 2)",
                    [],
                )?;
                conn.execute(
                    "INSERT INTO evmtx_receipt_logs(identifier, tx_id, log_index, data, address)
                     VALUES (1, 1, 0, ?, '0x1111111111111111111111111111111111111111')",
                    rusqlite::params![vec![0_u8; 32]],
                )?;
                Ok(())
            })
            .await
            .unwrap();
    }

    async fn call_predictions(
        state: Arc<AppState>,
        entries: Vec<(String, Option<String>)>,
    ) -> (StatusCode, JsonValue) {
        use crate::api::schemas::assets::SpamPredictionEntry;

        let payload = SpamPredictionsRequest {
            tokens: entries
                .into_iter()
                .map(|(identifier, tx_reference)| SpamPredictionEntry {
                    identifier,
                    tx_reference,
                })
                .collect(),
        };
        let response = get_spam_predictions(State(state), Json(payload))
            .await
            .into_response();
        let status = response.status();
        let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        (status, serde_json::from_slice(&bytes).unwrap())
    }

    #[tokio::test]
    async fn test_spam_predict_returns_estimate_and_null_for_unknown_asset() {
        let (state, _tmp_dirs) = create_test_state().await;
        add_spam_token(&state, SPAM_TOKEN_IDENTIFIER, 18).await;
        add_spam_receipt(&state).await;

        let (status, body) = call_predictions(
            state,
            vec![
                (
                    SPAM_TOKEN_IDENTIFIER.to_string(),
                    Some(SPAM_TX_HASH.to_string()),
                ),
                ("not_an_asset".to_string(), None),
            ],
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        let result = body
            .get("result")
            .and_then(|value| value.as_object())
            .unwrap();

        let prediction = result
            .get(SPAM_TOKEN_IDENTIFIER)
            .expect("known token must have a prediction");
        assert!(prediction.get("spam_probability").unwrap().is_number());
        assert!(prediction.get("flagged").unwrap().is_boolean());
        assert!(prediction.get("threshold").unwrap().is_number());
        assert!(prediction.get("observed_signals").unwrap().is_array());
        assert!(prediction.get("model_reasons").unwrap().is_array());
        assert!(
            prediction["observed_signals"]
                .as_array()
                .unwrap()
                .contains(&serde_json::json!({
                    "field": "context",
                    "code": "max_token_transfers",
                    "value": 0.0,
                })),
            "the receipt context must reach the model as a structured signal"
        );

        assert!(result
            .get("not_an_asset")
            .expect("unknown token must keep its row")
            .is_null());
    }

    #[tokio::test]
    async fn test_spam_predict_without_receipt_context_still_predicts() {
        let (state, _tmp_dirs) = create_test_state().await;
        add_spam_token(&state, SPAM_TOKEN_IDENTIFIER, 18).await;

        let (status, body) =
            call_predictions(state, vec![(SPAM_TOKEN_IDENTIFIER.to_string(), None)]).await;

        assert_eq!(status, StatusCode::OK);
        assert!(body["result"][SPAM_TOKEN_IDENTIFIER]["spam_probability"].is_number());
    }

    #[tokio::test]
    async fn test_spam_predict_unreadable_token_is_null_without_failing_the_batch() {
        let (state, _tmp_dirs) = create_test_state().await;
        add_spam_token(&state, SPAM_TOKEN_IDENTIFIER, 18).await;
        let broken = "eip155:1/erc20:0x2222222222222222222222222222222222222222";
        add_spam_token(&state, broken, -1).await;

        let (status, body) = call_predictions(
            state,
            vec![
                (SPAM_TOKEN_IDENTIFIER.to_string(), None),
                (broken.to_string(), None),
            ],
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert!(body["result"][SPAM_TOKEN_IDENTIFIER]["spam_probability"].is_number());
        assert!(body["result"][broken].is_null());
    }

    #[tokio::test]
    async fn test_spam_predict_returns_null_when_name_and_symbol_are_missing_or_identifier() {
        let (state, _tmp_dirs) = create_test_state().await;
        let id_as_name = "eip155:146/erc20:0x0555E30da8f98308EdB960aa94C0Db47230d2B9c";
        let empty_both = "eip155:1/erc20:0x48A0ED83E4F24f864b40dD8E6d134B480451fC48";
        let chain_addr_name = "eip155:1/erc20:0x8EEE54d3D9a85123985A17EcF47aF939E12B72bD";
        let symbol_only = "eip155:1/erc20:0xfFED56a180f23fD32Bc6A1d8d3c09c283aB594A8";

        {
            let conn = state.globaldb.conn.lock().await;
            let token_type = AssetType::EvmToken.serialize_for_db();
            for (ident, chain, name, symbol) in [
                (id_as_name, 146, id_as_name, None),
                (empty_both, 1, "", Some("")),
                (
                    chain_addr_name,
                    1,
                    "1:0x8EEE54d3D9a85123985A17EcF47aF939E12B72bD",
                    None,
                ),
                (symbol_only, 1, "", Some("FL")),
            ] {
                let address = ident.rsplit(':').next().unwrap();
                conn.execute(
                    "INSERT OR REPLACE INTO assets(identifier, name, type) VALUES (?, ?, ?)",
                    rusqlite::params![ident, name, token_type],
                )
                .unwrap();
                if let Some(symbol) = symbol {
                    conn.execute(
                        "INSERT OR REPLACE INTO common_asset_details(identifier, symbol) VALUES (?, ?)",
                        rusqlite::params![ident, symbol],
                    )
                    .unwrap();
                }
                conn.execute(
                    "INSERT OR REPLACE INTO evm_tokens(identifier, token_kind, chain, address, decimals)
                     VALUES (?, ?, ?, ?, ?)",
                    rusqlite::params![ident, "A", chain, address, 18],
                )
                .unwrap();
            }
        }

        let (status, body) = call_predictions(
            state,
            vec![
                (id_as_name.to_string(), None),
                (empty_both.to_string(), None),
                (chain_addr_name.to_string(), None),
                (symbol_only.to_string(), None),
            ],
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        assert!(body["result"][id_as_name].is_null());
        assert!(body["result"][empty_both].is_null());
        assert!(body["result"][chain_addr_name].is_null());
        assert!(body["result"][symbol_only]["spam_probability"].is_number());
        assert_eq!(body["result"][symbol_only]["flagged"], false);
    }

    #[tokio::test]
    async fn test_spam_predict_rejects_empty_and_oversized_batches() {
        let (state, _tmp_dirs) = create_test_state().await;

        let (status, body) = call_predictions(state.clone(), vec![]).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert!(body.get("result").unwrap().is_null());

        let entries = (0..=MAX_SPAM_PREDICTION_BATCH_SIZE)
            .map(|index| (format!("asset_{index}"), None))
            .collect();
        let (status, _body) = call_predictions(state, entries).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
    }

    #[tokio::test]
    async fn test_spam_predict_rejects_empty_fields() {
        let (state, _tmp_dirs) = create_test_state().await;

        let (status, _body) = call_predictions(state.clone(), vec![(String::new(), None)]).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);

        let (status, _body) = call_predictions(
            state,
            vec![(SPAM_TOKEN_IDENTIFIER.to_string(), Some(String::new()))],
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
    }

    #[tokio::test]
    async fn test_spam_predict_flags_link_and_dai_impersonations_without_flagging_members() {
        let (state, _tmp_dirs) = create_test_state().await;
        let fake_link = "eip155:1/erc20:0x213B67b2b7a0Bfa1b6dCF99C1BD0768b9D96A5f9";
        let fake_dai_1 = "eip155:1/erc20:0x6DE67a4274a6b1d4FEEd6C749e6F58D350A703b7";
        let fake_dai_2 = "eip155:1/erc20:0x6018F419d314483fe725B5833B8D80d9E43770B6";
        let real_link = "eip155:1/erc20:0x514910771AF9Ca656af840dff83E8264EcF986CA";
        let real_dai = "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F";

        {
            let conn = state.globaldb.conn.lock().await;
            let token_type = AssetType::EvmToken.serialize_for_db();
            for (ident, name, symbol) in [
                (fake_link, "ChainLink Token", "LINK"),
                (fake_dai_1, "Dai Stablecoin", "DAI"),
                (fake_dai_2, "Dai Stablecoin", "DAI"),
            ] {
                let address = ident.rsplit(':').next().unwrap();
                conn.execute(
                    "INSERT OR REPLACE INTO assets(identifier, name, type) VALUES (?, ?, ?)",
                    rusqlite::params![ident, name, token_type],
                )
                .unwrap();
                conn.execute(
                    "INSERT OR REPLACE INTO common_asset_details(identifier, symbol) VALUES (?, ?)",
                    rusqlite::params![ident, symbol],
                )
                .unwrap();
                conn.execute(
                    "INSERT OR REPLACE INTO evm_tokens(identifier, token_kind, chain, address, decimals)
                     VALUES (?, 'A', 1, ?, 18)",
                    rusqlite::params![ident, address],
                )
                .unwrap();
            }
        }

        let (status, body) = call_predictions(
            state,
            vec![
                (fake_link.to_string(), None),
                (fake_dai_1.to_string(), None),
                (fake_dai_2.to_string(), None),
                (real_link.to_string(), None),
                (real_dai.to_string(), None),
            ],
        )
        .await;

        assert_eq!(status, StatusCode::OK);
        for fake in [fake_link, fake_dai_1, fake_dai_2] {
            let prediction = &body["result"][fake];
            assert_eq!(
                prediction["flagged"], true,
                "expected {fake} to be flagged: {prediction}"
            );
            let signals = prediction["observed_signals"].as_array().unwrap();
            assert!(signals.contains(&serde_json::json!({
                "field": "context",
                "code": "collection_symbol_conflict",
            })));
            assert!(signals.contains(&serde_json::json!({
                "field": "context",
                "code": "collection_name_conflict",
            })));
        }
        for real in [real_link, real_dai] {
            let prediction = &body["result"][real];
            assert_eq!(
                prediction["flagged"], false,
                "expected real {real} not to be flagged: {prediction}"
            );
        }
    }
}
