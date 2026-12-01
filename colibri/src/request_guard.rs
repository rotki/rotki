//! Checks on where a browser request comes from, mirroring core's `request_guards`.
//!
//! CORS only decides whether a page may *read* a response. A simple request (a form
//! POST, a `no-cors` fetch, an `<img>`) still runs the handler, and a DNS-rebinding
//! page is same-origin with whatever `Host` it sends. So, on the stateful routes:
//!
//! - with `--api-loopback-hosts-only` (the desktop app), a `Host` that is not a
//!   loopback name is refused;
//! - a non-GET request carrying an `Origin` that is neither a configured CORS origin
//!   nor this API's own host is refused;
//! - a cross-site `HEAD /assets/icon`, which queries icon sources and writes files, is
//!   refused unless its `Origin` is allowed. The frontend sends it with `fetch`, which
//!   carries an `Origin`; `GET /assets/icon` is left alone because `<img>` loads it.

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

/// Whether the `Host` header names a loopback address. The port is not compared: a
/// DNS-rebinding page can only send its own hostname, so the name tells it apart.
pub fn host_is_loopback(headers: &HeaderMap) -> bool {
    let Some(host) = headers
        .get(header::HOST)
        .and_then(|value| value.to_str().ok())
    else {
        return false;
    };
    if host.contains('@') {
        return false;
    }
    let Ok(authority) = host.parse::<Authority>() else {
        return false;
    };
    LOOPBACK_HOSTS
        .iter()
        .any(|loopback| authority.host().eq_ignore_ascii_case(loopback))
}

fn default_port(scheme: &str) -> u16 {
    if scheme.eq_ignore_ascii_case("https") {
        443
    } else {
        80
    }
}

/// Whether `origin` may use this API: it matches a configured CORS pattern, or it is
/// an http(s) origin naming the request's own host and port.
pub fn origin_is_allowed(origin: &str, headers: &HeaderMap, cors_patterns: &[Pattern]) -> bool {
    if cors_patterns.iter().any(|pattern| pattern.matches(origin)) {
        return true;
    }
    let Ok(origin_uri) = origin.parse::<Uri>() else {
        return false;
    };
    let (Some(scheme), Some(origin_authority)) = (origin_uri.scheme_str(), origin_uri.authority())
    else {
        return false;
    };
    if !matches!(scheme, "http" | "https")
        || origin_uri
            .path_and_query()
            .is_some_and(|p| p.as_str() != "/")
    {
        return false;
    }
    let Some(host_authority) = headers
        .get(header::HOST)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<Authority>().ok())
    else {
        return false;
    };
    origin_authority
        .host()
        .eq_ignore_ascii_case(host_authority.host())
        && origin_authority
            .port_u16()
            .unwrap_or_else(|| default_port(scheme))
            == host_authority
                .port_u16()
                .unwrap_or_else(|| default_port(scheme))
}

fn origin_header(headers: &HeaderMap) -> Option<&str> {
    headers
        .get(header::ORIGIN)
        .map(|value| value.to_str().unwrap_or("null"))
}

impl RequestGuard {
    /// Whether a request may reach the stateful routes.
    pub fn admits(&self, method: &Method, path: &str, headers: &HeaderMap) -> bool {
        if self.loopback_hosts_only && !host_is_loopback(headers) {
            return false;
        }

        let origin = origin_header(headers);
        if !matches!(*method, Method::GET | Method::HEAD | Method::OPTIONS) {
            return origin
                .is_none_or(|origin| origin_is_allowed(origin, headers, &self.cors_patterns));
        }

        if *method == Method::HEAD && path == "/assets/icon" {
            let site = headers.get(SEC_FETCH_SITE).and_then(|v| v.to_str().ok());
            if !matches!(site, None | Some("same-origin") | Some("none")) {
                return origin
                    .is_some_and(|origin| origin_is_allowed(origin, headers, &self.cors_patterns));
            }
        }
        true
    }
}

