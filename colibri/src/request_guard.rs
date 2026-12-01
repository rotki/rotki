//! Checks on where a browser request comes from, mirroring core's `request_guards`.
//!
//! CORS only decides whether a page may *read* a response. A simple request (a form
//! POST, a `no-cors` fetch, an `<img>`) still runs the handler, and a DNS-rebinding
//! page is same-origin with whatever `Host` it sends. So:
//!
//! - [`guard_requests`], on every stateful route: with `--api-loopback-hosts-only`
//!   (the desktop app) a `Host` that is not a loopback name is refused, and a non-GET
//!   request carrying an `Origin` that is neither a configured CORS origin nor this
//!   API's own host is refused;
//! - [`guard_cross_site_reads`], on a GET or HEAD route with side effects: a
//!   cross-site browser request is refused unless its `Origin` is allowed. The
//!   frontend calls such routes with `fetch`, which carries an `Origin`.
//!
//! The loopback rule is the one `starling-proxy` applies (`host_is_loopback`) and core
//! applies (`rotkehlchen/api/request_guards.py`); keep the three in step.

use std::sync::Arc;

use axum::{
    extract::{Request, State},
    http::{header, uri::Authority, HeaderMap, Method, StatusCode, Uri},
    middleware::Next,
    response::{IntoResponse, Response},
};
use glob::Pattern;

const LOOPBACK_HOSTS: [&str; 3] = ["localhost", "127.0.0.1", "[::1]"];
const SEC_FETCH_SITE: &str = "sec-fetch-site";

pub struct RequestGuard {
    pub loopback_hosts_only: bool,
    pub cors_patterns: Vec<Pattern>,
}

/// Whether `origin` matches one of the `--api-cors` glob patterns.
pub fn origin_matches_cors(origin: &str, cors_patterns: &[Pattern]) -> bool {
    cors_patterns.iter().any(|pattern| pattern.matches(origin))
}

fn host_authority(headers: &HeaderMap) -> Option<Authority> {
    headers
        .get(header::HOST)?
        .to_str()
        .ok()?
        .parse::<Authority>()
        .ok()
}

/// Whether the `Host` header names a loopback address. The port is not compared: a
/// DNS-rebinding page can only send its own hostname, so the name tells it apart.
pub fn host_is_loopback(headers: &HeaderMap) -> bool {
    host_authority(headers).is_some_and(|authority| {
        !authority.as_str().contains('@')
            && LOOPBACK_HOSTS
                .iter()
                .any(|loopback| authority.host().eq_ignore_ascii_case(loopback))
    })
}

/// Whether `origin` may use this API: it matches a configured CORS pattern, or it is
/// an http(s) origin naming the request's own host and port.
pub fn origin_is_allowed(origin: &str, headers: &HeaderMap, cors_patterns: &[Pattern]) -> bool {
    if origin_matches_cors(origin, cors_patterns) {
        return true;
    }
    let Ok(origin_uri) = origin.parse::<Uri>() else {
        return false;
    };
    let (Some(scheme), Some(origin_authority), Some(host_authority)) = (
        origin_uri.scheme_str(),
        origin_uri.authority(),
        host_authority(headers),
    ) else {
        return false;
    };
    if !matches!(scheme, "http" | "https")
        || origin_uri
            .path_and_query()
            .is_some_and(|p| p.as_str() != "/")
    {
        return false;
    }
    let default_port = if scheme == "https" { 443 } else { 80 };
    origin_authority
        .host()
        .eq_ignore_ascii_case(host_authority.host())
        && origin_authority.port_u16().unwrap_or(default_port)
            == host_authority.port_u16().unwrap_or(default_port)
}

fn origin_header(headers: &HeaderMap) -> Option<&str> {
    headers
        .get(header::ORIGIN)
        .map(|value| value.to_str().unwrap_or("null"))
}

impl RequestGuard {
    /// The Host rule and the cross-site write rule, for every stateful route.
    pub fn admits(&self, method: &Method, headers: &HeaderMap) -> bool {
        if self.loopback_hosts_only && !host_is_loopback(headers) {
            return false;
        }
        matches!(*method, Method::GET | Method::HEAD | Method::OPTIONS)
            || origin_header(headers)
                .is_none_or(|origin| origin_is_allowed(origin, headers, &self.cors_patterns))
    }

    /// Whether a GET or HEAD may reach a route with side effects. Same-origin requests
    /// and requests without fetch metadata (non-browser clients) pass; a cross-site or
    /// same-site browser request passes only with an allowed `Origin`.
    pub fn admits_browser_read(&self, headers: &HeaderMap) -> bool {
        match headers.get(SEC_FETCH_SITE).and_then(|v| v.to_str().ok()) {
            None | Some("same-origin" | "none") => true,
            Some(_) => origin_header(headers)
                .is_some_and(|origin| origin_is_allowed(origin, headers, &self.cors_patterns)),
        }
    }
}

