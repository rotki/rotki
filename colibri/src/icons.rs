use crate::blockchain::{
    parse_asset_identifier, AssetAddress, EvmAddress, EvmInquirerManager, EvmNodeInquirer,
    SupportedBlockchain,
};
use crate::coingecko;
use crate::globaldb;
use axum::body::Bytes;
use axum::http::StatusCode;
use base64::{engine::general_purpose::STANDARD, Engine as _};
use log::{debug, error};
use reqwest::Client;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

const SMOLDAPP_BASE_URL: &str =
    "https://raw.githubusercontent.com/SmolDapp/tokenAssets/refs/heads/main/tokens";

// Selector for tokenURI(uint256) = keccak256("tokenURI(uint256)")[0:4]
const TOKENURI_SELECTOR: &str = "c87b56dd";

pub enum FileTypeError {
    UnsupportedFileType,
}

type IconHeaders = [(&'static str, &'static str); 4];

/// Response headers for an icon of the given extension.
///
/// Icons come from remote sources and user uploads, and an SVG can carry script.
/// `<img>` never runs it, but opening the icon URL directly would, on this API's
/// origin. The CSP sandbox and `nosniff` keep that from happening.
fn get_headers(extension: &str) -> Result<IconHeaders, FileTypeError> {
    let content_type = match extension {
        "png" => "image/png",
        "svg" => "image/svg+xml",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        _ => return Err(FileTypeError::UnsupportedFileType),
    };

    Ok([
        ("Content-Type", content_type),
        ("mimetype", content_type),
        ("X-Content-Type-Options", "nosniff"),
        (
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        ),
    ])
}

/// The extensions an icon file can have, in the order they are looked up
const ICON_EXTENSIONS: [&str; 6] = ["png", "svg", "jpg", "jpeg", "gif", "webp"];

/// Extension of the empty file marking that no source had an icon for the asset. It is a
/// negative cache that stops assets without an icon from being queried remotely each time
/// they are shown. Its modification time is when the icon was last queried.
const NOT_FOUND_MARKER_EXTENSION: &str = "notfound";

