use std::collections::{BinaryHeap, HashMap, HashSet};
use std::sync::Arc;

use axum::{extract::Json, extract::State, http::StatusCode, response::IntoResponse};
use rusqlite::types::Value;
use serde::Serialize;
use serde_json::{json, Map as JsonMap, Value as JsonValue};
use strsim::levenshtein;

use crate::api::schemas::assets::{
    AssetsAllRequest, AssetsIdentifier, AssetsLevenshteinSearch, IgnoredAssetsHandling,
    NftHandling, SpamPredictionsRequest,
};
use crate::api::utils::ApiResponse;
use crate::api::AppState;
use crate::blockchain::utils::{is_valid_solana_address, to_checksum_address};
use crate::blockchain::SupportedBlockchain;
use crate::database::sql_utils::escape_like_pattern;
use crate::database::user_db::{NftData, ReceiptContextRequest};
use crate::globaldb::{AssetMappings, CollectionInfo};
use crate::spam_detection::{predict_spam, SpamPrediction, SpamRecord};
use crate::types::{AssetType, ChainID, TokenKind};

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

#[derive(Serialize)]
pub struct AssetsAllResponse {
    pub entries: Vec<JsonValue>,
    pub entries_found: usize,
    pub entries_total: usize,
    pub entries_limit: i32,
}

fn bad_assets_all_request(message: impl Into<String>) -> axum::response::Response {
    (
        StatusCode::BAD_REQUEST,
        Json(ApiResponse::<AssetsAllResponse> {
            result: None,
            message: message.into(),
        }),
    )
        .into_response()
}

const ALLOWED_ORDER_BY_ATTRIBUTES: &[&str] = &[
    "identifier",
    "type",
    "address",
    "decimals",
    "name",
    "symbol",
    "started",
    "forked",
    "swapped_for",
    "coingecko",
    "cryptocompare",
    "protocol",
    "chain",
    "token_kind",
    "notes",
    "custom_asset_type",
];

fn is_valid_order_by_attribute(attribute: &str) -> bool {
    ALLOWED_ORDER_BY_ATTRIBUTES.contains(&attribute)
}

fn parse_decimal_scaled(raw: &str) -> Result<(i128, u32), String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(format!("Invalid decimal weight: {raw}"));
    }
    let (negative, unsigned) = if let Some(rest) = trimmed.strip_prefix('-') {
        (true, rest)
    } else if let Some(rest) = trimmed.strip_prefix('+') {
        (false, rest)
    } else {
        (false, trimmed)
    };
    let mut parts = unsigned.split('.');
    let int_part = parts.next().unwrap_or("");
    let frac_part = parts.next().unwrap_or("");
    if parts.next().is_some()
        || (int_part.is_empty() && frac_part.is_empty())
        || !int_part.bytes().all(|b| b.is_ascii_digit())
        || !frac_part.bytes().all(|b| b.is_ascii_digit())
    {
        return Err(format!("Invalid decimal weight: {raw}"));
    }
    let scale = u32::try_from(frac_part.len())
        .map_err(|_| format!("Decimal weight precision overflow: {raw}"))?;
    let mut combined = String::with_capacity(int_part.len() + frac_part.len());
    combined.push_str(int_part);
    combined.push_str(frac_part);
    let magnitude: i128 = combined
        .parse()
        .map_err(|e| format!("Invalid decimal weight {raw}: {e}"))?;
    Ok((if negative { -magnitude } else { magnitude }, scale))
}

fn format_scaled_percentage(scaled_weight: i128, scale: u32) -> Result<String, String> {
    let pct_scaled = scaled_weight
        .checked_mul(100)
        .ok_or_else(|| "Underlying token weight percentage overflow".to_string())?;
    if scale == 0 {
        return Ok(pct_scaled.to_string());
    }
    let sign = if pct_scaled < 0 { "-" } else { "" };
    let abs = pct_scaled.unsigned_abs();
    let denom = 10_u128
        .checked_pow(scale)
        .ok_or_else(|| "Underlying token weight scale overflow".to_string())?;
    let int_part = abs / denom;
    let frac_part = abs % denom;
    if frac_part == 0 {
        return Ok(format!("{sign}{int_part}"));
    }
    let frac_str = format!("{frac_part:0width$}", width = scale as usize);
    let trimmed_frac = frac_str.trim_end_matches('0');
    Ok(format!("{sign}{int_part}.{trimmed_frac}"))
}

fn read_all_asset_row(row: &rusqlite::Row<'_>) -> Result<RawAllAssetRow, String> {
    Ok(RawAllAssetRow {
        identifier: row.get(0).map_err(|e| e.to_string())?,
        asset_type_db: row.get(1).map_err(|e| e.to_string())?,
        address: row.get(2).map_err(|e| e.to_string())?,
        decimals: row.get(3).map_err(|e| e.to_string())?,
        name: row.get(4).map_err(|e| e.to_string())?,
        symbol: row.get(5).map_err(|e| e.to_string())?,
        started: row.get(6).map_err(|e| e.to_string())?,
        forked: row.get(7).map_err(|e| e.to_string())?,
        swapped_for: row.get(8).map_err(|e| e.to_string())?,
        coingecko: row.get(9).map_err(|e| e.to_string())?,
        cryptocompare: row.get(10).map_err(|e| e.to_string())?,
        protocol: row.get(11).map_err(|e| e.to_string())?,
        chain: row.get(12).map_err(|e| e.to_string())?,
        token_kind: row.get(13).map_err(|e| e.to_string())?,
        notes: row.get(14).map_err(|e| e.to_string())?,
        custom_asset_type: row.get(15).map_err(|e| e.to_string())?,
    })
}