pub async fn guard_requests(
    State(guard): State<Arc<RequestGuard>>,
    request: Request,
    next: Next,
) -> Response {
    if !guard.admits(request.method(), request.uri().path(), request.headers()) {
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
        for host in [
            "127.0.0.1",
            "127.0.0.1:4343",
            "localhost",
            "LOCALHOST:1",
            "[::1]",
            "[::1]:4343",
        ] {
            assert!(host_is_loopback(&headers(&[("host", host)])), "{host}");
        }
        for host in [
            "rebind.attacker.example:4343",
            "localhost.attacker.example",
            "127.0.0.1.attacker.example",
            "attacker@localhost",
            "127.0.0.2",
            "",
        ] {
            assert!(!host_is_loopback(&headers(&[("host", host)])), "{host}");
        }
        assert!(!host_is_loopback(&HeaderMap::new()));
    }

    #[test]
    fn allowed_origins() {
        let patterns = guard(false).cors_patterns;
        let host = |h: &str| headers(&[("host", h)]);
        assert!(origin_is_allowed(
            "app://localhost",
            &host("127.0.0.1:4141"),
            &patterns
        ));
        assert!(origin_is_allowed(
            "http://localhost:5173",
            &host("127.0.0.1:4141"),
            &patterns
        ));
        assert!(origin_is_allowed(
            "http://127.0.0.1:4343",
            &host("127.0.0.1:4343"),
            &patterns
        ));
        assert!(origin_is_allowed(
            "https://rotki.example",
            &host("rotki.example"),
            &patterns
        ));
        assert!(origin_is_allowed(
            "http://rotki.example",
            &host("rotki.example:80"),
            &patterns
        ));
        assert!(!origin_is_allowed(
            "https://attacker.example",
            &host("127.0.0.1:4343"),
            &patterns
        ));
        assert!(!origin_is_allowed(
            "http://127.0.0.1:4344",
            &host("127.0.0.1:4343"),
            &patterns
        ));
        assert!(!origin_is_allowed(
            "null",
            &host("127.0.0.1:4343"),
            &patterns
        ));
        assert!(!origin_is_allowed(
            "http://127.0.0.1:4343/x",
            &host("127.0.0.1:4343"),
            &patterns
        ));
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
        assert!(!guard(true).admits(&Method::GET, "/assets/ignored", &rebound));
        assert!(!guard(true).admits(&Method::POST, "/assets/mappings", &rebound));
        assert!(guard(false).admits(&Method::GET, "/assets/ignored", &rebound));
        assert!(guard(true).admits(
            &Method::GET,
            "/assets/ignored",
            &headers(&[("host", "127.0.0.1:4343")]),
        ));
    }

    #[test]
    fn cross_site_writes_refused() {
        let local = |origin: &str| headers(&[("host", "127.0.0.1:4343"), ("origin", origin)]);
        let g = guard(true);
        assert!(!g.admits(
            &Method::POST,
            "/user/logout",
            &local("https://attacker.example")
        ));
        assert!(!g.admits(&Method::POST, "/user/logout", &local("null")));
        assert!(g.admits(&Method::POST, "/user/logout", &local("app://localhost")));
        assert!(g.admits(
            &Method::POST,
            "/user/logout",
            &headers(&[("host", "127.0.0.1:4343")])
        ));
    }

    #[test]
    fn cross_site_icon_head_refused() {
        let g = guard(true);
        let img = headers(&[("host", "127.0.0.1:4343"), ("sec-fetch-site", "cross-site")]);
        assert!(!g.admits(&Method::HEAD, "/assets/icon", &img));
        // GET is what <img> loads: never refused for lacking an Origin
        assert!(g.admits(&Method::GET, "/assets/icon", &img));
        let app = headers(&[
            ("host", "127.0.0.1:4141"),
            ("sec-fetch-site", "cross-site"),
            ("origin", "app://localhost"),
        ]);
        assert!(g.admits(&Method::HEAD, "/assets/icon", &app));
        let foreign = headers(&[
            ("host", "127.0.0.1:4343"),
            ("sec-fetch-site", "cross-site"),
            ("origin", "https://attacker.example"),
        ]);
        assert!(!g.admits(&Method::HEAD, "/assets/icon", &foreign));
        // non-browser clients send no fetch metadata
        assert!(g.admits(
            &Method::HEAD,
            "/assets/icon",
            &headers(&[("host", "127.0.0.1:4343")])
        ));
    }
}