/// The result of querying a remote source for an icon
#[derive(Debug, PartialEq)]
pub enum IconQuery {
    Found(Bytes, &'static str),
    /// The source answered that it has no icon for the asset
    NotFound,
    /// The source could not answer, e.g. due to rate limiting, a server error or a timeout.
    /// It is not known whether the icon exists, so it is not marked as missing.
    Failed,
}

impl IconQuery {
    /// An empty body is no icon, and writing it would turn it into a not found marker
    pub fn from_bytes(bytes: Bytes, extension: &'static str) -> Self {
        if bytes.is_empty() {
            IconQuery::NotFound
        } else {
            IconQuery::Found(bytes, extension)
        }
    }
}

async fn smoldapp_image_query(client: &Client, url: &str, extension: &'static str) -> IconQuery {
    debug!("Querying {}", url);
    match client
        .get(url)
        .timeout(Duration::from_secs(10))
        .send()
        .await
    {
        Ok(response) => {
            let status = response.status();
            if status.is_success() {
                match response.bytes().await {
                    Ok(bytes) => return IconQuery::from_bytes(bytes, extension),
                    Err(e) => error!("Failed to read the response of {} due to {}", url, e),
                }
            } else if status == StatusCode::NOT_FOUND {
                debug!("No SmolDapp icon found at {}", url);
                return IconQuery::NotFound;
            } else if let Ok(text) = response.text().await {
                error!(
                    "Got non success response status when querying SmolDapp for {}. {} - {}",
                    url, status, text
                );
            } else {
                error!("Got non success response status {}", status);
            }
        }
        Err(e) => {
            error!("Got error {} after querying {}", e, url);
        }
    }

    IconQuery::Failed
}

async fn query_token_icon_and_extension(
    chain_id: u64,
    address: AssetAddress,
    base_url: &str,
) -> IconQuery {
    let client = crate::http::client();
    let address_str = address.as_str();

    let urls = vec![
        (
            format!("{}/{}/{}/logo.svg", base_url, chain_id, address_str),
            "svg",
        ),
        (
            format!("{}/{}/{}/logo-32.png", base_url, chain_id, address_str),
            "png",
        ),
    ];

    let mut result = IconQuery::NotFound;
    for (url, extension) in urls {
        match smoldapp_image_query(&client, &url, extension).await {
            found @ IconQuery::Found(..) => return found,
            IconQuery::Failed => result = IconQuery::Failed,
            IconQuery::NotFound => {}
        }
    }

    result
}

/// Build the calldata for a tokenURI(uint256) call.
fn build_token_uri_calldata(token_id: &str) -> Option<String> {
    if token_id.is_empty() {
        return None;
    }

    let mut encoded = [0_u8; 32];
    for digit in token_id.bytes() {
        if !digit.is_ascii_digit() {
            return None;
        }
        let mut carry = u16::from(digit - b'0');
        for byte in encoded.iter_mut().rev() {
            let value = u16::from(*byte) * 10 + carry;
            *byte = value as u8;
            carry = value >> 8;
        }
        if carry != 0 {
            return None;
        }
    }

    Some(format!("0x{TOKENURI_SELECTOR}{}", hex::encode(encoded)))
}

/// Make a raw JSON-RPC eth_call to an RPC endpoint.
async fn eth_call(endpoint: &str, to: &EvmAddress, data: &str) -> Result<String, String> {
    let client = crate::http::builder()
        .timeout(Duration::from_secs(10))
        .build()
        .map_err(|e| format!("Failed to build HTTP client: {e}"))?;

    let body = serde_json::json!({
        "jsonrpc": "2.0",
        "method": "eth_call",
        "params": [{"to": to.to_string(), "data": data}, "latest"],
        "id": 1,
    });

    let response = client
        .post(endpoint)
        .json(&body)
        .send()
        .await
        .map_err(|e| format!("HTTP request failed: {e}"))?;

    let status = response.status();
    if !status.is_success() {
        return Err(format!("HTTP error {status}"));
    }

    let json: serde_json::Value = response
        .json()
        .await
        .map_err(|e| format!("Failed to parse JSON response: {e}"))?;

    if let Some(error) = json.get("error") {
        return Err(format!("RPC error: {error}"));
    }

    json.get("result")
        .and_then(|v| v.as_str())
        .map(String::from)
        .ok_or_else(|| "Missing or invalid 'result' field in RPC response".to_string())
}

/// Decode an ABI-encoded string from an eth_call hex result.
/// ABI string: 32-byte offset + 32-byte length + string data (padded).
fn decode_abi_string(hex_result: &str) -> Option<String> {
    let bytes = hex::decode(hex_result.strip_prefix("0x").unwrap_or(hex_result)).ok()?;
    if bytes.len() < 64 {
        return None;
    }
    let offset = u32::from_be_bytes(bytes[28..32].try_into().ok()?) as usize;
    if offset + 32 > bytes.len() {
        return None;
    }
    let str_start = offset + 32;
    let str_len = u32::from_be_bytes(bytes[offset + 28..offset + 32].try_into().ok()?) as usize;
    if str_start + str_len > bytes.len() {
        return None;
    }
    String::from_utf8(bytes[str_start..str_start + str_len].to_vec()).ok()
}

/// Queries a Uniswap V3 or V4 NFT position for its SVG icon via raw JSON-RPC eth_call.
async fn query_uniswap_position_icon(
    chain_id: u64,
    token_id: &str,
    contract_address: EvmAddress,
    inquirer: Arc<EvmNodeInquirer>,
) -> Option<(Bytes, &'static str)> {
    let calldata = build_token_uri_calldata(token_id)
        .ok_or_else(|| {
            error!(
                "Invalid token ID '{}' for NFT position on chain ID {} ({})",
                token_id,
                chain_id,
                inquirer.blockchain.as_str()
            )
        })
        .ok()?;

    for node in inquirer.rpc_nodes.read().await.clone() {
        let result = match eth_call(&node.endpoint, &contract_address, &calldata).await {
            Ok(r) => r,
            Err(e) => {
                let error_message = e.to_lowercase();
                let error_patterns = [
                    "function selector was not recognized",
                    "invalid function signature",
                    "contract code",
                    "execution reverted",
                ];
                if error_patterns.iter().any(|&p| error_message.contains(p)) {
                    error!(
                        "Contract appears to be malformed or not a valid Uniswap V3/V4 NFT Manager: {} - token ID {} on contract {}",
                        e, token_id, contract_address
                    );
                    break;
                } else {
                    error!(
                        "RPC call to tokenURI failed on node '{}' (endpoint: {}) for token ID {} on contract {}: {}",
                        node.name, node.endpoint, token_id, contract_address, e
                    );
                    continue;
                }
            }
        };

        let token_uri = match decode_abi_string(result.trim()) {
            Some(uri) => uri,
            None => {
                error!(
                    "Failed to decode ABI string from RPC response on node '{}' for token ID {} on contract {}: {}",
                    node.name, token_id, contract_address, result
                );
                continue;
            }
        };

        let Some(base64_str) = token_uri.strip_prefix("data:application/json;base64,") else {
            error!("Invalid token URI format from node '{}' for token ID {} on contract {}: URI does not start with 'data:application/json;base64,'",
                node.name, token_id, contract_address);
            break;
        };

        let json_data: serde_json::Value = match STANDARD.decode(base64_str) {
            Ok(bytes) => {
                match serde_json::from_slice(&bytes) {
                    Ok(json) => json,
                    Err(e) => {
                        error!("Failed to parse JSON from node '{}' for token ID {} on contract {}: {}",
                       node.name, token_id, contract_address, e);
                        break;
                    }
                }
            }
            Err(e) => {
                error!("Failed to decode base64 JSON from node '{}' for token ID {} on contract {}: {}",
                       node.name, token_id, contract_address, e);
                break;
            }
        };

        let image_base64 = match json_data.get("image").and_then(|v| v.as_str()) {
            Some(uri) => match uri.strip_prefix("data:image/svg+xml;base64,") {
                Some(data) => data,
                None => {
                    error!("Invalid image URI format from node '{}' for token ID {} on contract {}: URI does not start with 'data:image/svg+xml;base64,'",
                       node.name, token_id, contract_address);
                    break;
                }
            },
            None => {
                error!(
                    "No 'image' field in JSON from node '{}' for token ID {} on contract {}",
                    node.name, token_id, contract_address
                );
                break;
            }
        };

        match STANDARD.decode(image_base64) {
            Ok(image_data) => return Some((Bytes::from(image_data), "svg")),
            Err(e) => {
                error!("Failed to decode base64 SVG image from node '{}' for token ID {} on contract {}: {}",
                       node.name, token_id, contract_address, e);
                break;
            }
        }
    }
    None
}

fn url_encode_identifier(input: &str) -> String {
    input
        .chars()
        .map(|c| match c {
            'a'..='z' | 'A'..='Z' | '0'..='9' | '-' | '_' | '.' | '~' => c.to_string(),
            _ => format!("%{:02X}", c as u8),
        })
        .collect()
}

// Find the icon in the custom path if existing, otherwise find the icon in the normal path
pub async fn find_icon(datadir: &Path, normalpath: &Path, asset_id: &str) -> Option<PathBuf> {
    let custom_path = datadir
        .join("images/assets/custom/")
        .join(url_encode_identifier(asset_id));
    if let Some(asset_path) = search_icon_in_path(&custom_path).await {
        return Some(asset_path);
    }

    search_icon_in_path(normalpath).await
}

/// Path of the icon file with the given extension. The extension is appended to the path,
/// which has none, instead of being set with `with_extension` since an identifier may
/// contain dots.
fn icon_file_path(path: &Path, extension: &str) -> PathBuf {
    let mut file_path = path.as_os_str().to_owned();
    file_path.push(".");
    file_path.push(extension);
    PathBuf::from(file_path)
}

/// Find the icon file of the extensionless path. Empty files are not icons and are skipped.
async fn search_icon_in_path(path: &Path) -> Option<PathBuf> {
    for extension in ICON_EXTENSIONS {
        let icon_path = icon_file_path(path, extension);
        if tokio::fs::metadata(&icon_path)
            .await
            .is_ok_and(|m| m.is_file() && m.len() > 0)
        {
            return Some(icon_path);
        }
    }
    None
}

/// Returns the not found marker of the extensionless icon path and its metadata if it exists
pub async fn find_not_found_marker(path: &Path) -> Option<(PathBuf, std::fs::Metadata)> {
    let marker_path = icon_file_path(path, NOT_FOUND_MARKER_EXTENSION);
    let metadata = tokio::fs::metadata(&marker_path).await.ok()?;
    Some((marker_path, metadata))
}

/// Given the path for an icon return its bytes and the extension of the file
async fn retrieve_icon_bytes(path: PathBuf) -> Option<(Bytes, String)> {
    if let Some(extension) = path.extension() {
        if let Some(ext_str) = extension.to_str() {
            if let Ok(contents) = tokio::fs::read(path.as_path()).await {
                return Some((Bytes::from(contents), ext_str.to_string()));
            }
        }
    }

    None
}

/// Returns the main asset of the collection the asset belongs to, or the asset itself
pub async fn get_collection_main_asset(asset_id: &str, globaldb: &globaldb::GlobalDB) -> String {
    match globaldb.get_collection_main_asset(asset_id).await {
        Err(e) => {
            error!(
                "Failed to get collection main asset id for {} due to {}",
                asset_id, e
            );
            asset_id.to_string()
        }
        Ok(result) => result.unwrap_or_else(|| asset_id.to_string()),
    }
}

pub async fn get_asset_path(
    asset_id: &str,
    data_dir: &Path,
    resolve_collection: bool,
    globaldb: &globaldb::GlobalDB,
) -> PathBuf {
    let new_asset_id: String = if resolve_collection {
        get_collection_main_asset(asset_id, globaldb).await
    } else {
        asset_id.to_string()
    };

    const ASSETS_PATH: &str = "images/assets/all/";
    data_dir
        .join(ASSETS_PATH)
        .join(format!("{}_small", url_encode_identifier(&new_asset_id)))
}

/// Gets the given icon from the user's system if it's already
/// downloaded or asks for it from the icon sources. Returns it if found
pub async fn get_icon(
    data_dir: PathBuf,
    asset_id: &str,
    match_header: Option<String>,
    asset_path: PathBuf,
    globaldb: &globaldb::GlobalDB,
) -> (StatusCode, Option<IconHeaders>, Option<Bytes>) {
    let Some((bytes, extension)) =
        resolve_icon_bytes(data_dir.as_path(), asset_id, &asset_path, globaldb).await
    else {
        return (StatusCode::NOT_FOUND, None, None);
    };
    let headers = match get_headers(&extension) {
        Err(FileTypeError::UnsupportedFileType) => {
            return (StatusCode::NOT_FOUND, None, None);
        }
        Ok(headers) => headers,
    };
    let hash = format!("{:x}", md5::compute(&bytes));
    if match_header.as_ref().is_none_or(|h| hash != *h) {
        return (StatusCode::OK, Some(headers), Some(bytes));
    }
    (StatusCode::NOT_MODIFIED, Some(headers), None)
}

async fn resolve_icon_bytes(
    data_dir: &Path,
    asset_id: &str,
    asset_path: &Path,
    globaldb: &globaldb::GlobalDB,
) -> Option<(Bytes, String)> {
    if let Some(result) = read_icon_bytes(data_dir, asset_path, asset_id).await {
        if !result.0.is_empty() {
            return Some(result);
        }
    }

    let underlying_id = match globaldb
        .get_single_underlying_token_with_protocol(asset_id)
        .await
    {
        Ok(Some(underlying_id)) => underlying_id,
        Ok(None) => return None,
        Err(e) => {
            error!(
                "Failed to query underlying token for {} due to {}",
                asset_id, e
            );
            return None;
        }
    };
    let underlying_path = get_asset_path(&underlying_id, data_dir, false, globaldb).await;
    read_icon_bytes(data_dir, &underlying_path, &underlying_id).await
}

async fn read_icon_bytes(
    data_dir: &Path,
    asset_path: &Path,
    asset_id: &str,
) -> Option<(Bytes, String)> {
    let found_path = find_icon(data_dir, asset_path, asset_id).await?;
    retrieve_icon_bytes(found_path).await
}

/// Writes the icon with the given extension and removes the files of the icon with any
/// other extension and its not found marker. The icon is written to a temporary file first
/// so that a lookup never sees it partially written.
async fn write_icon_to_file(path: &Path, extension: &str, icon_bytes: &[u8]) {
    let icon_path = icon_file_path(path, extension);
    let tmp_path = icon_file_path(path, &format!("{extension}.tmp"));
    if let Err(e) = async {
        tokio::fs::write(&tmp_path, icon_bytes).await?;
        tokio::fs::rename(&tmp_path, &icon_path).await
    }
    .await
    {
        error!(
            "Unable to write {} to the file system due to {}",
            icon_path.display(),
            e
        );
        let _ = tokio::fs::remove_file(&tmp_path).await;
        return;
    }

    for other_extension in ICON_EXTENSIONS
        .iter()
        .chain([&NOT_FOUND_MARKER_EXTENSION])
        .filter(|x| **x != extension)
    {
        let other_path = icon_file_path(path, other_extension);
        if let Err(e) = tokio::fs::remove_file(&other_path).await {
            if e.kind() != std::io::ErrorKind::NotFound {
                error!("Unable to remove {} due to {}", other_path.display(), e);
            }
        }
    }
}

/// Writes the not found marker to record that no source had the icon, unless an icon
/// exists, which can happen if another query found it in the meantime.
async fn write_not_found_marker(path: &Path) {
    if let Some(existing_path) = search_icon_in_path(path).await {
        debug!(
            "Not writing not found marker for {} since {} exists",
            path.display(),
            existing_path.display()
        );
        return;
    }

    let marker_path = icon_file_path(path, NOT_FOUND_MARKER_EXTENSION);
    match tokio::fs::write(&marker_path, []).await {
        Ok(()) => debug!("Wrote not found marker {}", marker_path.display()),
        Err(e) => error!(
            "Unable to write not found marker {} due to {}",
            marker_path.display(),
            e
        ),
    }
}

/// Query icon remotely from various sources in order of preference.
pub async fn query_icon_remotely(
    asset_id: String,
    path: PathBuf,
    coingecko: Arc<coingecko::Coingecko>,
    evm_inquirer_manager: Arc<EvmInquirerManager>,
) {
    let mut source_failed = false;
    // 1. First check for well-known tokens with hardcoded URLs
    if let Some((url, extension)) = match asset_id.as_str() {
        "ETH" | "ETH2" => Some(("https://raw.githubusercontent.com/rotki/data/develop/assets/icons/eth.png", "png")),
        "BTC" => Some(("https://raw.githubusercontent.com/rotki/data/develop/assets/icons/btc.png", "png")),
        "SUI" => Some(("https://raw.githubusercontent.com/rotki/data/develop/assets/icons/sui.png", "png")),
        "TIA" => Some(("https://raw.githubusercontent.com/rotki/data/develop/assets/icons/tia.png", "png")),
        "DOT" => Some(("https://raw.githubusercontent.com/rotki/data/develop/assets/icons/dot.png", "png")),
        "SOL" => Some(("https://raw.githubusercontent.com/SmolDapp/tokenAssets/main/tokens/1151111081099710/So11111111111111111111111111111111111111112/logo.svg", "svg")),
        "eip155:1/erc20:0x455e53CBB86018Ac2B8092FdCd39d8444aFFC3F6" => Some(("https://raw.githubusercontent.com/SmolDapp/tokenAssets/refs/heads/main/chains/1101/logo.svg", "svg")),  // polygon
        _ => None
    } {
        match smoldapp_image_query(&crate::http::client(), url, extension).await {
            IconQuery::Found(icon_bytes, extension) => {
                return write_icon_to_file(&path, extension, &icon_bytes).await;
            }
            IconQuery::Failed => source_failed = true,
            IconQuery::NotFound => {}
        }
    }

    // Parse asset identifier for EVM-based assets
    if let Some(asset_info) = parse_asset_identifier(&asset_id) {
        // Handle NFTs - only check for Uniswap V3 if we have a token ID
        if let Some(token_id) = &asset_info.token_id {
            if let Ok(true) = evm_inquirer_manager
                .globaldb
                .is_uniswap_position(&asset_id)
                .await
            {
                debug!(
                    "Detected potential Uniswap V3/V4 position NFT: {}",
                    asset_id
                );
                if let Some(blockchain) = SupportedBlockchain::from_chain_id(asset_info.chain_id) {
                    let inquirer = evm_inquirer_manager.get_or_init_inquirer(blockchain).await;
                    // Uniswap positions are only on EVM chains
                    if let AssetAddress::Evm(evm_address) = asset_info.contract_address {
                        if let Some((icon_bytes, extension)) = query_uniswap_position_icon(
                            asset_info.chain_id,
                            token_id,
                            evm_address,
                            inquirer,
                        )
                        .await
                        {
                            return write_icon_to_file(&path, extension, &icon_bytes).await;
                        }
                    }
                } else {
                    debug!(
                        "Unsupported chain ID {} for Uniswap NFT: {}",
                        asset_info.chain_id, asset_id
                    );
                }
            }
        }

        // For all token types, try SmolDapp
        match query_token_icon_and_extension(
            asset_info.chain_id,
            asset_info.contract_address,
            SMOLDAPP_BASE_URL,
        )
        .await
        {
            IconQuery::Found(icon_bytes, extension) => {
                return write_icon_to_file(&path, extension, &icon_bytes).await;
            }
            IconQuery::Failed => source_failed = true,
            IconQuery::NotFound => {}
        }
    }

    // As a last resort, try coingecko
    match coingecko.query_asset_image(&asset_id).await {
        IconQuery::Found(icon_bytes, extension) => {
            return write_icon_to_file(&path, extension, &icon_bytes).await;
        }
        IconQuery::Failed => source_failed = true,
        IconQuery::NotFound => {}
    }

    if source_failed {
        debug!(
            "Icon not found for asset {} but a source failed. Not writing not found marker so it is queried again",
            asset_id
        );
        return;
    }

    debug!("Icon not found for asset {}", asset_id);
    write_not_found_marker(path.as_path()).await;
}

#[cfg(test)]
mod tests {
    use crate::blockchain::{AssetAddress, EvmAddress, EvmNodeInquirer, SupportedBlockchain};
    use crate::create_globaldb;
    use crate::icons::{
        build_token_uri_calldata, decode_abi_string, find_not_found_marker, get_asset_path,
        query_token_icon_and_extension, query_uniswap_position_icon, search_icon_in_path,
        write_icon_to_file, write_not_found_marker, IconQuery, TOKENURI_SELECTOR,
    };
    use axum::body::Bytes;
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    use std::path::Path;
    use std::sync::Arc;