pub async fn guard_requests(
    State(guard): State<Arc<RequestGuard>>,
    request: Request,
    next: Next,
) -> Response {
    if !guard.admits(request.method(), request.headers()) {
        return StatusCode::FORBIDDEN.into_response();
    }
    next.run(request).await
}

pub async fn guard_cross_site_reads(
    State(guard): State<Arc<RequestGuard>>,
    request: Request,
    next: Next,
) -> Response {
    if !guard.admits_browser_read(request.headers()) {
        return StatusCode::FORBIDDEN.into_response();
    }
    next.run(request).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::HeaderValue;

    fn headers(pairs: &[(&'static str, &str)]) -> HeaderMap {
        let mut map = HeaderMap::new();
        for (name, value) in pairs {
            map.insert(*name, HeaderValue::from_str(value).unwrap());
        }
        map
    }

    fn guard(loopback_hosts_only: bool) -> RequestGuard {
        RequestGuard {
            loopback_hosts_only,
            cors_patterns: vec![
                Pattern::new("app://localhost").unwrap(),
                Pattern::new("http://localhost:*").unwrap(),
            ],
        }
    }

    #[test]
    fn loopback_hosts() {
        for (host, expected) in [
            ("127.0.0.1", true),
            ("127.0.0.1:4343", true),
            ("localhost", true),
            ("LOCALHOST:1", true),
            ("[::1]", true),
            ("[::1]:4343", true),
            ("rebind.attacker.example:4343", false),
            ("localhost.attacker.example", false),
            ("127.0.0.1.attacker.example", false),
            ("attacker@localhost", false),
            ("127.0.0.2", false),
            ("", false),
        ] {
            assert_eq!(
                host_is_loopback(&headers(&[("host", host)])),
                expected,
                "{host}"
            );
        }
        assert!(!host_is_loopback(&HeaderMap::new()));
    }

    #[test]
    fn allowed_origins() {
        let patterns = guard(false).cors_patterns;
        for (origin, host, expected) in [
            ("app://localhost", "127.0.0.1:4141", true),
            ("http://localhost:5173", "127.0.0.1:4141", true),
            ("http://127.0.0.1:4343", "127.0.0.1:4343", true),
            ("https://rotki.example", "rotki.example", true),
            ("http://rotki.example", "rotki.example:80", true),
            ("https://attacker.example", "127.0.0.1:4343", false),
            ("http://127.0.0.1:4344", "127.0.0.1:4343", false),
            ("null", "127.0.0.1:4343", false),
            ("http://127.0.0.1:4343/x", "127.0.0.1:4343", false),
        ] {
            assert_eq!(
                origin_is_allowed(origin, &headers(&[("host", host)]), &patterns),
                expected,
                "{origin} on {host}"
            );
        }
        assert!(!origin_is_allowed(
            "http://127.0.0.1:4343",
            &HeaderMap::new(),
            &patterns
        ));
    }

    #[test]
    fn foreign_host_refused_only_when_loopback_only() {
        let rebound = headers(&[
            ("host", "rebind.attacker.example:4343"),
            ("origin", "http://rebind.attacker.example:4343"),
        ]);
        assert!(!guard(true).admits(&Method::GET, &rebound));
        assert!(!guard(true).admits(&Method::POST, &rebound));
        assert!(guard(false).admits(&Method::GET, &rebound));
        assert!(guard(true).admits(&Method::GET, &headers(&[("host", "127.0.0.1:4343")])));
    }

    #[test]
    fn cross_site_writes_refused() {
        let g = guard(true);
        for (origin, expected) in [
            (Some("https://attacker.example"), false),
            (Some("null"), false),
            (Some("app://localhost"), true),
            (None, true),
        ] {
            let mut request = headers(&[("host", "127.0.0.1:4343")]);
            if let Some(origin) = origin {
                request.insert("origin", HeaderValue::from_str(origin).unwrap());
            }
            assert_eq!(g.admits(&Method::POST, &request), expected, "{origin:?}");
        }
    }

    #[test]
    fn cross_site_reads_need_an_allowed_origin() {
        let g = guard(true);
        for (pairs, expected) in [
            (vec![("sec-fetch-site", "cross-site")], false),
            (
                vec![
                    ("sec-fetch-site", "cross-site"),
                    ("origin", "https://attacker.example"),
                ],
                false,
            ),
            (
                vec![
                    ("sec-fetch-site", "cross-site"),
                    ("origin", "app://localhost"),
                ],
                true,
            ),
            (vec![("sec-fetch-site", "same-origin")], true),
            (vec![], true), // non-browser clients send no fetch metadata
        ] {
            let mut pairs = pairs;
            pairs.push(("host", "127.0.0.1:4343"));
            assert_eq!(
                g.admits_browser_read(&headers(&pairs)),
                expected,
                "{pairs:?}"
            );
        }
    }
}
