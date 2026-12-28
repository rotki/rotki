use crate::api::{constants::QUERY_ICONS_TASK_PREFIX, AppState};
use crate::icons;
use axum::{extract::Query, extract::State, response::IntoResponse};
use log::error;
use reqwest::StatusCode;
use serde::Deserialize;
use std::{path::PathBuf, sync::Arc, time::SystemTime};
use tokio::fs;

const HOUR_IN_SECS: u64 = 60 * 60;
const MAX_ICON_RECHECK_PERIOD: u64 = HOUR_IN_SECS * 12;

/// Used when requesting an asset locally
#[derive(Deserialize)]
pub struct AssetIconRequest {
    // id of the asset to be queried
    asset_id: String,
    // hash used to inform the consumer if the file has changed locally or not
    match_header: Option<String>,
}

/// Used when checking the state of an icon locally
#[derive(Deserialize)]
pub struct AssetIconCheck {
    // id of the asset to be queried
    asset_id: String,
    // true if we should delete the local file and pull it again
    force_refresh: Option<bool>,
}

struct IconTarget {
    id: String,
    path: PathBuf,
}

enum Resolution {
    Found(IconTarget, PathBuf),
    Missing(Vec<IconTarget>),
}

/// Prefer cached icons in own, collection, underlying order. Only HEAD may
/// schedule downloads, preferring a shared fallback before the original asset.
async fn resolve(state: &AppState, id: String) -> Resolution {
    let lookup = async |id: String| {
        let path = icons::get_asset_path(&id, &state.data_dir, false, &state.globaldb).await;
        let found = icons::find_icon(&state.data_dir, &path, &id).await;
        (IconTarget { id, path }, found)
    };
    let (own, found) = lookup(id).await;
    if let Some(file) = found {
        return Resolution::Found(own, file);
    }
    let mut missing = Vec::new();
    let main = icons::get_collection_main_asset(&own.id, &state.globaldb).await;
    if main != own.id {
        let (target, found) = lookup(main).await;
        if let Some(file) = found {
            return Resolution::Found(target, file);
        }
        missing.push(target);
    }
    if let Some(id) = get_underlying_id(state, &own.id).await {
        let (target, found) = lookup(id).await;
        if let Some(file) = found {
            return Resolution::Found(target, file);
        }
        missing.push(target);
    }
    missing.push(own);
    Resolution::Missing(missing)
}

pub async fn get_icon(
    State(state): State<Arc<AppState>>,
    Query(payload): Query<AssetIconRequest>,
) -> impl IntoResponse {
    let Resolution::Found(_, path) = resolve(&state, payload.asset_id).await else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let result = icons::get_icon(path, payload.match_header).await;
    match result {
        (status, Some(headers), Some(bytes)) => (status, headers, bytes).into_response(),
        (status, Some(headers), None) => (status, headers).into_response(),
        (status, _, _) => status.into_response(),
    }
}

/// The handler for the HEAD icon endpoint
///
/// First check if the icon exists locally, in which case we can serve it. Otherwise if
/// there is a not found marker it means that the last time it was queried the icon
/// couldn't be found remotely. Additionally if that query was more than
/// MAX_ICON_RECHECK_PERIOD hours ago we will retry. If on the other hand we queried it
/// less than MAX_ICON_RECHECK_PERIOD hours ago then we treat it as if the icon doesn't exist.
///
/// If force_refresh is set to true then we ignore the local file and force a query
/// of the icon.
pub async fn check_icon(
    State(state): State<Arc<AppState>>,
    Query(payload): Query<AssetIconCheck>,
) -> impl IntoResponse {
    match resolve(&state, payload.asset_id).await {
        Resolution::Found(target, file) => {
            handle_found_icon(state, target.id, target.path, file, payload.force_refresh).await
        }
        Resolution::Missing(targets) => {
            for target in targets {
                if payload.force_refresh != Some(true) {
                    if let Some((marker, metadata)) =
                        icons::find_not_found_marker(&target.path).await
                    {
                        let status = handle_not_found_marker(
                            state.clone(),
                            target.id,
                            target.path,
                            marker,
                            metadata,
                        )
                        .await;
                        if status == StatusCode::NOT_FOUND {
                            continue;
                        }
                        return status;
                    }
                }
                return query_icon(state, target.id, target.path).await;
            }
            StatusCode::NOT_FOUND
        }
    }
}

