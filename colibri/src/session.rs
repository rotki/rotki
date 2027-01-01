//! Session-cookie gate for colibri's stateful API (Docker deployment).
//!
//! In Docker, core mints a signed `rotki_session` HttpOnly cookie on
//! authenticate/create; colibri validates the *same* cookie with the *same* key
//! (injected as `ROTKI_SESSION_KEY`) — defence in depth, since colibri is also
//! reachable directly on loopback. This mirrors core's `session_token` module, and the
//! wire format must match byte-for-byte (a locked cross-language test pins it). `None`
//! key ⇒ the gate is disabled (Electron/dev, which don't use the cookie).
//!
//! The gate checks signature + `exp`, then the cookie's `sid` against core's
//! `session.db` so a session core has kicked (logout/takeover, #3156) is rejected here
//! immediately, not only once its token expires. See [`SessionStore`] for how that read
//! stays cheap.

use std::collections::{HashSet, VecDeque};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use axum::{
    body::{Body, Bytes, HttpBody},
    extract::{FromRequest, Request, State},
    http::{header, HeaderMap, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use hmac::{Hmac, KeyInit, Mac};
use rusqlite::{Connection, OpenFlags};
use serde::Deserialize;
use sha2::Sha256;
use subtle::ConstantTimeEq;

type HmacSha256 = Hmac<Sha256>;

/// Name of the signed session cookie (matches core's `SESSION_COOKIE_NAME`).
const SESSION_COOKIE_NAME: &str = "rotki_session";

/// Cap on cached validated sids; a miss falls back to a session.db lookup.
const SESSION_CACHE_CAPACITY: usize = 128;

#[derive(Deserialize)]
struct Claims {
    exp: u64,
    // core embeds the username and the active-session id; the gate checks (user, sid)
    // against session.db for hard revocation, binding the sid to its user rather than
    // trusting a globally-unique sid alone. Both defaulted so a token minted without
    // them still deserialises. (The token also carries `iat`; serde ignores it.)
    #[serde(default, rename = "u")]
    user: String,
    #[serde(default)]
    sid: String,
}

/// Validate a token's signature + `exp` and return its claims (the `sid`), or `None`
/// for any failure — malformed, bad signature, or expired. The stateless first pass of
/// the gate; mirrors core's `read_session_token`. `now` is unix seconds (injectable for
/// tests).
///
/// Wire format: `b64url(payload).b64url(HMAC_SHA256(key, b64url(payload)))` where
/// payload is the compact JSON
/// `{"u":<username>,"iat":<unix>,"exp":<unix>,"sid":<session id>}`. colibri parses `u`,
/// `exp` and `sid`; the `(u, sid)` pair then feeds the session.db membership check.
fn validated_claims(key: &[u8], token: &str, now: u64) -> Option<Claims> {
    let (payload_b64, signature_b64) = token.split_once('.')?;

    // Recompute the HMAC over the first segment verbatim, constant-time compare.
    let mut mac = HmacSha256::new_from_slice(key).ok()?;
    mac.update(payload_b64.as_bytes());
    let expected = mac.finalize().into_bytes();
    let provided = URL_SAFE_NO_PAD.decode(signature_b64).ok()?;
    if !bool::from(provided.as_slice().ct_eq(expected.as_ref())) {
        return None;
    }

    let payload = URL_SAFE_NO_PAD.decode(payload_b64).ok()?;
    let claims: Claims = serde_json::from_slice(&payload).ok()?;
    if now >= claims.exp {
        return None;
    }
    Some(claims)
}

/// Read-only reader over core's `session.db` for hard revocation. The `active_sessions`
/// table is only re-read when `PRAGMA data_version` shows core committed a change, so a
/// live session with a warm cache never touches it.
pub struct SessionStore {
    db_path: PathBuf,
    inner: Mutex<Inner>,
}

struct Inner {
    conn: Option<Connection>, // opened lazily; session.db may not exist until first login
    last_data_version: i64,
    cache: HashSet<String>,
    order: VecDeque<String>,
}

impl SessionStore {
    pub fn new(db_path: PathBuf) -> Self {
        Self {
            db_path,
            inner: Mutex::new(Inner {
                conn: None,
                last_data_version: -1,
                cache: HashSet::new(),
                order: VecDeque::new(),
            }),
        }
    }

    /// Whether `(user, sid)` is currently one of core's active sessions. `false` when
    /// session.db is absent (no login yet) or the pair is unknown/revoked. Binding the
    /// sid to its user (not trusting a globally-unique sid alone) mirrors core's gate.
    pub fn is_active(&self, user: &str, sid: &str) -> bool {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());

        if inner.conn.is_none() {
            // no CREATE: fails while the file is missing, so retry once core makes it
            match Connection::open_with_flags(&self.db_path, OpenFlags::SQLITE_OPEN_READ_WRITE) {
                Ok(conn) => inner.conn = Some(conn),
                Err(_) => return false,
            }
        }

        let version = match inner.conn.as_ref().expect("conn set above").query_row(
            "PRAGMA data_version",
            [],
            |row| row.get::<_, i64>(0),
        ) {
            Ok(version) => version,
            Err(error) => {
                log::error!("Failed to check session database version: {error}");
                inner.cache.clear();
                inner.order.clear();
                return false;
            }
        };
        if version != inner.last_data_version {
            inner.last_data_version = version;
            inner.cache.clear();
            inner.order.clear();
        }

        // Cache key binds user+sid; NUL can't appear in either so it can't be spoofed.
        let cache_key = format!("{user}\0{sid}");
        if inner.cache.contains(&cache_key) {
            return true;
        }

        let found = inner
            .conn
            .as_ref()
            .expect("conn set above")
            .query_row(
                "SELECT 1 FROM active_sessions WHERE user = ?1 AND sid = ?2",
                [user, sid],
                |_| Ok(()),
            )
            .is_ok();
        if found {
            if inner.order.len() >= SESSION_CACHE_CAPACITY {
                if let Some(evicted) = inner.order.pop_front() {
                    inner.cache.remove(&evicted);
                }
            }
            inner.cache.insert(cache_key.clone());
            inner.order.push_back(cache_key);
        }
        found
    }
}

/// State for the enabled cookie gate: the signing key plus the session.db reader.
pub struct SessionGate {
    key: Arc<str>,
    store: SessionStore,
    now: Box<dyn Fn() -> u64 + Send + Sync>,
}

impl SessionGate {
    pub fn new(key: Arc<str>, db_path: PathBuf) -> Self {
        Self {
            key,
            store: SessionStore::new(db_path),
            now: Box::new(unix_now),
        }
    }
}

/// First value of `name` in the `Cookie` header, if present.
fn cookie_value<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    headers
        .get(header::COOKIE)?
        .to_str()
        .ok()?
        .split(';')
        .find_map(|pair| {
            let (key, value) = pair.trim().split_once('=')?;
            (key == name).then_some(value)
        })
}

fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Installed by the gate even when cookie authentication is disabled. A missing
/// middleware layer must never silently select the unauthenticated path.
#[derive(Clone)]
pub struct RequestSession(Option<Arc<AuthenticatedSession>>);

struct AuthenticatedSession {
    gate: Arc<SessionGate>,
    claims: Claims,
}

impl RequestSession {
    pub const DISABLED: Self = Self(None);

    pub fn owns(&self, username: Option<&str>) -> bool {
        self.0
            .as_ref()
            .is_none_or(|session| Some(session.claims.user.as_str()) == username)
    }

    pub async fn check(&self) -> Result<(), SessionRejection> {
        let Some(session) = &self.0 else {
            return Ok(());
        };
        // SQLite can wait for a lock. Keep that wait off the async runtime and
        // sample the clock after the lookup, including on requests without a body.
        let lookup = session.clone();
        let active = tokio::task::spawn_blocking(move || {
            lookup
                .gate
                .store
                .is_active(&lookup.claims.user, &lookup.claims.sid)
        })
        .await
        .map_err(|error| {
            log::error!("Session lookup failed: {error}");
            SessionRejection::Inactive
        })?;
        if !active {
            return Err(SessionRejection::Inactive);
        }
        if (session.gate.now)() >= session.claims.exp {
            return Err(SessionRejection::Expired);
        }
        Ok(())
    }
}

pub enum SessionRejection {
    Inactive,
    Expired,
}

