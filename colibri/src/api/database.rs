use axum::{extract::Json, extract::State, http::StatusCode, response::IntoResponse, Extension};
use serde::Deserialize;
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;

use crate::api::utils::ApiResponse;
use crate::api::AppState;
use crate::database::DBHandler;
use crate::session::RequestSession;
use tokio::sync::RwLockReadGuard;

impl AppState {
    /// Check ownership on the exact connection the caller will use. A login
    /// cannot swap it out until the caller drops this guard.
    pub(super) async fn read_user_db(
        &self,
        session: &RequestSession,
    ) -> Result<RwLockReadGuard<'_, DBHandler>, StatusCode> {
        let db = self.userdb.read().await;
        if db.client.is_some() && !session.owns(db.username.as_deref()) {
            return Err(StatusCode::UNAUTHORIZED);
        }
        Ok(db)
    }
}

#[derive(Deserialize)]
pub struct UnlockDatabase {
    username: String,
    password: String,
}

/// The path of a user's database, or `None` when `username` is not a single plain
/// path component.
fn user_db_path(data_dir: &Path, username: &str) -> Option<PathBuf> {
    let mut components = Path::new(username).components();
    match (components.next(), components.next()) {
        (Some(Component::Normal(name)), None) if name == username => {
            Some(data_dir.join("users").join(username).join("rotkehlchen.db"))
        }
        _ => None,
    }
}

pub async fn unlock_user(
    State(state): State<Arc<AppState>>,
    Extension(session): Extension<RequestSession>,
    Json(payload): Json<UnlockDatabase>,
) -> impl IntoResponse {
    if !session.owns(Some(&payload.username)) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let mut db = state.userdb.write().await;
    if db.client.is_some() && session.owns(db.username.as_deref()) {
        return (
            StatusCode::BAD_REQUEST,
            Json(ApiResponse::<String> {
                result: None,
                message: "The DB is already unlocked".to_string(),
            }),
        )
            .into_response();
    }

    // Unlocking never creates a database, so the file has to exist already.
    let db_path = match user_db_path(&state.data_dir, &payload.username) {
        Some(path) if path.is_file() => path,
        _ => {
            return (
                StatusCode::BAD_REQUEST,
                Json(ApiResponse::<bool> {
                    result: None,
                    message: format!("No database found for user {}", payload.username),
                }),
            )
                .into_response();
        }
    };

    // A previous profile can still be open when core issues a new cookie.
    // Replace it only after the new connection and the session both check out.
    let mut candidate = DBHandler::new();
    match candidate.unlock(db_path, payload.password).await {
        Ok(_) => {
            if let Err(error) = session.check().await {
                return error.into_response();
            }
            candidate.username = Some(payload.username);
            *db = candidate;
            (
                StatusCode::OK,
                Json(ApiResponse::<bool> {
                    result: Some(true),
                    message: "".to_string(),
                }),
            )
                .into_response()
        }
        Err(err) => (
            StatusCode::BAD_REQUEST,
            Json(ApiResponse::<bool> {
                result: None,
                message: err.to_string(),
            }),
        )
            .into_response(),
    }
}

pub async fn get_ignored_assets(
    State(state): State<Arc<AppState>>,
    Extension(session): Extension<RequestSession>,
) -> impl IntoResponse {
    let db = match state.read_user_db(&session).await {
        Ok(db) => db,
        Err(status) => return status.into_response(),
    };
    match db.get_ignored_assets(false).await {
        Ok(set) => {
            let ignored_assets: Vec<String> = set.into_iter().collect();
            (
                StatusCode::OK,
                Json(ApiResponse {
                    result: Some(ignored_assets),
                    message: "".to_string(),
                }),
            )
                .into_response()
        }
        Err(err) => (
            StatusCode::BAD_REQUEST,
            Json(ApiResponse::<String> {
                result: None,
                message: format!("Failed to query ignored assets due to {}", err),
            }),
        )
            .into_response(),
    }
}