fn tokenid_to_collectible_id(identifier: &str) -> Option<&str> {
    if !identifier.contains("erc721") {
        return None;
    }
    let parts: Vec<&str> = identifier.split('/').collect();
    if parts.len() != 3 {
        return None;
    }
    Some(parts[2])
}

struct RawAllAssetRow {
    identifier: String,
    asset_type_db: String,
    address: Option<String>,
    decimals: Option<i64>,
    name: Option<String>,
    symbol: Option<String>,
    started: Option<i64>,
    forked: Option<String>,
    swapped_for: Option<String>,
    coingecko: Option<String>,
    cryptocompare: Option<String>,
    protocol: Option<String>,
    chain: Option<u32>,
    token_kind: Option<String>,
    notes: Option<String>,
    custom_asset_type: Option<String>,
}

pub async fn query_all_assets(
    State(state): State<Arc<AppState>>,
    Json(payload): Json<AssetsAllRequest>,
) -> impl IntoResponse {
    match (&payload.order_by_attributes, &payload.ascending) {
        (Some(_), None) | (None, Some(_)) => {
            return bad_assets_all_request(
                "order_by_attributes and ascending have to be both null or have a value",
            );
        }
        (Some(attrs), Some(asc)) => {
            if attrs.len() != asc.len() {
                return bad_assets_all_request(
                    "order_by_attributes and ascending don't have the same length",
                );
            }
            if attrs.len() > 1 {
                return bad_assets_all_request("Multiple fields ordering is not allowed.");
            }
            for attr in attrs {
                if !is_valid_order_by_attribute(attr) {
                    return bad_assets_all_request(format!(
                        "Unsupported value {attr} for order_by_attributes"
                    ));
                }
            }
        }
        (None, None) => {}
    }

    let asset_type = match payload.asset_type.as_deref() {
        Some(raw) => match AssetType::from_name(raw) {
            Some(at) => Some(at),
            None => return bad_assets_all_request(format!("Invalid asset_type: {raw}")),
        },
        None => None,
    };

    if let Some(ref flag) = payload.asset_flag {
        if flag != "rebasing" {
            return bad_assets_all_request(format!("Invalid asset_flag: {flag}"));
        }
    }

    let chain_id = match payload.evm_chain.as_deref() {
        Some(raw) => match ChainID::from_name(raw) {
            Some(c) => Some(c),
            None => return bad_assets_all_request(format!("Invalid evm_chain: {raw}")),
        },
        None => None,
    };

    if chain_id.is_some() && !matches!(asset_type, None | Some(AssetType::EvmToken)) {
        return bad_assets_all_request(
            "Filtering by evm_chain is only supported for evm tokens",
        );
    }

    let normalized_address = match payload.address.as_deref() {
        Some(addr) => {
            if is_hyperliquid_token_address(addr) {
                Some(addr.to_ascii_lowercase())
            } else if is_valid_solana_address(addr) {
                Some(addr.to_string())
            } else if let Some(checksummed) = to_checksum_address(addr) {
                Some(checksummed)
            } else {
                return bad_assets_all_request(format!(
                    "Given value {addr} is not a valid EVM, Solana, or Hyperliquid Core token address"
                ));
            }
        }
        None => None,
    };

    let ignored_assets: HashSet<String> =
        if payload.ignored_assets_handling == IgnoredAssetsHandling::None {
            HashSet::new()
        } else {
            let userdb = state.userdb.read().await;
            match userdb.get_ignored_assets(false).await {
                Ok(set) => set,
                Err(err) => {
                    log::error!("Failed to query ignored assets: {}", err);
                    return bad_assets_all_request(format!(
                        "Failed to query ignored assets due to {err}"
                    ));
                }
            }
        };

    let order_col = payload
        .order_by_attributes
        .as_ref()
        .and_then(|v| v.first())
        .map(String::as_str)
        .unwrap_or("name");
    let order_dir = if payload
        .ascending
        .as_ref()
        .and_then(|v| v.first())
        .copied()
        .unwrap_or(true)
    {
        "ASC"
    } else {
        "DESC"
    };

    let mut conditions: Vec<String> = Vec::new();
    let mut bindings: Vec<Value> = Vec::new();
    let mut join_clause = String::new();

    if let Some(ref flag) = payload.asset_flag {
        join_clause = "INNER JOIN asset_flags AS AF USING(identifier) ".to_string();
        conditions.push("AF.flag = ?".to_string());
        bindings.push(Value::Text(flag.clone()));
    }
    if let Some(ref name) = payload.name {
        conditions.push("name LIKE ? ESCAPE '\\'".to_string());
        bindings.push(Value::Text(format!("%{}%", escape_like_pattern(name))));
    }
    if let Some(ref symbol) = payload.symbol {
        conditions.push("symbol LIKE ? ESCAPE '\\'".to_string());
        bindings.push(Value::Text(format!("%{}%", escape_like_pattern(symbol))));
    }
    if let Some(at) = asset_type {
        conditions.push("type = ?".to_string());
        bindings.push(Value::Text(at.serialize_for_db()));
    }
    if let Some(ref ids) = payload.identifiers {
        if ids.is_empty() {
            conditions.push("1 = 0".to_string());
        } else {
            let placeholders = std::iter::repeat_n("?", ids.len())
                .collect::<Vec<_>>()
                .join(",");
            conditions.push(format!("identifier IN ({placeholders})"));
            for id in ids {
                bindings.push(Value::Text(id.clone()));
            }
        }
    }
    if payload.show_user_owned_assets_only {
        conditions.push("identifier IN (SELECT asset_id FROM user_owned_assets)".to_string());
    }
    if let Some(cid) = chain_id {
        conditions.push("chain = ?".to_string());
        bindings.push(Value::Integer(cid as u32 as i64));
    }
    if let Some(ref addr) = normalized_address {
        conditions.push("address = ?".to_string());
        bindings.push(Value::Text(addr.clone()));
    }
    if payload.show_whitelisted_assets_only {
        conditions.push(
            "identifier IN (SELECT value FROM general_cache WHERE key='SPAM_ASSET_FALSE_POSITIVE')"
                .to_string(),
        );
    }

    let where_clause = if conditions.is_empty() {
        String::new()
    } else {
        format!("WHERE {} ", conditions.join(" AND "))
    };

    let parent_query = "
        SELECT A.identifier AS identifier, A.type,
        COALESCE(B.address, S.address, H.address) AS address,
        COALESCE(B.decimals, S.decimals, H.decimals) AS decimals,
        A.name, C.symbol, C.started, C.forked, C.swapped_for, C.coingecko, C.cryptocompare,
        COALESCE(B.protocol, S.protocol) AS protocol,
        B.chain,
        COALESCE(B.token_kind, S.token_kind) AS token_kind,
        D.notes, D.type AS custom_asset_type
        FROM assets as A
        LEFT JOIN common_asset_details AS C ON C.identifier = A.identifier
        LEFT JOIN evm_tokens as B ON B.identifier = A.identifier
        LEFT JOIN custom_assets as D ON D.identifier = A.identifier
        LEFT JOIN solana_tokens as S ON S.identifier = A.identifier
        LEFT JOIN hyperliquid_tokens as H ON H.identifier = A.identifier
    ";

    let full_query = format!(
        "SELECT * FROM ({parent_query}) {join_clause}{where_clause}ORDER BY {order_col} COLLATE NOCASE {order_dir}"
    );
    let levenshtein_term = payload
        .name
        .as_deref()
        .or(payload.symbol.as_deref())
        .map(str::to_lowercase);
    let offset = payload.offset.unwrap_or(0);
    let limit = payload.limit;

    let db_result: Result<(Vec<JsonValue>, usize, usize), String> = (|| async {
        let (rebasing_ids, entries_total, page_rows, entries_found) =
            if let Some(term) = levenshtein_term {
                let (rebasing_ids, entries_total, mut raw_rows) = {
                    let conn = state.globaldb.conn.lock().await;

                    let mut rebasing_ids: HashSet<String> = HashSet::new();
                    {
                        let mut stmt = conn
                            .prepare("SELECT identifier FROM asset_flags WHERE flag='rebasing'")
                            .map_err(|e| e.to_string())?;
                        let mut rows = stmt.query([]).map_err(|e| e.to_string())?;
                        while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                            rebasing_ids
                                .insert(row.get::<_, String>(0).map_err(|e| e.to_string())?);
                        }
                    }

                    let entries_total: usize = conn
                        .query_row("SELECT COUNT(*) FROM assets", [], |row| {
                            row.get::<_, i64>(0)
                        })
                        .map_err(|e| e.to_string())?
                        .max(0) as usize;

                    let mut raw_rows: Vec<RawAllAssetRow> = Vec::new();
                    {
                        let mut stmt = conn.prepare(&full_query).map_err(|e| e.to_string())?;
                        let mut rows = stmt
                            .query(rusqlite::params_from_iter(bindings.iter()))
                            .map_err(|e| e.to_string())?;
                        while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                            raw_rows.push(read_all_asset_row(row)?);
                        }
                    }

                    (rebasing_ids, entries_total, raw_rows)
                };

                // Perform Levenshtein ranking and ignored-asset filtering after releasing the
                // globaldb lock so concurrent readers are not blocked.
                raw_rows.sort_by_key(|r| {
                    let name_l = r.name.as_deref().unwrap_or("").to_lowercase();
                    let symbol_l = r.symbol.as_deref().unwrap_or("").to_lowercase();
                    levenshtein(&term, &name_l).min(levenshtein(&term, &symbol_l))
                });

                let filtered_rows: Vec<RawAllAssetRow> = raw_rows
                    .into_iter()
                    .filter(|r| match payload.ignored_assets_handling {
                        IgnoredAssetsHandling::None => true,
                        IgnoredAssetsHandling::Exclude => !ignored_assets.contains(&r.identifier),
                        IgnoredAssetsHandling::ShowOnly => ignored_assets.contains(&r.identifier),
                    })
                    .collect();

                let entries_found = filtered_rows.len();
                let page_rows: Vec<RawAllAssetRow> = filtered_rows
                    .into_iter()
                    .skip(offset)
                    .take(limit.unwrap_or(usize::MAX))
                    .collect();
                (rebasing_ids, entries_total, page_rows, entries_found)
            } else {
                let conn = state.globaldb.conn.lock().await;

                let mut rebasing_ids: HashSet<String> = HashSet::new();
                {
                    let mut stmt = conn
                        .prepare("SELECT identifier FROM asset_flags WHERE flag='rebasing'")
                        .map_err(|e| e.to_string())?;
                    let mut rows = stmt.query([]).map_err(|e| e.to_string())?;
                    while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                        rebasing_ids.insert(row.get::<_, String>(0).map_err(|e| e.to_string())?);
                    }
                }

                let entries_total: usize = conn
                    .query_row("SELECT COUNT(*) FROM assets", [], |row| {
                        row.get::<_, i64>(0)
                    })
                    .map_err(|e| e.to_string())?
                    .max(0) as usize;

                if payload.ignored_assets_handling == IgnoredAssetsHandling::None {
                    let count_query =
                        format!("SELECT COUNT(*) FROM ({parent_query}) {join_clause}{where_clause}");
                    let entries_found: usize = conn
                        .query_row(
                            &count_query,
                            rusqlite::params_from_iter(bindings.iter()),
                            |row| row.get::<_, i64>(0),
                        )
                        .map_err(|e| e.to_string())?
                        .max(0) as usize;

                    let mut paged_query = full_query.clone();
                    let mut paged_bindings = bindings.clone();
                    if let Some(lim) = limit {
                        paged_query.push_str(" LIMIT ? OFFSET ?");
                        paged_bindings.push(Value::Integer(
                            i64::try_from(lim).unwrap_or(i64::MAX),
                        ));
                        paged_bindings.push(Value::Integer(
                            i64::try_from(offset).unwrap_or(i64::MAX),
                        ));
                    } else if offset > 0 {
                        paged_query.push_str(" LIMIT -1 OFFSET ?");
                        paged_bindings.push(Value::Integer(
                            i64::try_from(offset).unwrap_or(i64::MAX),
                        ));
                    }

                    let mut page_rows: Vec<RawAllAssetRow> = Vec::new();
                    {
                        let mut stmt = conn.prepare(&paged_query).map_err(|e| e.to_string())?;
                        let mut rows = stmt
                            .query(rusqlite::params_from_iter(paged_bindings.iter()))
                            .map_err(|e| e.to_string())?;
                        while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                            page_rows.push(read_all_asset_row(row)?);
                        }
                    }

                    (rebasing_ids, entries_total, page_rows, entries_found)
                } else {
                    // Stop reading full rows once the requested page is filled, and count
                    // matching identifiers separately without ORDER BY.
                    let mut page_rows: Vec<RawAllAssetRow> = Vec::new();
                    let mut remaining_offset = offset;
                    if limit != Some(0) {
                        let mut stmt = conn.prepare(&full_query).map_err(|e| e.to_string())?;
                        let mut rows = stmt
                            .query(rusqlite::params_from_iter(bindings.iter()))
                            .map_err(|e| e.to_string())?;
                        while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                            let id: String = row.get(0).map_err(|e| e.to_string())?;
                            let keep = match payload.ignored_assets_handling {
                                IgnoredAssetsHandling::None => true,
                                IgnoredAssetsHandling::Exclude => !ignored_assets.contains(&id),
                                IgnoredAssetsHandling::ShowOnly => ignored_assets.contains(&id),
                            };
                            if !keep {
                                continue;
                            }
                            if remaining_offset > 0 {
                                remaining_offset -= 1;
                                continue;
                            }
                            page_rows.push(read_all_asset_row(row)?);
                            if let Some(lim) = limit {
                                if page_rows.len() >= lim {
                                    break;
                                }
                            }
                        }
                    }

                    let id_query = format!(
                        "SELECT identifier FROM ({parent_query}) {join_clause}{where_clause}"
                    );
                    let mut entries_found: usize = 0;
                    {
                        let mut stmt = conn.prepare(&id_query).map_err(|e| e.to_string())?;
                        let mut rows = stmt
                            .query(rusqlite::params_from_iter(bindings.iter()))
                            .map_err(|e| e.to_string())?;
                        while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                            let id: String = row.get(0).map_err(|e| e.to_string())?;
                            let keep = match payload.ignored_assets_handling {
                                IgnoredAssetsHandling::None => true,
                                IgnoredAssetsHandling::Exclude => !ignored_assets.contains(&id),
                                IgnoredAssetsHandling::ShowOnly => ignored_assets.contains(&id),
                            };
                            if keep {
                                entries_found += 1;
                            }
                        }
                    }

                    (rebasing_ids, entries_total, page_rows, entries_found)
                }
            };

        let mut entries: Vec<JsonValue> = Vec::new();
        let mut evm_identifiers: Vec<String> = Vec::new();
        let mut evm_indices: HashMap<String, usize> = HashMap::new();

        for row in page_rows {
            let asset_type = AssetType::deserialize_from_db(&row.asset_type_db)?;
            let mut map = JsonMap::new();
            map.insert("identifier".to_string(), json!(row.identifier));
            map.insert(
                "is_rebasing".to_string(),
                json!(rebasing_ids.contains(&row.identifier)),
            );
            map.insert("asset_type".to_string(), json!(asset_type.serialize()));
            map.insert("name".to_string(), json!(row.name));

            let insert_common = |m: &mut JsonMap<String, JsonValue>| {
                m.insert("symbol".to_string(), json!(row.symbol));
                m.insert("started".to_string(), json!(row.started));
                m.insert("swapped_for".to_string(), json!(row.swapped_for));
                m.insert("forked".to_string(), json!(row.forked));
                m.insert("cryptocompare".to_string(), json!(row.cryptocompare));
                m.insert("coingecko".to_string(), json!(row.coingecko));
            };

            match asset_type {
                AssetType::Fiat => {
                    map.insert("symbol".to_string(), json!(row.symbol));
                    map.insert("started".to_string(), json!(row.started));
                }
                AssetType::EvmToken => {
                    let chain_val = row
                        .chain
                        .ok_or_else(|| format!("Missing chain for EVM token {}", row.identifier))?;
                    let evm_chain = ChainID::deserialize_from_db(chain_val)?.to_name();
                    let kind_raw = row.token_kind.as_deref().ok_or_else(|| {
                        format!("Missing token_kind for EVM token {}", row.identifier)
                    })?;
                    let token_kind = TokenKind::deserialize_evm_from_db(kind_raw)?;
                    map.insert("address".to_string(), json!(row.address));
                    map.insert("evm_chain".to_string(), json!(evm_chain));
                    map.insert("token_kind".to_string(), json!(token_kind.serialize()));
                    map.insert("decimals".to_string(), json!(row.decimals));
                    map.insert("underlying_tokens".to_string(), JsonValue::Null);
                    map.insert("protocol".to_string(), json!(row.protocol));
                    insert_common(&mut map);
                    if token_kind == TokenKind::Erc721 {
                        map.insert(
                            "collectible_id".to_string(),
                            json!(tokenid_to_collectible_id(&row.identifier)),
                        );
                    }
                    evm_indices.insert(row.identifier.clone(), entries.len());
                    evm_identifiers.push(row.identifier);
                }
                AssetType::SolanaToken => {
                    let kind_raw = row.token_kind.as_deref().ok_or_else(|| {
                        format!("Missing token_kind for Solana token {}", row.identifier)
                    })?;
                    let token_kind = TokenKind::deserialize_solana_from_db(kind_raw)?;
                    map.insert("protocol".to_string(), json!(row.protocol));
                    map.insert("token_kind".to_string(), json!(token_kind.serialize()));
                    map.insert("address".to_string(), json!(row.address));
                    map.insert("decimals".to_string(), json!(row.decimals));
                    insert_common(&mut map);
                }
                AssetType::HyperliquidToken => {
                    map.insert("address".to_string(), json!(row.address));
                    map.insert("decimals".to_string(), json!(row.decimals));
                    insert_common(&mut map);
                }
                AssetType::CustomAsset => {
                    map.insert("notes".to_string(), json!(row.notes));
                    map.insert(
                        "custom_asset_type".to_string(),
                        json!(row.custom_asset_type),
                    );
                }
                _ if asset_type.is_crypto_asset() => {
                    insert_common(&mut map);
                }
                _ => {
                    return Err(format!(
                        "Unsupported AssetType {:?} found in the DB",
                        asset_type
                    ));
                }
            }

            entries.push(JsonValue::Object(map));
        }

        if !evm_identifiers.is_empty() {
            type ScaledDecimal = (i128, u32);
            type UnderlyingTokenEntry = (String, TokenKind, ScaledDecimal);
            let conn = state.globaldb.conn.lock().await;
            let mut underlying_map: HashMap<String, Vec<UnderlyingTokenEntry>> = HashMap::new();
            for chunk in evm_identifiers.chunks(SQLITE_SAFE_VARIABLE_LIMIT) {
                let placeholders = std::iter::repeat_n("?", chunk.len())
                    .collect::<Vec<_>>()
                    .join(",");
                let ut_query = format!(
                    "SELECT parent_token_entry, address, token_kind, weight FROM \
                     underlying_tokens_list LEFT JOIN evm_tokens ON \
                     underlying_tokens_list.identifier=evm_tokens.identifier \
                     WHERE parent_token_entry IN ({placeholders})"
                );
                let mut stmt = conn.prepare(&ut_query).map_err(|e| e.to_string())?;
                let mut rows = stmt
                    .query(rusqlite::params_from_iter(chunk.iter()))
                    .map_err(|e| e.to_string())?;
                while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                    let parent: String = row.get(0).map_err(|e| e.to_string())?;
                    let addr: String = row.get(1).map_err(|e| e.to_string())?;
                    let kind_raw: String = row.get(2).map_err(|e| e.to_string())?;
                    let weight_str: String = row.get(3).map_err(|e| e.to_string())?;
                    let token_kind = TokenKind::deserialize_evm_from_db(&kind_raw)?;
                    let weight = parse_decimal_scaled(&weight_str)?;
                    underlying_map
                        .entry(parent)
                        .or_default()
                        .push((addr, token_kind, weight));
                }
            }
            drop(conn);

            for (parent, tokens) in underlying_map {
                let max_scale = tokens.iter().map(|(_, _, (_, s))| *s).max().unwrap_or(0);
                let one_scaled = 10_i128
                    .checked_pow(max_scale)
                    .ok_or_else(|| "Underlying token weight scale overflow".to_string())?;
                let last_idx = tokens.len().saturating_sub(1);
                let mut weight_sum: i128 = 0;
                let mut serialized_tokens = Vec::with_capacity(tokens.len());
                for (idx, (addr, token_kind, (val, scale))) in tokens.into_iter().enumerate() {
                    let factor = 10_i128
                        .checked_pow(max_scale - scale)
                        .ok_or_else(|| "Underlying token weight scale overflow".to_string())?;
                    let scaled = val
                        .checked_mul(factor)
                        .ok_or_else(|| "Underlying token weight overflow".to_string())?;
                    let normalized = if idx == last_idx {
                        one_scaled - weight_sum
                    } else {
                        scaled
                    };
                    weight_sum = weight_sum
                        .checked_add(scaled)
                        .ok_or_else(|| "Underlying token weight sum overflow".to_string())?;
                    let weight_pct = format_scaled_percentage(normalized, max_scale)?;
                    serialized_tokens.push(json!({
                        "address": addr,
                        "token_kind": token_kind.serialize(),
                        "weight": weight_pct,
                    }));
                }
                if let Some(&entry_idx) = evm_indices.get(&parent) {
                    if let Some(obj) = entries[entry_idx].as_object_mut() {
                        obj.insert(
                            "underlying_tokens".to_string(),
                            JsonValue::Array(serialized_tokens),
                        );
                    }
                }
            }
        }

        Ok((entries, entries_found, entries_total))
    })()
    .await;

    match db_result {
        Ok((entries, entries_found, entries_total)) => (
            StatusCode::OK,
            Json(ApiResponse::<AssetsAllResponse> {
                result: Some(AssetsAllResponse {
                    entries,
                    entries_found,
                    entries_total,
                    entries_limit: -1,
                }),
                message: "".to_string(),
            }),
        )
            .into_response(),
        Err(e) => {
            log::error!("Failed to query all assets: {}", e);
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(ApiResponse::<AssetsAllResponse> {
                    result: None,
                    message: "Failed to query assets from database".to_string(),
                }),
            )
                .into_response()
        }
    }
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

    async fn call_query_all(
        state: Arc<AppState>,
        payload: AssetsAllRequest,
    ) -> (StatusCode, JsonValue) {
        let response = query_all_assets(State(state), Json(payload))
            .await
            .into_response();
        let status = response.status();
        let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        (status, serde_json::from_slice(&bytes).unwrap())
    }

    #[tokio::test]
    async fn test_query_all_assets_fiat_and_validation() {
        let (state, _dirs) = create_test_state().await;

        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                limit: Some(5),
                offset: Some(0),
                asset_type: Some("fiat".to_string()),
                order_by_attributes: Some(vec!["name".to_string()]),
                ascending: Some(vec![true]),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let entries = body["result"]["entries"].as_array().unwrap();
        assert!(!entries.is_empty());
        assert!(entries.len() <= 5);
        assert_eq!(body["result"]["entries_limit"], -1);
        for entry in entries {
            assert_eq!(entry["asset_type"], "fiat");
        }

        // Invalid evm_chain + asset_type combination
        let (status, _) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                asset_type: Some("fiat".to_string()),
                evm_chain: Some("ethereum".to_string()),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);

        // Mismatched order_by_attributes and ascending
        let (status, _) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                order_by_attributes: Some(vec!["name".to_string()]),
                ascending: None,
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);

        // Invalid address
        let (status, _) = call_query_all(
            state,
            AssetsAllRequest {
                address: Some("not-an-address".to_string()),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
    }

    #[tokio::test]
    async fn test_query_all_assets_levenshtein_ranking_and_pagination() {
        let (state, _dirs) = create_test_state().await;
        {
            let conn = state.globaldb.conn.lock().await;
            for (id, name, symbol) in [
                ("zztop-spam", "Asset Gamma", "MYZZTOPSPAM"),
                ("zztop-coin", "Asset Beta", "ZZTOPCOIN"),
                ("zztop-exact", "Asset Alpha", "ZZTOP"),
            ] {
                conn.execute(
                    "INSERT INTO assets(identifier, type, name) VALUES(?, 'B', ?)",
                    rusqlite::params![id, name],
                )
                .unwrap();
                conn.execute(
                    "INSERT INTO common_asset_details(identifier, symbol) VALUES(?, ?)",
                    rusqlite::params![id, symbol],
                )
                .unwrap();
            }
        }

        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                limit: Some(50),
                offset: Some(0),
                symbol: Some("zztop".to_string()),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let entries = body["result"]["entries"].as_array().unwrap();
        assert_eq!(entries.len(), 3);
        assert_eq!(body["result"]["entries_found"], 3);
        assert_eq!(entries[0]["identifier"], "zztop-exact");
        assert_eq!(entries[1]["identifier"], "zztop-coin");
        assert_eq!(entries[2]["identifier"], "zztop-spam");

        // Pagination stays contiguous under levenshtein ranking
        let (_, page1) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                limit: Some(2),
                offset: Some(0),
                symbol: Some("zztop".to_string()),
                ..Default::default()
            },
        )
        .await;
        let (_, page2) = call_query_all(
            state,
            AssetsAllRequest {
                limit: Some(2),
                offset: Some(2),
                symbol: Some("zztop".to_string()),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(page1["result"]["entries_found"], 3);
        assert_eq!(page1["result"]["entries"].as_array().unwrap().len(), 2);
        assert_eq!(page2["result"]["entries"].as_array().unwrap().len(), 1);
        assert_eq!(page2["result"]["entries"][0]["identifier"], "zztop-spam");
    }

    #[tokio::test]
    async fn test_query_all_assets_ignored_and_filters() {
        let (state, _dirs) = create_test_state().await;
        {
            let conn = state.globaldb.conn.lock().await;
            for (id, name, symbol) in [
                ("ign-1", "Ignored One", "IGN1"),
                ("ign-2", "Ignored Two", "IGN2"),
            ] {
                conn.execute(
                    "INSERT INTO assets(identifier, type, name) VALUES(?, 'B', ?)",
                    rusqlite::params![id, name],
                )
                .unwrap();
                conn.execute(
                    "INSERT INTO common_asset_details(identifier, symbol) VALUES(?, ?)",
                    rusqlite::params![id, symbol],
                )
                .unwrap();
            }
            conn.execute(
                "INSERT INTO asset_flags(identifier, flag) VALUES('ign-1', 'rebasing')",
                [],
            )
            .unwrap();
        }
        {
            let userdb = state.userdb.read().await;
            if let Some(client) = &userdb.client {
                client
                    .conn(|conn| {
                        conn.execute(
                            "INSERT INTO multisettings(name, value) VALUES('ignored_asset', 'ign-1')",
                            [],
                        )?;
                        Ok(())
                    })
                    .await
                    .unwrap();
            }
        }

        // Exclude ignored
        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                identifiers: Some(vec!["ign-1".to_string(), "ign-2".to_string()]),
                ignored_assets_handling: IgnoredAssetsHandling::Exclude,
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 1);
        assert_eq!(body["result"]["entries"][0]["identifier"], "ign-2");

        // Show only ignored + rebasing flag
        let (status, body) = call_query_all(
            state,
            AssetsAllRequest {
                identifiers: Some(vec!["ign-1".to_string(), "ign-2".to_string()]),
                ignored_assets_handling: IgnoredAssetsHandling::ShowOnly,
                asset_flag: Some("rebasing".to_string()),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 1);
        assert_eq!(body["result"]["entries"][0]["identifier"], "ign-1");
        assert_eq!(body["result"]["entries"][0]["is_rebasing"], true);
    }

    #[tokio::test]
    async fn test_query_all_assets_unknown_order_column_and_locked_userdb() {
        let (state, _dirs) = create_test_state().await;

        // Unknown order_by_attributes column must return 400, not 500
        let (status, _) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                order_by_attributes: Some(vec!["nonexistent_column".to_string()]),
                ascending: Some(vec![true]),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);

        // Lock userdb (close client) and verify ignored_assets_handling != None fails instead of
        // silently returning 200 with empty ignored set
        {
            let mut userdb = state.userdb.write().await;
            userdb.client = None;
        }
        let (status, _) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                ignored_assets_handling: IgnoredAssetsHandling::Exclude,
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);

        // IgnoredAssetsHandling::None still works without userdb
        let (status, _) = call_query_all(
            state,
            AssetsAllRequest {
                limit: Some(1),
                ignored_assets_handling: IgnoredAssetsHandling::None,
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
    }

    #[tokio::test]
    async fn test_query_all_assets_types_filters_and_exact_underlying_weights() {
        let (state, _dirs) = create_test_state().await;

        let evm_addr = "0x1111111111111111111111111111111111111111";
        let evm_id = format!("eip155:1/erc20:{evm_addr}");
        let u1_addr = "0x2222222222222222222222222222222222222222";
        let u1_id = format!("eip155:1/erc20:{u1_addr}");
        let u2_addr = "0x3333333333333333333333333333333333333333";
        let u2_id = format!("eip155:1/erc20:{u2_addr}");
        let u3_addr = "0x4444444444444444444444444444444444444444";
        let u3_id = format!("eip155:1/erc20:{u3_addr}");
        let nft_addr = "0x5555555555555555555555555555555555555555";
        let nft_id = format!("eip155:1/erc721:{nft_addr}/42");
        let sol_addr = "11111111111111111111111111111112";
        let sol_id = format!("solana/token:{sol_addr}");
        let hl_addr = "0xabcdef1234567890abcdef1234567890";
        let hl_id = format!("hyperliquid/token:{hl_addr}");
        let custom_id = "custom-asset-test-1";

        {
            let conn = state.globaldb.conn.lock().await;
            for (id, addr, name, sym) in [
                (&evm_id, evm_addr, "Pool Token", "POOL"),
                (&u1_id, u1_addr, "Underlying One", "U1"),
                (&u2_id, u2_addr, "Underlying Two", "U2"),
                (&u3_id, u3_addr, "Underlying Three", "U3"),
            ] {
                conn.execute(
                    "INSERT INTO assets(identifier, type, name) VALUES(?, 'C', ?)",
                    rusqlite::params![id, name],
                )
                .unwrap();
                conn.execute(
                    "INSERT INTO common_asset_details(identifier, symbol) VALUES(?, ?)",
                    rusqlite::params![id, sym],
                )
                .unwrap();
                conn.execute(
                    "INSERT INTO evm_tokens(identifier, token_kind, chain, address, decimals, protocol) \
                     VALUES(?, 'A', 1, ?, 18, 'balancer')",
                    rusqlite::params![id, addr],
                )
                .unwrap();
            }
            for (uid, weight) in [(&u1_id, "0.29"), (&u2_id, "0.57"), (&u3_id, "0.14")] {
                conn.execute(
                    "INSERT INTO underlying_tokens_list(parent_token_entry, identifier, weight) \
                     VALUES(?, ?, ?)",
                    rusqlite::params![&evm_id, uid, weight],
                )
                .unwrap();
            }

            // ERC721 token
            conn.execute(
                "INSERT INTO assets(identifier, type, name) VALUES(?, 'C', 'Test NFT')",
                rusqlite::params![&nft_id],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO common_asset_details(identifier, symbol) VALUES(?, 'TNFT')",
                rusqlite::params![&nft_id],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO evm_tokens(identifier, token_kind, chain, address, decimals) \
                 VALUES(?, 'B', 1, ?, 0)",
                rusqlite::params![&nft_id, nft_addr],
            )
            .unwrap();

            // Solana token
            conn.execute(
                "INSERT INTO assets(identifier, type, name) VALUES(?, ?, 'Wrapped SOL Test')",
                rusqlite::params![&sol_id, AssetType::SolanaToken.serialize_for_db()],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO common_asset_details(identifier, symbol) VALUES(?, 'WSOLT')",
                rusqlite::params![&sol_id],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO solana_tokens(identifier, token_kind, address, decimals, protocol) \
                 VALUES(?, 'D', ?, 9, 'spl')",
                rusqlite::params![&sol_id, sol_addr],
            )
            .unwrap();

            // Hyperliquid token
            conn.execute(
                "INSERT INTO assets(identifier, type, name) VALUES(?, ?, 'HL Test')",
                rusqlite::params![&hl_id, AssetType::HyperliquidToken.serialize_for_db()],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO common_asset_details(identifier, symbol) VALUES(?, 'HLT')",
                rusqlite::params![&hl_id],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO hyperliquid_tokens(identifier, address, decimals) VALUES(?, ?, 6)",
                rusqlite::params![&hl_id, hl_addr],
            )
            .unwrap();

            // Custom asset
            conn.execute(
                "INSERT INTO assets(identifier, type, name) VALUES(?, ?, 'My House')",
                rusqlite::params![custom_id, AssetType::CustomAsset.serialize_for_db()],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO custom_assets(identifier, notes, type) VALUES(?, 'Primary', 'real estate')",
                rusqlite::params![custom_id],
            )
            .unwrap();

            // Owned & whitelisted entries
            conn.execute(
                "INSERT INTO user_owned_assets(asset_id) VALUES(?)",
                rusqlite::params![&evm_id],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO general_cache(key, value, last_queried_ts) VALUES('SPAM_ASSET_FALSE_POSITIVE', ?, 0)",
                rusqlite::params![&evm_id],
            )
            .unwrap();
        }

        // Exact decimal underlying_tokens weights (0.29 / 0.57 / 0.14 -> "29", "57", "14")
        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                address: Some(evm_addr.to_ascii_lowercase()),
                evm_chain: Some("ethereum".to_string()),
                show_user_owned_assets_only: true,
                show_whitelisted_assets_only: true,
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 1);
        let entry = &body["result"]["entries"][0];
        assert_eq!(entry["identifier"], evm_id);
        assert_eq!(entry["evm_chain"], "ethereum");
        assert_eq!(entry["token_kind"], "erc20");
        assert_eq!(entry["protocol"], "balancer");
        let ut = entry["underlying_tokens"].as_array().unwrap();
        assert_eq!(ut.len(), 3);
        let weights: Vec<&str> = ut.iter().map(|t| t["weight"].as_str().unwrap()).collect();
        assert_eq!(weights, vec!["29", "57", "14"]);

        // ERC721 collectible_id
        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                identifiers: Some(vec![nft_id.clone()]),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries"][0]["token_kind"], "erc721");
        assert_eq!(body["result"]["entries"][0]["collectible_id"], "42");

        // Solana token lookup by address
        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                address: Some(sol_addr.to_string()),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries"][0]["identifier"], sol_id);
        assert_eq!(body["result"]["entries"][0]["asset_type"], "solana token");
        assert_eq!(body["result"]["entries"][0]["token_kind"], "spl token");

        // Hyperliquid token lookup with uppercase address normalized to lowercase
        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                address: Some("0xABCDEF1234567890ABCDEF1234567890".to_string()),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries"][0]["identifier"], hl_id);
        assert_eq!(
            body["result"]["entries"][0]["asset_type"],
            "hyperliquid token"
        );

        // Custom asset + DESC ordering
        let (status, body) = call_query_all(
            state,
            AssetsAllRequest {
                identifiers: Some(vec![custom_id.to_string(), evm_id.clone()]),
                order_by_attributes: Some(vec!["name".to_string()]),
                ascending: Some(vec![false]),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 2);
        assert_eq!(body["result"]["entries"][0]["identifier"], evm_id); // "Pool Token" > "My House"
        assert_eq!(body["result"]["entries"][1]["identifier"], custom_id);
        assert_eq!(body["result"]["entries"][1]["notes"], "Primary");
        assert_eq!(
            body["result"]["entries"][1]["custom_asset_type"],
            "real estate"
        );
    }
}