    /// Parse a checksummed address string (replaces `address!` macro in tests).
    fn test_address(s: &str) -> EvmAddress {
        EvmAddress::parse_checksummed(s).expect("valid checksummed address")
    }

    #[test]
    fn test_build_token_uri_calldata() {
        let calldata = build_token_uri_calldata("150").unwrap();
        assert_eq!(
            calldata,
            format!(
                "0x{TOKENURI_SELECTOR}0000000000000000000000000000000000000000000000000000000000000096"
            )
        );
        let calldata = build_token_uri_calldata("61908").unwrap();
        assert_eq!(
            calldata,
            format!(
                "0x{TOKENURI_SELECTOR}000000000000000000000000000000000000000000000000000000000000f1d4"
            )
        );
        assert_eq!(
            build_token_uri_calldata(
                "115792089237316195423570985008687907853269984665640564039457584007913129639935",
            ),
            Some(format!("0x{TOKENURI_SELECTOR}{}", "f".repeat(64))),
        );
        assert_eq!(
            build_token_uri_calldata(
                "115792089237316195423570985008687907853269984665640564039457584007913129639936",
            ),
            None,
        );
    }

    #[test]
    fn test_decode_abi_string() {
        // ABI-encoded "hello": offset=0x20, length=5, data="hello", padded to 32
        let hex = "0x\
            0000000000000000000000000000000000000000000000000000000000000020\
            0000000000000000000000000000000000000000000000000000000000000005\
            68656c6c6f000000000000000000000000000000000000000000000000000000";
        assert_eq!(decode_abi_string(hex), Some("hello".to_string()));
    }