// Logout the authenticated user by closing the user's DB connection
pub async fn logout_user(
    State(state): State<Arc<AppState>>,
    Extension(session): Extension<RequestSession>,
) -> impl IntoResponse {
    let mut db = state.userdb.write().await;
    if db.client.is_none() {
        return (
            StatusCode::BAD_REQUEST,
            Json(ApiResponse::<bool> {
                result: None,
                message: "DB not unlocked".to_string(),
            }),
        )
            .into_response();
    }

    if !session.owns(db.username.as_deref()) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    if let Err(error) = session.check().await {
        return error.into_response();
    }

    // Await the close so the response guarantees SQLite has released the file: the
    // frontend restores/replaces the DB right after logout, and close() is a lazy
    // future that does nothing unless polled. It takes the connection lock, so it
    // also waits for a running query to finish first.
    if let Some(client) = &db.client {
        if let Err(err) = client.close().await {
            // The connection stays open on failure, so keep the handle and refuse the
            // logout rather than let the caller overwrite a DB that is still in use.
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(ApiResponse::<bool> {
                    result: None,
                    message: format!("Failed to close the user DB: {err}"),
                }),
            )
                .into_response();
        }
    }
    *db = DBHandler::new();
    (
        StatusCode::OK,
        Json(ApiResponse::<bool> {
            result: Some(true),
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
    use crate::database::user_db::tests::test_password;
    use crate::database::DBHandler;
    use crate::globaldb::GlobalDB;
    use crate::session::tests::{active_session, temp_session_db};
    use rusqlite::Connection;
    use std::collections::HashSet;
    use std::future::Future;
    use tokio::sync::{Mutex, RwLock};

    fn test_state(globaldb: GlobalDB, data_dir: &Path, userdb: DBHandler) -> Arc<AppState> {
        let globaldb = Arc::new(globaldb);
        Arc::new(AppState {
            data_dir: data_dir.to_path_buf(),
            coingecko: Arc::new(Coingecko::new(
                globaldb.clone(),
                "http://fake.coingecko.test".to_string(),
            )),
            evm_manager: Arc::new(EvmInquirerManager::new(globaldb.clone())),
            globaldb,
            userdb: Arc::new(RwLock::new(userdb)),
            active_tasks: Arc::new(Mutex::new(HashSet::new())),
        })
    }

    #[tokio::test]
    async fn stale_connection_is_replaced_only_by_a_verified_unlock() {
        let (globaldb, _globaldb_dir) = create_globaldb!().await.unwrap();
        let (mut userdb, _userdb_dir) = create_test_userdb!();
        userdb.username = Some("previous".to_string());
        let data_dir = tempfile::tempdir().unwrap();
        let state = test_state(globaldb, data_dir.path(), userdb);
        let (db, _dir) = temp_session_db(&["sid"]);
        let session = active_session(db.clone());
        let response = get_ignored_assets(State(state.clone()), Extension(session.clone()))
            .await
            .into_response();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        let response = logout_user(State(state.clone()), Extension(session.clone()))
            .await
            .into_response();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

        let path = user_db_path(data_dir.path(), "user0").unwrap();
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let password = test_password();
        {
            let conn = Connection::open(path).unwrap();
            conn.pragma_update(None, "key", &password).unwrap();
            conn.execute_batch(
                "CREATE TABLE settings(name TEXT);
                 CREATE TABLE multisettings(name TEXT, value TEXT);",
            )
            .unwrap();
        }
        let unlock = async |username: &str, password: &str| {
            unlock_user(
                State(state.clone()),
                Extension(session.clone()),
                Json(UnlockDatabase {
                    username: username.to_string(),
                    password: password.to_string(),
                }),
            )
            .await
            .into_response()
            .status()
        };
        assert_eq!(
            unlock("previous", &password).await,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            unlock("user0", &test_password()).await,
            StatusCode::BAD_REQUEST
        );
        assert_eq!(
            state.userdb.read().await.username.as_deref(),
            Some("previous")
        );
        let writer = Connection::open(db).unwrap();
        writer
            .execute("UPDATE active_sessions SET sid = 'replacement'", [])
            .unwrap();
        assert_eq!(unlock("user0", &password).await, StatusCode::UNAUTHORIZED);
        assert_eq!(
            state.userdb.read().await.username.as_deref(),
            Some("previous")
        );
        writer
            .execute("UPDATE active_sessions SET sid = 'sid'", [])
            .unwrap();
        assert_eq!(unlock("user0", &password).await, StatusCode::OK);
        let response = get_ignored_assets(State(state.clone()), Extension(session))
            .await
            .into_response();
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(state.userdb.read().await.username.as_deref(), Some("user0"));
    }

    #[tokio::test]
    async fn revoked_logout_waiting_for_the_write_lock_keeps_the_client_open() {
        let (globaldb, _globaldb_dir) = create_globaldb!().await.unwrap();
        let (mut userdb, _userdb_dir) = create_test_userdb!();
        userdb.username = Some("user0".to_string());
        let data_dir = tempfile::tempdir().unwrap();
        let state = test_state(globaldb, data_dir.path(), userdb);
        let (db, _dir) = temp_session_db(&["sid"]);
        let session = active_session(db.clone());
        assert!(session.check().await.is_ok());
        let guard = state.userdb.read().await;
        let mut logout = std::pin::pin!(logout_user(State(state.clone()), Extension(session)));
        assert!(logout
            .as_mut()
            .poll(&mut std::task::Context::from_waker(std::task::Waker::noop()))
            .is_pending());
        Connection::open(db)
            .unwrap()
            .execute("DELETE FROM active_sessions", [])
            .unwrap();
        drop(guard);
        assert_eq!(
            logout.await.into_response().status(),
            StatusCode::UNAUTHORIZED
        );
        assert!(state
            .userdb
            .read()
            .await
            .client
            .as_ref()
            .unwrap()
            .conn(|_| Ok(()))
            .await
            .is_ok());
    }

    #[tokio::test]
    async fn test_logout_closes_connection_before_responding() {
        let (globaldb, _globaldb_dir) = create_globaldb!().await.unwrap();
        let (userdb, _userdb_dir) = create_test_userdb!();
        // A second handle on the same worker shows whether the connection is closed
        let client = userdb.client.clone().unwrap();
        let data_dir = tempfile::tempdir().unwrap();
        let state = test_state(globaldb, data_dir.path(), userdb);

        let response = logout_user(State(state.clone()), Extension(RequestSession::DISABLED))
            .await
            .into_response();
        assert_eq!(response.status(), StatusCode::OK);
        assert!(state.userdb.read().await.client.is_none());
        assert!(client.conn(|_| Ok(())).await.is_err());
    }

    #[test]
    fn user_db_path_takes_one_plain_component() {
        let data_dir = Path::new("/data");
        assert_eq!(
            user_db_path(data_dir, "alice"),
            Some(PathBuf::from("/data/users/alice/rotkehlchen.db")),
        );
        for path_like in ["", ".", "..", "../alice", "a/b", "/tmp", "/", "alice/"] {
            assert_eq!(user_db_path(data_dir, path_like), None, "{path_like:?}");
        }
    }

    #[tokio::test]
    async fn test_unlock_creates_no_database_outside_users() {
        let (globaldb, _globaldb_dir) = create_globaldb!().await.unwrap();
        let data_dir = tempfile::tempdir().unwrap();
        let outside = data_dir.path().join("outside");
        std::fs::create_dir_all(&outside).unwrap();
        std::fs::create_dir_all(data_dir.path().join("users")).unwrap();
        let state = test_state(globaldb, data_dir.path(), DBHandler::new());

        // Bodies as a client sends them: the password is never reached, since both
        // requests are refused before the database is opened.
        for body in [
            r#"{"username": "../outside", "password": ""}"#,
            r#"{"username": "nobody", "password": ""}"#,
        ] {
            let response = unlock_user(
                State(state.clone()),
                Extension(RequestSession::DISABLED),
                Json(serde_json::from_str(body).unwrap()),
            )
            .await
            .into_response();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "{body}");
        }
        assert!(!outside.join("rotkehlchen.db").exists());
        assert!(!data_dir.path().join("users").join("nobody").exists());
        assert!(state.userdb.read().await.client.is_none());
    }
}