async fn query_icon(
    state: Arc<AppState>,
    asset_id: String,
    path: std::path::PathBuf,
) -> StatusCode {
    let task_name = format!("{}_{}", QUERY_ICONS_TASK_PREFIX, asset_id);
    let mut tasks_guard = state.active_tasks.lock().await;
    if !tasks_guard.insert(task_name.clone()) {
        return StatusCode::ACCEPTED;
    };
    drop(tasks_guard); // this drop releases the mutex guard allowing other tasks to acquire it.

    tokio::spawn({
        let active_tasks = state.active_tasks.clone();
        let task_key = task_name.clone();
        async move {
            icons::query_icon_remotely(
                asset_id,
                path,
                state.coingecko.clone(),
                state.evm_manager.clone(),
            )
            .await;
            active_tasks.lock().await.remove(&task_key);
        }
    });
    StatusCode::ACCEPTED
}

async fn handle_found_icon(
    state: Arc<AppState>,
    asset_id: String,
    path: std::path::PathBuf,
    found_path: std::path::PathBuf,
    force_refresh: Option<bool>,
) -> StatusCode {
    if force_refresh != Some(true) {
        return StatusCode::OK;
    }

    if let Err(error) = fs::remove_file(found_path).await {
        error!(
            "Failed to delete file {} when force refresh was set due to {}",
            path.display(),
            error,
        );
        return StatusCode::INTERNAL_SERVER_ERROR;
    }

    query_icon(state, asset_id, path).await
}

async fn handle_not_found_marker(
    state: Arc<AppState>,
    asset_id: String,
    path: std::path::PathBuf,
    marker_path: std::path::PathBuf,
    metadata: std::fs::Metadata,
) -> StatusCode {
    let Ok(time) = metadata.modified() else {
        // This shouldn't happen as we ship to platforms with metadata on files
        error!("Platform doesn't support last modified ts");
        return StatusCode::INTERNAL_SERVER_ERROR;
    };

    let Ok(duration) = SystemTime::now().duration_since(time) else {
        error!("Error calculating elapsed duration");
        return StatusCode::INTERNAL_SERVER_ERROR;
    };

    if duration.as_secs() < MAX_ICON_RECHECK_PERIOD {
        // It was queried recently so don't try again
        return StatusCode::NOT_FOUND;
    }

    // Since we tried long ago enough retry again
    let _ = fs::remove_file(marker_path).await;
    query_icon(state, asset_id, path).await
}