    #[tokio::test]
    async fn test_smoldapp_icons() {
        let mut server = mockito::Server::new_async().await;
        let chain = 100;
        let address = test_address("0x177127622c4A00F3d409B75571e12cB3c8973d3c");
        let data = b"cowswap_icon";

        // mock successful query
        server
            .mock(
                "GET",
                format!(
                    "/{}/{}/logo.svg",
                    chain,
                    address.to_string().to_ascii_lowercase()
                )
                .as_str(),
            )
            .with_body(data)
            .create();

        let r = query_token_icon_and_extension(
            chain,
            AssetAddress::Evm(address),
            server.url().as_str(),
        )
        .await;
        assert_eq!(r, IconQuery::Found(Bytes::from_static(data), "svg"));

        // mock bad query
        for file in ["logo.svg", "logo-32.png"] {
            server
                .mock("GET", format!("/{}/{}/{}", 10, address, file).as_str())
                .with_status(404)
                .create();
        }
        let r =
            query_token_icon_and_extension(10, AssetAddress::Evm(address), server.url().as_str())
                .await;
        assert_eq!(r, IconQuery::NotFound);

        // a rate limited query is a failure, not a missing icon
        server
            .mock("GET", format!("/{}/{}/logo.svg", 42, address).as_str())
            .with_status(429)
            .create();
        let r =
            query_token_icon_and_extension(42, AssetAddress::Evm(address), server.url().as_str())
                .await;
        assert_eq!(r, IconQuery::Failed);
    }

    /// Empty files are not icons, so one left next to an icon must not hide it
    #[tokio::test]
    async fn test_search_icon_skips_empty_files() {
        let tmp_dir = tempfile::tempdir().unwrap();
        let path = tmp_dir.path().join("MON_small");
        // png is looked up before svg, so an empty png checks that it is skipped
        tokio::fs::write(tmp_dir.path().join("MON_small.png"), [])
            .await
            .unwrap();
        assert_eq!(search_icon_in_path(&path).await, None);

        tokio::fs::write(tmp_dir.path().join("MON_small.svg"), b"icon")
            .await
            .unwrap();
        assert_eq!(
            search_icon_in_path(&path).await,
            Some(tmp_dir.path().join("MON_small.svg")),
        );
        assert_eq!(
            search_icon_in_path(&tmp_dir.path().join("BTC_small")).await,
            None
        );
    }

