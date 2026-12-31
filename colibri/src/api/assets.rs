mod listing;
mod search;
use search::{is_hyperliquid_token_address, SearchResultEntry};
use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use axum::{extract::Json, extract::State, http::StatusCode, response::IntoResponse, Extension};

use serde::Serialize;
use serde_json::Value as JsonValue;

use crate::api::schemas::assets::{
    AssetsAllRequest, AssetsIdentifier, AssetsLevenshteinSearch, IgnoredAssetsHandling,
    NftHandling, SpamPredictionsRequest,
};
use crate::api::utils::ApiResponse;
use crate::api::AppState;
use crate::blockchain::utils::{is_valid_solana_address, to_checksum_address};
use crate::database::user_db::{NftData, ReceiptContextRequest};
use crate::globaldb::{AssetMappings, CollectionInfo};
use crate::session::RequestSession;
use crate::spam_detection::{predict_spam, SpamPrediction, SpamRecord};
use crate::types::{AssetType, ChainID};

/// Maximum number of tokens accepted in one spam prediction request.
const MAX_SPAM_PREDICTION_BATCH_SIZE: usize = 100;

#[derive(Serialize)]
#[serde(untagged)]
enum AssetData {
    Asset(AssetMappings),
    Nft(NftData),
}

pub async fn get_assets_mappings(
    State(state): State<Arc<AppState>>,
    Extension(session): Extension<RequestSession>,
    Json(payload): Json<AssetsIdentifier>,
) -> Result<impl IntoResponse, StatusCode> {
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
            return Ok((
                StatusCode::BAD_REQUEST,
                Json(ApiResponse::<Resp> {
                    result: None,
                    message: "Failed to query identifiers from database".to_string(),
                }),
            ));
        }
    };

    // Query NFTs from user database
    let nft_mappings = {
        let userdb = state.read_user_db(&session).await?;
        match userdb.get_nft_mappings(payload.identifiers).await {
            Ok(mappings) => mappings,
            Err(e) => {
                log::error!("Failed to query NFT mappings: {}", e);
                return Ok((
                    StatusCode::BAD_REQUEST,
                    Json(ApiResponse::<Resp> {
                        result: None,
                        message: "Failed to query NFT mappings from database".to_string(),
                    }),
                ));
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

    Ok((
        StatusCode::OK,
        Json(ApiResponse::<Resp> {
            result: Some(Resp {
                assets,
                asset_collections,
            }),
            message: "".to_string(),
        }),
    ))
}

pub async fn search_assets_levenshtein(
    State(state): State<Arc<AppState>>,
    Extension(session): Extension<RequestSession>,
    Json(payload): Json<AssetsLevenshteinSearch>,
) -> Result<impl IntoResponse, StatusCode> {
    let substring_search = payload
        .value
        .as_ref()
        .map(|value| value.trim().to_lowercase());
    let has_substring = substring_search
        .as_ref()
        .is_some_and(|value| !value.is_empty());
    if !has_substring && payload.address.is_none() {
        return Ok((
            StatusCode::BAD_REQUEST,
            Json(ApiResponse::<Vec<SearchResultEntry>> {
                result: None,
                message: "Either value or address need to be provided".to_string(),
            }),
        ));
    }

    let limit = payload.limit;
    if limit == 0 {
        return Ok((
            StatusCode::OK,
            Json(ApiResponse::<Vec<SearchResultEntry>> {
                result: Some(Vec::new()),
                message: "".to_string(),
            }),
        ));
    }

    let (ignored_assets, treat_eth2_as_eth) = if payload.nft_handling == NftHandling::ShowOnly {
        (HashSet::new(), false)
    } else {
        let userdb = state.read_user_db(&session).await?;
        (
            userdb.get_ignored_assets(false).await.unwrap_or_default(),
            userdb
                .get_setting_bool("treat_eth2_as_eth", true)
                .await
                .unwrap_or(true),
        )
    };

    let needle = substring_search.unwrap_or_default();
    let nfts = if payload.nft_handling != NftHandling::Exclude && has_substring {
        state
            .read_user_db(&session)
            .await?
            .search_nfts_for_levenshtein(needle.clone())
            .await
            .unwrap_or_default()
    } else {
        Vec::new()
    };
    let result = state
        .globaldb
        .run(move |db| {
            search::search(
                db,
                payload,
                &needle,
                ignored_assets,
                treat_eth2_as_eth,
                nfts,
            )
        })
        .await
        .map_err(|e| e.to_string())
        .and_then(|r| r.map_err(|e| e.to_string()));
    Ok(match result {
        Ok(entries) => (
            StatusCode::OK,
            Json(ApiResponse {
                result: Some(entries),
                message: String::new(),
            }),
        ),
        Err(error) => {
            log::error!("Failed to search assets: {error}");
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(ApiResponse {
                    result: None,
                    message: "Failed to search assets".into(),
                }),
            )
        }
    })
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
    Extension(session): Extension<RequestSession>,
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

    match state.read_user_db(&session).await {
        Err(status) => return status.into_response(),
        Ok(db) if db.client.is_none() => return error("DB not unlocked".to_string()),
        Ok(_) => {}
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
    let contexts = match state.read_user_db(&session).await {
        Ok(db) => db.gather_receipt_contexts(requests).await,
        Err(status) => return status.into_response(),
    };
    let mut contexts = match contexts {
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

fn asset_filter_error(kind: &str, err: impl std::fmt::Display) -> axum::response::Response {
    log::error!("Failed to query {kind} assets: {err}");
    (
        StatusCode::INTERNAL_SERVER_ERROR,
        Json(ApiResponse::<AssetsAllResponse> {
            result: None,
            message: format!("Failed to query {kind} assets due to {err}"),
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

pub async fn query_all_assets(
    State(state): State<Arc<AppState>>,
    Extension(session): Extension<RequestSession>,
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
                if !ALLOWED_ORDER_BY_ATTRIBUTES.contains(&attr.as_str()) {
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
        return bad_assets_all_request("Filtering by evm_chain is only supported for evm tokens");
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

    let mut ignored_assets = HashSet::new();
    let mut owned_asset_ids_json = None;
    let filter_ignored = payload.ignored_assets_handling != IgnoredAssetsHandling::None;
    if filter_ignored || payload.show_user_owned_assets_only {
        let userdb = match state.read_user_db(&session).await {
            Ok(db) => db,
            Err(status) => return status.into_response(),
        };
        if filter_ignored {
            ignored_assets = match userdb.get_ignored_assets(false).await {
                Ok(ids) => ids,
                Err(err) => return asset_filter_error("ignored", err),
            };
        }
        if payload.show_user_owned_assets_only {
            owned_asset_ids_json = match userdb.get_owned_asset_ids_json().await {
                Ok(ids) => Some(ids),
                Err(err) => return asset_filter_error("owned", err),
            };
        }
    }

    let db_result = state
        .globaldb
        .run(move |db| {
            listing::list(
                db,
                payload,
                asset_type,
                chain_id,
                normalized_address,
                ignored_assets,
                owned_asset_ids_json,
            )
        })
        .await
        .unwrap_or_else(|error| Err(error.to_string()));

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

    #[tokio::test]
    async fn asset_routes_refuse_a_different_profiles_open_database() {
        use crate::session::{
            require_session,
            tests::{post_session, temp_session_db},
        };
        use axum::{body::Body, middleware, routing::post, Router};
        use tower::ServiceExt;

        let (state, _dirs) = create_test_state().await;
        let (db, _dir) = temp_session_db(&["sid"]);
        let (gate, request) = post_session(db);
        let router = Router::new()
            .route("/assets/mappings", post(get_assets_mappings))
            .route(
                "/assets/search/levenshtein",
                post(search_assets_levenshtein),
            )
            .route("/assets/spam/predict", post(get_spam_predictions))
            .route("/assets/all", post(query_all_assets))
            .layer(middleware::from_fn_with_state(gate, require_session))
            .with_state(state.clone());
        for (path, body) in [
            ("/assets/mappings", r#"{"identifiers":["ETH"]}"#),
            ("/assets/search/levenshtein", r#"{"value":"eth","limit":1}"#),
            (
                "/assets/search/levenshtein",
                r#"{"value":"eth","limit":1,"nft_handling":"show_only"}"#,
            ),
            (
                "/assets/spam/predict",
                r#"{"tokens":[{"identifier":"ETH"}]}"#,
            ),
            (
                "/assets/all",
                r#"{"show_user_owned_assets_only":true,"limit":1}"#,
            ),
            (
                "/assets/all",
                r#"{"ignored_assets_handling":"exclude","limit":1}"#,
            ),
        ] {
            for (owner, expected) in [
                ("previous", StatusCode::UNAUTHORIZED),
                ("user0", StatusCode::OK),
            ] {
                state.userdb.write().await.username = Some(owner.to_string());
                let mut req = request(Body::from(body));
                *req.uri_mut() = path.parse().unwrap();
                let response = router.clone().oneshot(req).await.unwrap();
                assert_eq!(response.status(), expected, "{owner} {path} {body}");
            }
        }
    }

    async fn call_search(
        state: Arc<AppState>,
        payload: AssetsLevenshteinSearch,
    ) -> (StatusCode, JsonValue) {
        let response = search_assets_levenshtein(
            State(state),
            Extension(RequestSession::DISABLED),
            Json(payload),
        )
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
        let response = get_spam_predictions(
            State(state),
            Extension(RequestSession::DISABLED),
            Json(payload),
        )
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
        let response = query_all_assets(
            State(state),
            Extension(RequestSession::DISABLED),
            Json(payload),
        )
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
    async fn ranked_pages_break_ties_by_identifier_with_large_filters() {
        let (state, _dirs) = create_test_state().await;
        let mut ids = Vec::new();
        {
            let conn = state.globaldb.conn.lock().await;
            for id in ["tie-c", "tie-b", "tie-a"] {
                conn.execute(
                    "INSERT INTO assets(identifier, type, name) VALUES(?, 'B', 'Equal rank')",
                    [id],
                )
                .unwrap();
                ids.push(id.to_string());
            }
        }
        ids.extend((0..33000).map(|id| format!("missing-{id}")));
        let (status, body) = call_query_all(
            state,
            AssetsAllRequest {
                name: Some("Equal rank".into()),
                identifiers: Some(ids),
                limit: Some(1),
                offset: Some(1),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 3);
        assert_eq!(body["result"]["entries"][0]["identifier"], "tie-b");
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
                "INSERT INTO asset_flags(identifier, flag) VALUES('IGN-1', 'rebasing')",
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
        assert_eq!(body["result"]["entries"][0]["is_rebasing"], false);

        // The only owned match is ignored. Neither row should reach the ranked page.
        add_manual_asset(&state, "ign-1").await;
        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                name: Some("Ignored".into()),
                ignored_assets_handling: IgnoredAssetsHandling::Exclude,
                show_user_owned_assets_only: true,
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 0);
        assert!(body["result"]["entries"].as_array().unwrap().is_empty());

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

    async fn add_manual_asset(state: &AppState, id: &str) {
        let id = id.to_string();
        let userdb = state.userdb.read().await;
        let client = userdb.client.as_ref().unwrap();
        client
            .conn(move |conn| {
                conn.execute(
                    "INSERT OR IGNORE INTO locations(identifier, name, is_builtin)
                     VALUES('bank', 'Bank', 1)",
                    [],
                )?;
                conn.execute("INSERT OR IGNORE INTO assets(identifier) VALUES(?)", [&id])?;
                conn.execute(
                    "INSERT INTO manually_tracked_balances(asset, label, amount, location)
                     VALUES(?1, ?1, '1', 'bank')",
                    [id],
                )?;
                Ok(())
            })
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn owned_assets_follow_the_unlocked_profile() {
        let (state, _dirs) = create_test_state().await;
        add_manual_asset(&state, "XMR").await;
        state
            .globaldb
            .conn
            .lock()
            .await
            .execute("INSERT INTO user_owned_assets(asset_id) VALUES('XMR')", [])
            .unwrap();
        let owned = || AssetsAllRequest {
            show_user_owned_assets_only: true,
            ..Default::default()
        };
        let (status, body) = call_query_all(state.clone(), owned()).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 1);
        assert_eq!(body["result"]["entries"][0]["identifier"], "XMR");

        let (other, _other_dir) = create_test_userdb!();
        *state.userdb.write().await = other;
        let (status, body) = call_query_all(state.clone(), owned()).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 0);
        assert!(body["result"]["entries"].as_array().unwrap().is_empty());

        add_manual_asset(&state, "ETH").await;
        let (status, body) = call_query_all(state.clone(), owned()).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 1);
        assert_eq!(body["result"]["entries"][0]["identifier"], "ETH");

        // Ownership queries must leave protection for the first profile in place.
        {
            let conn = state.globaldb.conn.lock().await;
            let protected: bool = conn
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM user_owned_assets WHERE asset_id='XMR')",
                    [],
                    |row| row.get(0),
                )
                .unwrap();
            assert!(protected);
        }

        add_manual_asset(&state, "XMR").await;
        add_manual_asset(&state, "EUR").await;
        let (status, body) = call_query_all(
            state,
            AssetsAllRequest {
                identifiers: Some(vec!["eth".into(), "XMR".into(), "BTC".into()]),
                limit: Some(1),
                offset: Some(1),
                order_by_attributes: Some(vec!["identifier".into()]),
                ascending: Some(vec![true]),
                ..owned()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries_found"], 2);
        assert_eq!(body["result"]["entries"][0]["identifier"], "XMR");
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
        assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);

        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                show_user_owned_assets_only: true,
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
        assert!(body["message"]
            .as_str()
            .unwrap()
            .contains("Failed to query owned assets"));

        // Unfiltered listings still work without userdb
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
        let u1_addr = "0x222222222222222222222222222222222222Aabb";
        let u1_id = format!("eip155:1/erc20:{u1_addr}");
        let u2_addr = "0x3333333333333333333333333333333333333333";
        let u2_id = format!("eip155:1/erc20:{u2_addr}");
        let u3_addr = "0x4444444444444444444444444444444444444444";
        let u3_id = format!("eip155:1/erc20:{u3_addr}");
        let nft_addr = "0x5555555555555555555555555555555555555555";
        let nft_id = format!("eip155:1/erc721:{nft_addr}/42");
        let multi_addr = "0x6666666666666666666666666666666666666666";
        let multi_id = format!("eip155:1/erc1155:{multi_addr}/7");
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
                    rusqlite::params![&evm_id, uid.to_ascii_lowercase(), weight],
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

            // ERC1155 token
            conn.execute(
                "INSERT INTO assets(identifier, type, name) VALUES(?, 'C', 'Test Multi')",
                rusqlite::params![&multi_id],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO common_asset_details(identifier, symbol) VALUES(?, 'TMULTI')",
                rusqlite::params![&multi_id],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO evm_tokens(identifier, token_kind, chain, address, decimals) \
                 VALUES(?, 'F', 1, ?, 0)",
                rusqlite::params![&multi_id, multi_addr],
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

            conn.execute(
                "INSERT INTO general_cache(key, value, last_queried_ts) VALUES('SPAM_ASSET_FALSE_POSITIVE', ?, 0)",
                rusqlite::params![&evm_id],
            )
            .unwrap();
        }

        add_manual_asset(&state, &evm_id).await;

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
        assert_eq!(ut[0]["address"], u1_addr);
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

        // ERC1155 collectible_id
        let (status, body) = call_query_all(
            state.clone(),
            AssetsAllRequest {
                identifiers: Some(vec![multi_id.clone()]),
                ..Default::default()
            },
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["result"]["entries"][0]["token_kind"], "erc1155");
        assert_eq!(body["result"]["entries"][0]["collectible_id"], "7");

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

        // Two 1/12 shares and the remainder exercise FVal rounding when the sum crosses 0.1.
        state
            .globaldb
            .conn
            .lock()
            .await
            .execute(
                "UPDATE underlying_tokens_list SET weight=CASE WHEN identifier=? THEN ? ELSE ? END \
                 WHERE parent_token_entry=?",
                rusqlite::params![
                    &u3_id,
                    format!("0.8{}", "3".repeat(77)),
                    format!("0.08{}", "3".repeat(77)),
                    &evm_id
                ],
            )
            .unwrap();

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
        let tokens = &body["result"]["entries"][0]["underlying_tokens"];
        assert_eq!(tokens[0]["weight"], format!("8.{}", "3".repeat(77)));
        assert_eq!(tokens[1]["weight"], tokens[0]["weight"]);
        assert_eq!(tokens[2]["weight"], format!("83.{}", "3".repeat(76)));
        assert_eq!(body["result"]["entries"][1]["identifier"], custom_id);
        assert_eq!(body["result"]["entries"][1]["notes"], "Primary");
        assert_eq!(
            body["result"]["entries"][1]["custom_asset_type"],
            "real estate"
        );
    }
}