async fn get_underlying_id(state: &AppState, asset_id: &str) -> Option<String> {
    match state
        .globaldb
        .get_single_underlying_token_with_protocol(asset_id)
        .await
    {
        Ok(result) => result,
        Err(e) => {
            error!(
                "Failed to query underlying token for {} due to {}",
                asset_id, e
            );
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::blockchain::EvmInquirerManager;
    use crate::coingecko::Coingecko;
    use crate::create_globaldb;
    use crate::database::DBHandler;
    use std::collections::HashSet;
    use tokio::sync::{Mutex, RwLock};

    /// XDAI belongs to the DAI collection, whose main asset is
    /// eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F.
    /// This means own_path != collection_path, which is what we need for testing.
    const TEST_ASSET: &str = "XDAI";
    const OWN_ICON_FILENAME: &str = "XDAI_small.png";
    const COLLECTION_ICON_FILENAME: &str =
        "eip155%3A1%2Ferc20%3A0x6B175474E89094C44Da98b954EedeAC495271d0F_small.png";

    /// Returns the state and its data dir, along with the temp dirs backing them.
    /// Dropping those removes the files, so callers must keep them alive.
    async fn create_test_state() -> (Arc<AppState>, std::path::PathBuf, Vec<tempfile::TempDir>) {
        let (globaldb, globaldb_dir) = create_globaldb!().await.unwrap();
        let globaldb = Arc::new(globaldb);
        let data_tmp_dir = tempfile::tempdir().expect("Failed to create temp data dir");
        let data_dir = data_tmp_dir.path().to_path_buf();
        fs::create_dir_all(data_dir.join("images/assets/all"))
            .await
            .unwrap();

        let coingecko = Arc::new(Coingecko::new(
            globaldb.clone(),
            "http://fake.coingecko.test".to_string(),
        ));
        let evm_manager = Arc::new(EvmInquirerManager::new(globaldb.clone()));
        let state = Arc::new(AppState {
            data_dir: data_dir.clone(),
            globaldb,
            coingecko,
            userdb: Arc::new(RwLock::new(DBHandler::new())),
            active_tasks: Arc::new(Mutex::new(HashSet::new())),
            evm_manager,
        });
        (state, data_dir, vec![globaldb_dir, data_tmp_dir])
    }

    fn icons_dir(data_dir: &std::path::Path) -> std::path::PathBuf {
        data_dir.join("images/assets/all")
    }

    /// Computes the MD5 hex string for given bytes, matching the hash
    /// that `icons::get_icon` uses for its ETag-like match_header check.
    fn md5_hash(data: &[u8]) -> String {
        format!("{:x}", md5::compute(data))
    }

    // GET handler tests

    #[tokio::test]
    async fn test_get_own_present() {
        let (state, data_dir, _tmp_dirs) = create_test_state().await;
        let own_data = b"own_icon_data";
        fs::write(icons_dir(&data_dir).join(OWN_ICON_FILENAME), own_data)
            .await
            .unwrap();

        let response = get_icon(
            State(state),
            Query(AssetIconRequest {
                asset_id: TEST_ASSET.to_string(),
                match_header: None,
            }),
        )
        .await
        .into_response();

        assert_eq!(response.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn test_get_both_missing() {
        let (state, _data_dir, _tmp_dirs) = create_test_state().await;

        let response = get_icon(
            State(state),
            Query(AssetIconRequest {
                asset_id: TEST_ASSET.to_string(),
                match_header: None,
            }),
        )
        .await
        .into_response();

        assert_eq!(response.status(), StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn test_get_own_takes_priority() {
        let (state, data_dir, _tmp_dirs) = create_test_state().await;
        let own_data = b"own_icon_data";
        let collection_data = b"collection_icon_data";
        fs::write(icons_dir(&data_dir).join(OWN_ICON_FILENAME), own_data)
            .await
            .unwrap();
        fs::write(
            icons_dir(&data_dir).join(COLLECTION_ICON_FILENAME),
            collection_data,
        )
        .await
        .unwrap();

        // Pass the own icon's MD5 as match_header. If the own icon is served,
        // the hash matches and we get NOT_MODIFIED, proving it took priority.
        let response = get_icon(
            State(state),
            Query(AssetIconRequest {
                asset_id: TEST_ASSET.to_string(),
                match_header: Some(md5_hash(own_data)),
            }),
        )
        .await
        .into_response();

        assert_eq!(
            response.status(),
            StatusCode::NOT_MODIFIED,
            "Own icon should take priority over collection icon"
        );
    }

    #[tokio::test]
    async fn test_get_falls_back_to_collection() {
        let (state, data_dir, _tmp_dirs) = create_test_state().await;
        let collection_data = b"collection_icon_data";
        fs::write(
            icons_dir(&data_dir).join(COLLECTION_ICON_FILENAME),
            collection_data,
        )
        .await
        .unwrap();

        // Pass the collection icon's MD5 as match_header. If the collection icon
        // is served as fallback, the hash matches and we get NOT_MODIFIED.
        let response = get_icon(
            State(state),
            Query(AssetIconRequest {
                asset_id: TEST_ASSET.to_string(),
                match_header: Some(md5_hash(collection_data)),
            }),
        )
        .await
        .into_response();

        assert_eq!(response.status(), StatusCode::NOT_MODIFIED);
    }

    // HEAD handler tests

    #[tokio::test]
    async fn test_check_own_present() {
        let (state, data_dir, _tmp_dirs) = create_test_state().await;
        fs::write(
            icons_dir(&data_dir).join(OWN_ICON_FILENAME),
            b"own_icon_data",
        )
        .await
        .unwrap();

        let response = check_icon(
            State(state),
            Query(AssetIconCheck {
                asset_id: TEST_ASSET.to_string(),
                force_refresh: None,
            }),
        )
        .await
        .into_response();

        assert_eq!(response.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn test_check_falls_back_to_collection() {
        let (state, data_dir, _tmp_dirs) = create_test_state().await;
        fs::write(
            icons_dir(&data_dir).join(COLLECTION_ICON_FILENAME),
            b"collection_icon_data",
        )
        .await
        .unwrap();

        let response = check_icon(
            State(state),
            Query(AssetIconCheck {
                asset_id: TEST_ASSET.to_string(),
                force_refresh: None,
            }),
        )
        .await
        .into_response();

        assert_eq!(response.status(), StatusCode::OK);
    }

    /// A not found marker or an empty file next to the asset's icon must not hide it
    #[tokio::test]
    async fn test_get_own_with_stale_marker() {
        let (state, data_dir, _tmp_dirs) = create_test_state().await;
        let own_data = b"own_icon_data";
        fs::write(icons_dir(&data_dir).join("XDAI_small.notfound"), b"")
            .await
            .unwrap();
        fs::write(icons_dir(&data_dir).join("XDAI_small.svg"), b"")
            .await
            .unwrap();
        fs::write(icons_dir(&data_dir).join(OWN_ICON_FILENAME), own_data)
            .await
            .unwrap();

        let response = get_icon(
            State(state.clone()),
            Query(AssetIconRequest {
                asset_id: TEST_ASSET.to_string(),
                match_header: Some(md5_hash(own_data)),
            }),
        )
        .await
        .into_response();
        assert_eq!(response.status(), StatusCode::NOT_MODIFIED);

        let response = check_icon(
            State(state),
            Query(AssetIconCheck {
                asset_id: TEST_ASSET.to_string(),
                force_refresh: None,
            }),
        )
        .await
        .into_response();
        assert_eq!(response.status(), StatusCode::OK);
    }

    /// An icon that was recently not found is not queried again before the recheck period
    #[tokio::test]
    async fn test_check_own_recent_marker() {
        let (state, data_dir, _tmp_dirs) = create_test_state().await;
        let marker_path = icons_dir(&data_dir).join("NOT_EXISTING_ASSET_small.notfound");
        fs::write(&marker_path, b"").await.unwrap();

        let response = check_icon(
            State(state.clone()),
            Query(AssetIconCheck {
                asset_id: "NOT_EXISTING_ASSET".to_string(),
                force_refresh: None,
            }),
        )
        .await
        .into_response();

        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        assert!(marker_path.exists());
        assert!(state.active_tasks.lock().await.is_empty());
    }

    #[tokio::test]
    async fn head_and_get_use_custom_collection_icon() {
        let (state, dir, _temps) = create_test_state().await;
        let custom = dir.join("images/assets/custom");
        fs::create_dir_all(&custom).await.unwrap();
        fs::write(
            custom.join(COLLECTION_ICON_FILENAME.replace("_small", "")),
            b"custom",
        )
        .await
        .unwrap();
        let head = check_icon(
            State(state.clone()),
            Query(AssetIconCheck {
                asset_id: TEST_ASSET.into(),
                force_refresh: None,
            }),
        )
        .await
        .into_response();
        assert_eq!(head.status(), StatusCode::OK);
        let get = get_icon(
            State(state),
            Query(AssetIconRequest {
                asset_id: TEST_ASSET.into(),
                match_header: Some(md5_hash(b"custom")),
            }),
        )
        .await
        .into_response();
        assert_eq!(get.status(), StatusCode::NOT_MODIFIED);
    }

    #[tokio::test]
    async fn forced_refresh_skips_collection_marker() {
        let (state, dir, _temps) = create_test_state().await;
        fs::write(
            icons_dir(&dir).join(COLLECTION_ICON_FILENAME.replace(".png", ".notfound")),
            [],
        )
        .await
        .unwrap();
        let main = icons::get_collection_main_asset(TEST_ASSET, &state.globaldb).await;
        state
            .active_tasks
            .lock()
            .await
            .insert(format!("{QUERY_ICONS_TASK_PREFIX}_{main}"));
        let head = check_icon(
            State(state.clone()),
            Query(AssetIconCheck {
                asset_id: TEST_ASSET.into(),
                force_refresh: Some(true),
            }),
        )
        .await
        .into_response();
        assert_eq!(head.status(), StatusCode::ACCEPTED);
        assert_eq!(state.active_tasks.lock().await.len(), 1);
    }
}