    /// Writing an icon removes the not found marker, and a marker is never
    /// written next to an existing icon
    #[tokio::test]
    async fn test_write_icon_and_marker() {
        let tmp_dir = tempfile::tempdir().unwrap();
        let path = tmp_dir.path().join("USDC.e_small");
        let (png_path, marker_path) = (
            tmp_dir.path().join("USDC.e_small.png"),
            tmp_dir.path().join("USDC.e_small.notfound"),
        );
        write_not_found_marker(&path).await;
        assert_eq!(tokio::fs::read(&marker_path).await.unwrap(), b"");
        assert_eq!(
            find_not_found_marker(&path).await.map(|(x, _)| x),
            Some(marker_path.clone()),
        );
        assert_eq!(search_icon_in_path(&path).await, None);

        write_icon_to_file(&path, "png", b"icon").await;
        assert_eq!(tokio::fs::read(&png_path).await.unwrap(), b"icon");
        assert!(!marker_path.exists());

        write_not_found_marker(&path).await;
        assert!(!marker_path.exists());
        assert_eq!(tokio::fs::read(&png_path).await.unwrap(), b"icon");
        assert_eq!(std::fs::read_dir(tmp_dir.path()).unwrap().count(), 1);
    }

    #[tokio::test]
    async fn test_collection_flag() {
        let (globaldb, _tmp_dir) = create_globaldb!().await.unwrap();
        let asset_id = "XDAI";
        let base_path = Path::new("/fake/base/path");
        let mut icon_path = get_asset_path(asset_id, base_path, false, &globaldb).await;
        assert_eq!(base_path.join("images/assets/all/XDAI_small"), icon_path);
        icon_path = get_asset_path(asset_id, base_path, true, &globaldb).await;
        assert_eq!(base_path.join("images/assets/all/eip155%3A1%2Ferc20%3A0x6B175474E89094C44Da98b954EedeAC495271d0F_small"), icon_path);
    }