impl IntoResponse for SessionRejection {
    fn into_response(self) -> Response {
        let mut response = StatusCode::UNAUTHORIZED.into_response();
        if matches!(self, Self::Expired) {
            // Core can refresh the cookie with the same SID while a request runs.
            response.headers_mut().insert(
                "x-rotki-session-expired",
                header::HeaderValue::from_static("1"),
            );
        }
        response
    }
}

/// Reject the request with 401 unless it carries a valid `rotki_session` cookie whose
/// `sid` is still one of core's active sessions (hard revocation via session.db). A
/// `None` gate disables the check (Electron/dev). Gates the whole stateful group: the
/// cookie is set by core *before* the SPA ever talks to colibri, so colibri needs no
/// cookie-less allowlist (`/health` is structurally separate, on the stateless routes).
pub async fn require_session(
    State(gate): State<Option<Arc<SessionGate>>>,
    mut req: Request,
    next: Next,
) -> Result<Response, SessionRejection> {
    let Some(gate) = gate else {
        req.extensions_mut().insert(RequestSession::DISABLED);
        return Ok(next.run(req).await);
    };
    let claims = cookie_value(req.headers(), SESSION_COOKIE_NAME)
        .and_then(|token| validated_claims(gate.key.as_bytes(), token, (gate.now)()))
        .ok_or(SessionRejection::Inactive)?;
    let session = RequestSession(Some(Arc::new(AuthenticatedSession { gate, claims })));
    session.check().await?;

    // Starling streams the body. A logout or login can revoke the cookie while
    // we wait for it. Use axum's bounded extractor before dispatching to a handler.
    if !req.body().is_end_stream() {
        let mut body = Request::new(std::mem::take(req.body_mut()));
        body.extensions_mut().clone_from(req.extensions());
        let bytes = match Bytes::from_request(body, &()).await {
            Ok(bytes) => bytes,
            Err(err) => return Ok(err.into_response()),
        };
        session.check().await?;
        *req.body_mut() = Body::from(bytes);
    }
    // A handler can also await other work before reading the unlocked user DB.
    req.extensions_mut().insert(session.clone());
    let response = next.run(req).await;
    session.check().await?;
    Ok(response)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use axum::{
        extract::DefaultBodyLimit, http::Request as HttpRequest, middleware, routing::get, Json,
        Router,
    };
    use futures_util::stream;
    use std::sync::atomic::{AtomicU64, Ordering};
    use tower::ServiceExt; // for `oneshot`

    // Token minted by core's Python `mint_session_token(b'cross-language-test-key',
    // 'alice', 'cross-lang-sid', now=1_000_000_000)`. Pins byte-for-byte wire-format
    // parity across the two implementations — if either side drifts, this fails.
    const XLANG_KEY: &[u8] = b"cross-language-test-key";
    const XLANG_TOKEN: &str = "eyJ1IjoiYWxpY2UiLCJpYXQiOjEwMDAwMDAwMDAsImV4cCI6MTAwMDYwNDgwMCwic2lkIjoiY3Jvc3MtbGFuZy1zaWQifQ.OweT1VYatR7D9JBRympIOqbsUOnob7Q_Lykw_jKuSno";
    const XLANG_EXP: u64 = 1_000_604_800;

    #[test]
    fn verifies_python_minted_token() {
        // valid Python-minted token parses and its sid (the field colibri gates on)
        // round-trips byte-for-byte
        let claims = validated_claims(XLANG_KEY, XLANG_TOKEN, XLANG_EXP - 1).expect("valid");
        assert_eq!(claims.sid, "cross-lang-sid");
        // at and past exp ⇒ rejected
        assert!(validated_claims(XLANG_KEY, XLANG_TOKEN, XLANG_EXP).is_none());
        assert!(validated_claims(XLANG_KEY, XLANG_TOKEN, XLANG_EXP + 1).is_none());
        // wrong key, malformed, tampered signature ⇒ rejected
        assert!(validated_claims(b"wrong-key", XLANG_TOKEN, XLANG_EXP - 1).is_none());
        assert!(validated_claims(XLANG_KEY, "not-a-token", XLANG_EXP - 1).is_none());
        assert!(validated_claims(XLANG_KEY, &format!("{XLANG_TOKEN}x"), XLANG_EXP - 1).is_none());
    }

    /// Test-only minter (colibri only validates) so the middleware test can use a
    /// token that is valid at real wall-clock time, carrying a chosen `sid`.
    fn mint(key: &[u8], username: &str, sid: &str, exp: u64) -> String {
        let payload = format!(r#"{{"u":"{username}","iat":0,"exp":{exp},"sid":"{sid}"}}"#);
        let payload_b64 = URL_SAFE_NO_PAD.encode(payload.as_bytes());
        let mut mac = HmacSha256::new_from_slice(key).unwrap();
        mac.update(payload_b64.as_bytes());
        let signature = URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes());
        format!("{payload_b64}.{signature}")
    }

    /// Create a throwaway session.db mirroring core's schema with the given active sids.
    ///
    /// The returned `TempDir` deletes the database when dropped, so keep it alive
    /// for as long as the path is used.
    pub(crate) fn temp_session_db(sids: &[&str]) -> (PathBuf, tempfile::TempDir) {
        let tmp_dir = tempfile::tempdir().expect("Failed to create temp folder for session db");
        let path = tmp_dir.path().join("session.db");
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(
            "PRAGMA journal_mode=WAL; CREATE TABLE active_sessions (\
             user TEXT NOT NULL PRIMARY KEY, sid TEXT NOT NULL, abs INTEGER NOT NULL);",
        )
        .unwrap();
        for (i, sid) in sids.iter().enumerate() {
            conn.execute(
                "INSERT INTO active_sessions(user, sid, abs) VALUES(?1, ?2, ?3)",
                rusqlite::params![format!("user{i}"), sid, i64::MAX],
            )
            .unwrap();
        }
        (path, tmp_dir)
    }

    fn gate(key: &str, db_path: PathBuf) -> Option<Arc<SessionGate>> {
        Some(Arc::new(SessionGate::new(Arc::from(key), db_path)))
    }

    pub(crate) fn active_session(db: PathBuf) -> RequestSession {
        RequestSession(Some(Arc::new(AuthenticatedSession {
            gate: post_session(db).0.unwrap(),
            claims: Claims {
                user: "user0".to_string(),
                sid: "sid".to_string(),
                exp: unix_now() + 3600,
            },
        })))
    }

    fn app(gate: Option<Arc<SessionGate>>) -> Router {
        Router::new()
            .route(
                "/protected",
                get(|| async { "ok" }).post(|Json(value): Json<String>| async move {
                    assert_eq!(value, "ok");
                    StatusCode::NO_CONTENT
                }),
            )
            .layer(middleware::from_fn_with_state(gate, require_session))
    }

    pub(crate) fn post_session(
        db: PathBuf,
    ) -> (Option<Arc<SessionGate>>, impl Fn(Body) -> Request) {
        let key: String = Connection::open(&db)
            .unwrap()
            .query_row("SELECT hex(randomblob(32))", [], |row| row.get(0))
            .unwrap();
        let token = mint(key.as_bytes(), "user0", "sid", unix_now() + 3600);
        let post = move |body| {
            HttpRequest::post("/protected")
                .header(header::COOKIE, format!("rotki_session={token}"))
                .header(header::CONTENT_TYPE, "application/json")
                .body(body)
                .unwrap()
        };
        (gate(&key, db), post)
    }

    #[tokio::test]
    async fn rejects_session_changes_while_reading_body() {
        for change in [
            "DELETE FROM active_sessions",
            "UPDATE active_sessions SET sid = 'replacement'",
            "UPDATE active_sessions SET user = 'user1', sid = 'other'",
        ] {
            let (db, _dir) = temp_session_db(&["sid"]);
            let writer = Connection::open(&db).unwrap();
            // Commit when axum polls the body, deterministically after the header check.
            let body = Body::from_stream(stream::once(async move {
                writer.execute(change, []).unwrap();
                // The handler only accepts "ok", so reaching it also fails this test.
                Ok::<_, std::convert::Infallible>(r#""revoked""#)
            }));
            let (gate, post) = post_session(db);
            let response = app(gate).oneshot(post(body)).await.unwrap();
            assert_eq!(response.status(), StatusCode::UNAUTHORIZED, "{change}");
            assert!(!response.headers().contains_key("x-rotki-session-expired"));
        }
    }

    #[tokio::test]
    async fn discards_response_if_the_session_changes_during_the_handler() {
        let (db, _dir) = temp_session_db(&["sid"]);
        let (gate, post) = post_session(db.clone());
        let handler = move || async move {
            Connection::open(db)
                .unwrap()
                .execute(
                    "UPDATE active_sessions SET user = 'user1', sid = 'other'",
                    [],
                )
                .unwrap();
            "private data"
        };
        let router = Router::new()
            .route("/protected", axum::routing::post(handler))
            .layer(middleware::from_fn_with_state(gate, require_session));
        let response = router.oneshot(post(Body::empty())).await.unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn bounds_the_body_before_a_handler_that_does_not_extract_json() {
        let (db, _dir) = temp_session_db(&["sid"]);
        let (gate, post) = post_session(db);
        let router = Router::new()
            .route(
                "/protected",
                axum::routing::post(|| async { StatusCode::NO_CONTENT }),
            )
            .layer(middleware::from_fn_with_state(gate, require_session))
            .layer(DefaultBodyLimit::max(4));
        for (body, expected) in [
            ("1234", StatusCode::NO_CONTENT),
            ("12345", StatusCode::PAYLOAD_TOO_LARGE),
        ] {
            let response = router
                .clone()
                .oneshot(post(Body::from(body)))
                .await
                .unwrap();
            assert_eq!(response.status(), expected);
        }
    }

    fn test_clock(gate: &mut Option<Arc<SessionGate>>) -> Arc<AtomicU64> {
        let clock = Arc::new(AtomicU64::new(unix_now()));
        let read = clock.clone();
        Arc::get_mut(gate.as_mut().unwrap()).unwrap().now =
            Box::new(move || read.load(Ordering::SeqCst));
        clock
    }

    #[tokio::test]
    async fn expiry_during_upload_prevents_dispatch() {
        let (db, _dir) = temp_session_db(&["sid"]);
        let (mut gate, post) = post_session(db);
        let clock = test_clock(&mut gate);
        let body = Body::from_stream(stream::once(async move {
            clock.store(u64::MAX, Ordering::SeqCst);
            Ok::<_, std::convert::Infallible>(r#""expired""#)
        }));
        let response = app(gate).oneshot(post(body)).await.unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        assert_eq!(response.headers()["x-rotki-session-expired"], "1");
    }

    #[tokio::test]
    async fn expiry_during_handler_discards_the_response() {
        let (db, _dir) = temp_session_db(&["sid"]);
        let (mut gate, post) = post_session(db);
        let clock = test_clock(&mut gate);
        let router = Router::new()
            .route(
                "/protected",
                axum::routing::post(move || async move {
                    clock.store(u64::MAX, Ordering::SeqCst);
                    "private"
                }),
            )
            .layer(middleware::from_fn_with_state(gate, require_session));
        let response = router.oneshot(post(Body::empty())).await.unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        assert_eq!(response.headers()["x-rotki-session-expired"], "1");
        assert!(axum::body::to_bytes(response.into_body(), 100)
            .await
            .unwrap()
            .is_empty());
    }

    #[test]
    fn version_read_failure_invalidates_a_warm_cache() {
        let (db, _dir) = temp_session_db(&["sid"]);
        let writer = Connection::open(&db).unwrap();
        // Rollback journal mode lets a writer deterministically block a reader.
        writer.execute_batch("PRAGMA journal_mode=DELETE").unwrap();
        let store = SessionStore::new(db);
        assert!(store.is_active("user0", "sid"));
        store
            .inner
            .lock()
            .unwrap()
            .conn
            .as_ref()
            .unwrap()
            .busy_timeout(std::time::Duration::ZERO)
            .unwrap();
        writer.execute_batch("BEGIN EXCLUSIVE").unwrap();
        assert!(!store.is_active("user0", "sid"));
        assert!(store.inner.lock().unwrap().cache.is_empty());
        writer.execute_batch("ROLLBACK").unwrap();
        assert!(store.is_active("user0", "sid"));
    }

    #[tokio::test]
    async fn preserves_json_for_active_session() {
        let (db, _dir) = temp_session_db(&["sid"]);
        let (gate, post) = post_session(db);
        let router = app(gate);
        for (body, expected) in [
            (r#""ok""#, StatusCode::NO_CONTENT),
            ("\"ok", StatusCode::BAD_REQUEST),
        ] {
            let response = router
                .clone()
                .oneshot(post(Body::from(body)))
                .await
                .unwrap();
            assert_eq!(response.status(), expected);
        }
    }

    fn status_for(gate: Option<Arc<SessionGate>>, cookie: Option<&str>) -> StatusCode {
        let mut builder = HttpRequest::builder().uri("/protected");
        if let Some(value) = cookie {
            builder = builder.header(header::COOKIE, format!("other=1; rotki_session={value}"));
        }
        let request = builder.body(Body::empty()).unwrap();
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(async { app(gate).oneshot(request).await.unwrap().status() })
    }

    #[test]
    fn disabled_when_no_key() {
        assert_eq!(status_for(None, None), StatusCode::OK);
    }

    #[test]
    fn rejects_missing_cookie() {
        let (db, _tmp_dir) = temp_session_db(&["active-sid"]);
        assert_eq!(status_for(gate("k", db), None), StatusCode::UNAUTHORIZED);
    }

    #[test]
    fn rejects_invalid_cookie() {
        let (db, _tmp_dir) = temp_session_db(&["active-sid"]);
        assert_eq!(
            status_for(gate("k", db), Some("garbage")),
            StatusCode::UNAUTHORIZED
        );
    }

    #[test]
    fn accepts_valid_cookie_with_active_sid() {
        // temp_session_db inserts the row under "user0", so the token's username must
        // match: the gate binds (user, sid), not sid alone.
        let key = "the-session-key";
        let (db, _tmp_dir) = temp_session_db(&["active-sid"]);
        let token = mint(key.as_bytes(), "user0", "active-sid", unix_now() + 3600);
        assert_eq!(status_for(gate(key, db), Some(&token)), StatusCode::OK);
    }

    #[test]
    fn rejects_valid_signature_but_revoked_sid() {
        // Hard revocation: a correctly-signed, unexpired token whose sid is NOT in
        // session.db (kicked by a newer login) must still be rejected.
        let key = "the-session-key";
        let (db, _tmp_dir) = temp_session_db(&["the-active-sid"]);
        let token = mint(key.as_bytes(), "user0", "a-stale-sid", unix_now() + 3600);
        assert_eq!(
            status_for(gate(key, db), Some(&token)),
            StatusCode::UNAUTHORIZED
        );
    }

    #[test]
    fn rejects_active_sid_under_wrong_username() {
        // The sid is active, but for a different user: binding (user, sid) rejects a
        // token that claims someone else's active sid.
        let key = "the-session-key";
        let (db, _tmp_dir) = temp_session_db(&["active-sid"]); // belongs to "user0"
        let token = mint(key.as_bytes(), "mallory", "active-sid", unix_now() + 3600);
        assert_eq!(
            status_for(gate(key, db), Some(&token)),
            StatusCode::UNAUTHORIZED
        );
    }

    #[test]
    fn missing_session_db_rejects() {
        // session.db not created yet (no login): every gated request is 401.
        // The path lives in a private temp dir, so nothing outside this test can
        // create the file and silently invert the assertion.
        let tmp_dir = tempfile::tempdir().expect("Failed to create temp folder for session db");
        let path = tmp_dir.path().join("does_not_exist.db");
        let store = SessionStore::new(path);
        assert!(!store.is_active("user0", "anything"));
    }

    #[test]
    fn store_reflects_committed_changes_via_data_version() {
        let (db, _tmp_dir) = temp_session_db(&["sid-1"]); // "user0" -> sid-1
        let store = SessionStore::new(db.clone());
        assert!(store.is_active("user0", "sid-1")); // warms the cache
        assert!(!store.is_active("user0", "sid-2"));

        // core commits a takeover: sid-1 replaced by sid-2 on a separate connection.
        let writer = Connection::open(&db).unwrap();
        writer
            .execute(
                "UPDATE active_sessions SET sid = ?1 WHERE sid = ?2",
                ["sid-2", "sid-1"],
            )
            .unwrap();

        // data_version moved ⇒ the store drops its cache and re-reads: sid-1 is gone,
        // sid-2 is now active. No stale acceptance.
        assert!(!store.is_active("user0", "sid-1"));
        assert!(store.is_active("user0", "sid-2"));
    }
}