    #[tokio::test]
    async fn test_uniswap_v3_position_icon() {
        // the base64 image extracted by manually calling tokenURI on etherscan for token_id=150 and converting it to JSON.
        let expected_image_bytes =  Bytes::from(STANDARD.decode("PHN2ZyB3aWR0aD0iMjkwIiBoZWlnaHQ9IjUwMCIgdmlld0JveD0iMCAwIDI5MCA1MDAiIHhtbG5zPSJodHRwOi8vd3d3LnczLm9yZy8yMDAwL3N2ZyIgeG1sbnM6eGxpbms9J2h0dHA6Ly93d3cudzMub3JnLzE5OTkveGxpbmsnPjxkZWZzPjxmaWx0ZXIgaWQ9ImYxIj48ZmVJbWFnZSByZXN1bHQ9InAwIiB4bGluazpocmVmPSJkYXRhOmltYWdlL3N2Zyt4bWw7YmFzZTY0LFBITjJaeUIzYVdSMGFEMG5Namt3SnlCb1pXbG5hSFE5SnpVd01DY2dkbWxsZDBKdmVEMG5NQ0F3SURJNU1DQTFNREFuSUhodGJHNXpQU2RvZEhSd09pOHZkM2QzTG5jekxtOXlaeTh5TURBd0wzTjJaeWMrUEhKbFkzUWdkMmxrZEdnOUp6STVNSEI0SnlCb1pXbG5hSFE5SnpVd01IQjRKeUJtYVd4c1BTY2paRGxoWVdWakp5OCtQQzl6ZG1jKyIvPjxmZUltYWdlIHJlc3VsdD0icDEiIHhsaW5rOmhyZWY9ImRhdGE6aW1hZ2Uvc3ZnK3htbDtiYXNlNjQsUEhOMlp5QjNhV1IwYUQwbk1qa3dKeUJvWldsbmFIUTlKelV3TUNjZ2RtbGxkMEp2ZUQwbk1DQXdJREk1TUNBMU1EQW5JSGh0Ykc1elBTZG9kSFJ3T2k4dmQzZDNMbmN6TG05eVp5OHlNREF3TDNOMlp5YytQR05wY21Oc1pTQmplRDBuTVRJeUp5QmplVDBuTVRBd0p5QnlQU2N4TWpCd2VDY2dabWxzYkQwbkl6UXlNREF3TUNjdlBqd3ZjM1puUGc9PSIvPjxmZUltYWdlIHJlc3VsdD0icDIiIHhsaW5rOmhyZWY9ImRhdGE6aW1hZ2Uvc3ZnK3htbDtiYXNlNjQsUEhOMlp5QjNhV1IwYUQwbk1qa3dKeUJvWldsbmFIUTlKelV3TUNjZ2RtbGxkMEp2ZUQwbk1DQXdJREk1TUNBMU1EQW5JSGh0Ykc1elBTZG9kSFJ3T2k4dmQzZDNMbmN6TG05eVp5OHlNREF3TDNOMlp5YytQR05wY21Oc1pTQmplRDBuTWpJNEp5QmplVDBuTVRBd0p5QnlQU2N4TWpCd2VDY2dabWxzYkQwbkl6RXdZalpqWVNjdlBqd3ZjM1puUGc9PSIgLz48ZmVJbWFnZSByZXN1bHQ9InAzIiB4bGluazpocmVmPSJkYXRhOmltYWdlL3N2Zyt4bWw7YmFzZTY0LFBITjJaeUIzYVdSMGFEMG5Namt3SnlCb1pXbG5hSFE5SnpVd01DY2dkbWxsZDBKdmVEMG5NQ0F3SURJNU1DQTFNREFuSUhodGJHNXpQU2RvZEhSd09pOHZkM2QzTG5jekxtOXlaeTh5TURBd0wzTjJaeWMrUEdOcGNtTnNaU0JqZUQwbk1UZ3lKeUJqZVQwbk1UQXdKeUJ5UFNjeE1EQndlQ2NnWm1sc2JEMG5JekF3TURBd05pY3ZQand2YzNablBnPT0iIC8+PGZlQmxlbmQgbW9kZT0ib3ZlcmxheSIgaW49InAwIiBpbjI9InAxIiAvPjxmZUJsZW5kIG1vZGU9ImV4Y2x1c2lvbiIgaW4yPSJwMiIgLz48ZmVCbGVuZCBtb2RlPSJvdmVybGF5IiBpbjI9InAzIiByZXN1bHQ9ImJsZW5kT3V0IiAvPjxmZUdhdXNzaWFuQmx1ciBpbj0iYmxlbmRPdXQiIHN0ZERldmlhdGlvbj0iNDIiIC8+PC9maWx0ZXI+IDxjbGlwUGF0aCBpZD0iY29ybmVycyI+PHJlY3Qgd2lkdGg9IjI5MCIgaGVpZ2h0PSI1MDAiIHJ4PSI0MiIgcnk9IjQyIiAvPjwvY2xpcFBhdGg+PHBhdGggaWQ9InRleHQtcGF0aC1hIiBkPSJNNDAgMTIgSDI1MCBBMjggMjggMCAwIDEgMjc4IDQwIFY0NjAgQTI4IDI4IDAgMCAxIDI1MCA0ODggSDQwIEEyOCAyOCAwIDAgMSAxMiA0NjAgVjQwIEEyOCAyOCAwIDAgMSA0MCAxMiB6IiAvPjxwYXRoIGlkPSJtaW5pbWFwIiBkPSJNMjM0IDQ0NEMyMzQgNDU3Ljk0OSAyNDIuMjEgNDYzIDI1MyA0NjMiIC8+PGZpbHRlciBpZD0idG9wLXJlZ2lvbi1ibHVyIj48ZmVHYXVzc2lhbkJsdXIgaW49IlNvdXJjZUdyYXBoaWMiIHN0ZERldmlhdGlvbj0iMjQiIC8+PC9maWx0ZXI+PGxpbmVhckdyYWRpZW50IGlkPSJncmFkLXVwIiB4MT0iMSIgeDI9IjAiIHkxPSIxIiB5Mj0iMCI+PHN0b3Agb2Zmc2V0PSIwLjAiIHN0b3AtY29sb3I9IndoaXRlIiBzdG9wLW9wYWNpdHk9IjEiIC8+PHN0b3Agb2Zmc2V0PSIuOSIgc3RvcC1jb2xvcj0id2hpdGUiIHN0b3Atb3BhY2l0eT0iMCIgLz48L2xpbmVhckdyYWRpZW50PjxsaW5lYXJHcmFkaWVudCBpZD0iZ3JhZC1kb3duIiB4MT0iMCIgeDI9IjEiIHkxPSIwIiB5Mj0iMSI+PHN0b3Agb2Zmc2V0PSIwLjAiIHN0b3AtY29sb3I9IndoaXRlIiBzdG9wLW9wYWNpdHk9IjEiIC8+PHN0b3Agb2Zmc2V0PSIwLjkiIHN0b3AtY29sb3I9IndoaXRlIiBzdG9wLW9wYWNpdHk9IjAiIC8+PC9saW5lYXJHcmFkaWVudD48bWFzayBpZD0iZmFkZS11cCIgbWFza0NvbnRlbnRVbml0cz0ib2JqZWN0Qm91bmRpbmdCb3giPjxyZWN0IHdpZHRoPSIxIiBoZWlnaHQ9IjEiIGZpbGw9InVybCgjZ3JhZC11cCkiIC8+PC9tYXNrPjxtYXNrIGlkPSJmYWRlLWRvd24iIG1hc2tDb250ZW50VW5pdHM9Im9iamVjdEJvdW5kaW5nQm94Ij48cmVjdCB3aWR0aD0iMSIgaGVpZ2h0PSIxIiBmaWxsPSJ1cmwoI2dyYWQtZG93bikiIC8+PC9tYXNrPjxtYXNrIGlkPSJub25lIiBtYXNrQ29udGVudFVuaXRzPSJvYmplY3RCb3VuZGluZ0JveCI+PHJlY3Qgd2lkdGg9IjEiIGhlaWdodD0iMSIgZmlsbD0id2hpdGUiIC8+PC9tYXNrPjxsaW5lYXJHcmFkaWVudCBpZD0iZ3JhZC1zeW1ib2wiPjxzdG9wIG9mZnNldD0iMC43IiBzdG9wLWNvbG9yPSJ3aGl0ZSIgc3RvcC1vcGFjaXR5PSIxIiAvPjxzdG9wIG9mZnNldD0iLjk1IiBzdG9wLWNvbG9yPSJ3aGl0ZSIgc3RvcC1vcGFjaXR5PSIwIiAvPjwvbGluZWFyR3JhZGllbnQ+PG1hc2sgaWQ9ImZhZGUtc3ltYm9sIiBtYXNrQ29udGVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+PHJlY3Qgd2lkdGg9IjI5MHB4IiBoZWlnaHQ9IjIwMHB4IiBmaWxsPSJ1cmwoI2dyYWQtc3ltYm9sKSIgLz48L21hc2s+PC9kZWZzPjxnIGNsaXAtcGF0aD0idXJsKCNjb3JuZXJzKSI+PHJlY3QgZmlsbD0iZDlhYWVjIiB4PSIwcHgiIHk9IjBweCIgd2lkdGg9IjI5MHB4IiBoZWlnaHQ9IjUwMHB4IiAvPjxyZWN0IHN0eWxlPSJmaWx0ZXI6IHVybCgjZjEpIiB4PSIwcHgiIHk9IjBweCIgd2lkdGg9IjI5MHB4IiBoZWlnaHQ9IjUwMHB4IiAvPiA8ZyBzdHlsZT0iZmlsdGVyOnVybCgjdG9wLXJlZ2lvbi1ibHVyKTsgdHJhbnNmb3JtOnNjYWxlKDEuNSk7IHRyYW5zZm9ybS1vcmlnaW46Y2VudGVyIHRvcDsiPjxyZWN0IGZpbGw9Im5vbmUiIHg9IjBweCIgeT0iMHB4IiB3aWR0aD0iMjkwcHgiIGhlaWdodD0iNTAwcHgiIC8+PGVsbGlwc2UgY3g9IjUwJSIgY3k9IjBweCIgcng9IjE4MHB4IiByeT0iMTIwcHgiIGZpbGw9IiMwMDAiIG9wYWNpdHk9IjAuODUiIC8+PC9nPjxyZWN0IHg9IjAiIHk9IjAiIHdpZHRoPSIyOTAiIGhlaWdodD0iNTAwIiByeD0iNDIiIHJ5PSI0MiIgZmlsbD0icmdiYSgwLDAsMCwwKSIgc3Ryb2tlPSJyZ2JhKDI1NSwyNTUsMjU1LDAuMikiIC8+PC9nPjx0ZXh0IHRleHQtcmVuZGVyaW5nPSJvcHRpbWl6ZVNwZWVkIj48dGV4dFBhdGggc3RhcnRPZmZzZXQ9Ii0xMDAlIiBmaWxsPSJ3aGl0ZSIgZm9udC1mYW1pbHk9IidDb3VyaWVyIE5ldycsIG1vbm9zcGFjZSIgZm9udC1zaXplPSIxMHB4IiB4bGluazpocmVmPSIjdGV4dC1wYXRoLWEiPjB4NDIwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwNiDigKIgV0VUSCA8YW5pbWF0ZSBhZGRpdGl2ZT0ic3VtIiBhdHRyaWJ1dGVOYW1lPSJzdGFydE9mZnNldCIgZnJvbT0iMCUiIHRvPSIxMDAlIiBiZWdpbj0iMHMiIGR1cj0iMzBzIiByZXBlYXRDb3VudD0iaW5kZWZpbml0ZSIgLz48L3RleHRQYXRoPiA8dGV4dFBhdGggc3RhcnRPZmZzZXQ9IjAlIiBmaWxsPSJ3aGl0ZSIgZm9udC1mYW1pbHk9IidDb3VyaWVyIE5ldycsIG1vbm9zcGFjZSIgZm9udC1zaXplPSIxMHB4IiB4bGluazpocmVmPSIjdGV4dC1wYXRoLWEiPjB4NDIwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwNiDigKIgV0VUSCA8YW5pbWF0ZSBhZGRpdGl2ZT0ic3VtIiBhdHRyaWJ1dGVOYW1lPSJzdGFydE9mZnNldCIgZnJvbT0iMCUiIHRvPSIxMDAlIiBiZWdpbj0iMHMiIGR1cj0iMzBzIiByZXBlYXRDb3VudD0iaW5kZWZpbml0ZSIgLz4gPC90ZXh0UGF0aD48dGV4dFBhdGggc3RhcnRPZmZzZXQ9IjUwJSIgZmlsbD0id2hpdGUiIGZvbnQtZmFtaWx5PSInQ291cmllciBOZXcnLCBtb25vc3BhY2UiIGZvbnQtc2l6ZT0iMTBweCIgeGxpbms6aHJlZj0iI3RleHQtcGF0aC1hIj4weGQ5YWFlYzg2YjY1ZDg2ZjZhN2I1YjFiMGM0MmZmYTUzMTcxMGI2Y2Eg4oCiIFVTRGJDIDxhbmltYXRlIGFkZGl0aXZlPSJzdW0iIGF0dHJpYnV0ZU5hbWU9InN0YXJ0T2Zmc2V0IiBmcm9tPSIwJSIgdG89IjEwMCUiIGJlZ2luPSIwcyIgZHVyPSIzMHMiIHJlcGVhdENvdW50PSJpbmRlZmluaXRlIiAvPjwvdGV4dFBhdGg+PHRleHRQYXRoIHN0YXJ0T2Zmc2V0PSItNTAlIiBmaWxsPSJ3aGl0ZSIgZm9udC1mYW1pbHk9IidDb3VyaWVyIE5ldycsIG1vbm9zcGFjZSIgZm9udC1zaXplPSIxMHB4IiB4bGluazpocmVmPSIjdGV4dC1wYXRoLWEiPjB4ZDlhYWVjODZiNjVkODZmNmE3YjViMWIwYzQyZmZhNTMxNzEwYjZjYSDigKIgVVNEYkMgPGFuaW1hdGUgYWRkaXRpdmU9InN1bSIgYXR0cmlidXRlTmFtZT0ic3RhcnRPZmZzZXQiIGZyb209IjAlIiB0bz0iMTAwJSIgYmVnaW49IjBzIiBkdXI9IjMwcyIgcmVwZWF0Q291bnQ9ImluZGVmaW5pdGUiIC8+PC90ZXh0UGF0aD48L3RleHQ+PGcgbWFzaz0idXJsKCNmYWRlLXN5bWJvbCkiPjxyZWN0IGZpbGw9Im5vbmUiIHg9IjBweCIgeT0iMHB4IiB3aWR0aD0iMjkwcHgiIGhlaWdodD0iMjAwcHgiIC8+IDx0ZXh0IHk9IjcwcHgiIHg9IjMycHgiIGZpbGw9IndoaXRlIiBmb250LWZhbWlseT0iJ0NvdXJpZXIgTmV3JywgbW9ub3NwYWNlIiBmb250LXdlaWdodD0iMjAwIiBmb250LXNpemU9IjM2cHgiPlVTRGJDL1dFVEg8L3RleHQ+PHRleHQgeT0iMTE1cHgiIHg9IjMycHgiIGZpbGw9IndoaXRlIiBmb250LWZhbWlseT0iJ0NvdXJpZXIgTmV3JywgbW9ub3NwYWNlIiBmb250LXdlaWdodD0iMjAwIiBmb250LXNpemU9IjM2cHgiPjAuMyU8L3RleHQ+PC9nPjxyZWN0IHg9IjE2IiB5PSIxNiIgd2lkdGg9IjI1OCIgaGVpZ2h0PSI0NjgiIHJ4PSIyNiIgcnk9IjI2IiBmaWxsPSJyZ2JhKDAsMCwwLDApIiBzdHJva2U9InJnYmEoMjU1LDI1NSwyNTUsMC4yKSIgLz48ZyBtYXNrPSJ1cmwoI25vbmUpIiBzdHlsZT0idHJhbnNmb3JtOnRyYW5zbGF0ZSg3MnB4LDE4OXB4KSI+PHJlY3QgeD0iLTE2cHgiIHk9Ii0xNnB4IiB3aWR0aD0iMTgwcHgiIGhlaWdodD0iMTgwcHgiIGZpbGw9Im5vbmUiIC8+PHBhdGggZD0iTTEgMUMxIDk3IDQ5IDE0NSAxNDUgMTQ1IiBzdHJva2U9InJnYmEoMCwwLDAsMC4zKSIgc3Ryb2tlLXdpZHRoPSIzMnB4IiBmaWxsPSJub25lIiBzdHJva2UtbGluZWNhcD0icm91bmQiIC8+PC9nPjxnIG1hc2s9InVybCgjbm9uZSkiIHN0eWxlPSJ0cmFuc2Zvcm06dHJhbnNsYXRlKDcycHgsMTg5cHgpIj48cmVjdCB4PSItMTZweCIgeT0iLTE2cHgiIHdpZHRoPSIxODBweCIgaGVpZ2h0PSIxODBweCIgZmlsbD0ibm9uZSIgLz48cGF0aCBkPSJNMSAxQzEgOTcgNDkgMTQ1IDE0NSAxNDUiIHN0cm9rZT0icmdiYSgyNTUsMjU1LDI1NSwxKSIgZmlsbD0ibm9uZSIgc3Ryb2tlLWxpbmVjYXA9InJvdW5kIiAvPjwvZz48Y2lyY2xlIGN4PSI3M3B4IiBjeT0iMTkwcHgiIHI9IjRweCIgZmlsbD0id2hpdGUiIC8+PGNpcmNsZSBjeD0iMjE3cHgiIGN5PSIzMzRweCIgcj0iNHB4IiBmaWxsPSJ3aGl0ZSIgLz4gPGcgc3R5bGU9InRyYW5zZm9ybTp0cmFuc2xhdGUoMjlweCwgMzg0cHgpIj48cmVjdCB3aWR0aD0iNzdweCIgaGVpZ2h0PSIyNnB4IiByeD0iOHB4IiByeT0iOHB4IiBmaWxsPSJyZ2JhKDAsMCwwLDAuNikiIC8+PHRleHQgeD0iMTJweCIgeT0iMTdweCIgZm9udC1mYW1pbHk9IidDb3VyaWVyIE5ldycsIG1vbm9zcGFjZSIgZm9udC1zaXplPSIxMnB4IiBmaWxsPSJ3aGl0ZSI+PHRzcGFuIGZpbGw9InJnYmEoMjU1LDI1NSwyNTUsMC42KSI+SUQ6IDwvdHNwYW4+MTUwPC90ZXh0PjwvZz4gPGcgc3R5bGU9InRyYW5zZm9ybTp0cmFuc2xhdGUoMjlweCwgNDE0cHgpIj48cmVjdCB3aWR0aD0iMTQ3cHgiIGhlaWdodD0iMjZweCIgcng9IjhweCIgcnk9IjhweCIgZmlsbD0icmdiYSgwLDAsMCwwLjYpIiAvPjx0ZXh0IHg9IjEycHgiIHk9IjE3cHgiIGZvbnQtZmFtaWx5PSInQ291cmllciBOZXcnLCBtb25vc3BhY2UiIGZvbnQtc2l6ZT0iMTJweCIgZmlsbD0id2hpdGUiPjx0c3BhbiBmaWxsPSJyZ2JhKDI1NSwyNTUsMjU1LDAuNikiPk1pbiBUaWNrOiA8L3RzcGFuPi04ODcyMjA8L3RleHQ+PC9nPiA8ZyBzdHlsZT0idHJhbnNmb3JtOnRyYW5zbGF0ZSgyOXB4LCA0NDRweCkiPjxyZWN0IHdpZHRoPSIxNDBweCIgaGVpZ2h0PSIyNnB4IiByeD0iOHB4IiByeT0iOHB4IiBmaWxsPSJyZ2JhKDAsMCwwLDAuNikiIC8+PHRleHQgeD0iMTJweCIgeT0iMTdweCIgZm9udC1mYW1pbHk9IidDb3VyaWVyIE5ldycsIG1vbm9zcGFjZSIgZm9udC1zaXplPSIxMnB4IiBmaWxsPSJ3aGl0ZSI+PHRzcGFuIGZpbGw9InJnYmEoMjU1LDI1NSwyNTUsMC42KSI+TWF4IFRpY2s6IDwvdHNwYW4+ODg3MjIwPC90ZXh0PjwvZz48ZyBzdHlsZT0idHJhbnNmb3JtOnRyYW5zbGF0ZSgyMjZweCwgNDMzcHgpIj48cmVjdCB3aWR0aD0iMzZweCIgaGVpZ2h0PSIzNnB4IiByeD0iOHB4IiByeT0iOHB4IiBmaWxsPSJub25lIiBzdHJva2U9InJnYmEoMjU1LDI1NSwyNTUsMC4yKSIgLz48cGF0aCBzdHJva2UtbGluZWNhcD0icm91bmQiIGQ9Ik04IDlDOC4wMDAwNCAyMi45NDk0IDE2LjIwOTkgMjggMjcgMjgiIGZpbGw9Im5vbmUiIHN0cm9rZT0id2hpdGUiIC8+PGNpcmNsZSBzdHlsZT0idHJhbnNmb3JtOnRyYW5zbGF0ZTNkKDEzcHgsIDIzcHgsIDBweCkiIGN4PSIwcHgiIGN5PSIwcHgiIHI9IjRweCIgZmlsbD0id2hpdGUiLz48L2c+PGcgc3R5bGU9InRyYW5zZm9ybTp0cmFuc2xhdGUoMjI2cHgsIDM5MnB4KSI+PHJlY3Qgd2lkdGg9IjM2cHgiIGhlaWdodD0iMzZweCIgcng9IjhweCIgcnk9IjhweCIgZmlsbD0ibm9uZSIgc3Ryb2tlPSJyZ2JhKDI1NSwyNTUsMjU1LDAuMikiIC8+PGc+PHBhdGggc3R5bGU9InRyYW5zZm9ybTp0cmFuc2xhdGUoNnB4LDZweCkiIGQ9Ik0xMiAwTDEyLjY1MjIgOS41NjU4N0wxOCAxLjYwNzdMMTMuNzgxOSAxMC4yMTgxTDIyLjM5MjMgNkwxNC40MzQxIDExLjM0NzhMMjQgMTJMMTQuNDM0MSAxMi42NTIyTDIyLjM5MjMgMThMMTMuNzgxOSAxMy43ODE5TDE4IDIyLjM5MjNMMTIuNjUyMiAxNC40MzQxTDEyIDI0TDExLjM0NzggMTQuNDM0MUw2IDIyLjM5MjNMMTAuMjE4MSAxMy43ODE5TDEuNjA3NyAxOEw5LjU2NTg3IDEyLjY1MjJMMCAxMkw5LjU2NTg3IDExLjM0NzhMMS42MDc3IDZMMTAuMjE4MSAxMC4yMTgxTDYgMS42MDc3TDExLjM0NzggOS41NjU4N0wxMiAwWiIgZmlsbD0id2hpdGUiIC8+PGFuaW1hdGVUcmFuc2Zvcm0gYXR0cmlidXRlTmFtZT0idHJhbnNmb3JtIiB0eXBlPSJyb3RhdGUiIGZyb209IjAgMTggMTgiIHRvPSIzNjAgMTggMTgiIGR1cj0iMTBzIiByZXBlYXRDb3VudD0iaW5kZWZpbml0ZSIvPjwvZz48L2c+PC9zdmc+").unwrap());
        let (globaldb, _tmp_dir) = create_globaldb!().await.unwrap();
        let evm_inquirer = EvmNodeInquirer::new(SupportedBlockchain::Base, Arc::new(globaldb));
        evm_inquirer.update_rpc_nodes().await.unwrap();

        let result = query_uniswap_position_icon(
            8453,
            "150",
            test_address("0x03a520b32C04BF3bEEf7BEb72E919cf822Ed34f1"),
            Arc::new(evm_inquirer),
        )
        .await;

        match result {
            Some((bytes, extension)) => {
                assert_eq!(
                    bytes, expected_image_bytes,
                    "Image bytes do not match expected"
                );
                assert_eq!(extension, "svg", "Expected SVG extension");
            }
            None => {
                panic!(
                    "query_uniswap_position_icon returned None; expected Some(bytes, 'svg'). \
                Possible issues: RPC call failed, tokenURI parsing failed, or provider not reached."
                );
            }
        }
    }

    #[tokio::test]
    async fn test_uniswap_v4_position_icon() {
        let (globaldb, _tmp_dir) = create_globaldb!().await.unwrap();
        let evm_inquirer =
            EvmNodeInquirer::new(SupportedBlockchain::ArbitrumOne, Arc::new(globaldb));
        evm_inquirer.update_rpc_nodes().await.unwrap();

        let result = query_uniswap_position_icon(
            42161, // Arbitrum chain ID
            "61908",
            test_address("0xd88F38F930b7952f2DB2432Cb002E7abbF3dD869"), // Arbitrum v4 position manager
            Arc::new(evm_inquirer),
        )
        .await;

        match result {
            Some((bytes, extension)) => {
                let text = std::str::from_utf8(&bytes).unwrap();
                assert!(text.contains("USDC/ETH")); // trade pair
                assert!(text.contains("0.05")); // fee range
                assert_eq!(extension, "svg", "Expected SVG extension for v4 position");
            }
            None => {
                panic!(
                    "query_uniswap_position_icon returned None for v4 position; expected Some(bytes, 'svg'). \
                Possible issues: RPC call failed, tokenURI parsing failed, or provider not reached."
                );
            }
        }
    }
}
