use crate::api::schemas::assets::{AssetsAllRequest, IgnoredAssetsHandling};
use crate::database::sql_utils::escape_like_pattern;
use crate::database::sql_utils::SQLITE_SAFE_VARIABLE_LIMIT;
use crate::globaldb::GlobalDB;
use crate::types::{AssetType, ChainID, TokenKind};
use rusqlite::types::Value;
use serde_json::{json, Map as JsonMap, Value as JsonValue};
use std::collections::{HashMap, HashSet};
use strsim::levenshtein;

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

fn read_all_asset_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<RawAllAssetRow> {
    Ok(RawAllAssetRow {
        identifier: row.get(0)?,
        asset_type_db: row.get(1)?,
        address: row.get(2)?,
        decimals: row.get(3)?,
        name: row.get(4)?,
        symbol: row.get(5)?,
        started: row.get(6)?,
        forked: row.get(7)?,
        swapped_for: row.get(8)?,
        coingecko: row.get(9)?,
        cryptocompare: row.get(10)?,
        protocol: row.get(11)?,
        chain: row.get(12)?,
        token_kind: row.get(13)?,
        notes: row.get(14)?,
        custom_asset_type: row.get(15)?,
    })
}

fn tokenid_to_collectible_id(identifier: &str) -> Option<&str> {
    if !identifier.contains("erc721") && !identifier.contains("erc1155") {
        return None;
    }
    let parts: Vec<&str> = identifier.split('/').collect();
    if parts.len() != 3 {
        return None;
    }
    Some(parts[2])
}

#[derive(Default)]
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

fn ranked_page(
    mut raw_rows: Vec<RawAllAssetRow>,
    term: &str,
    ignored_assets_handling: IgnoredAssetsHandling,
    ignored_assets: &HashSet<String>,
    offset: usize,
    limit: Option<usize>,
) -> (Vec<RawAllAssetRow>, usize) {
    // The SQL order breaks distance ties. Keep only the best offset + limit
    // rows and never reserve capacity based on a client-supplied limit.
    let keep = offset.saturating_add(limit.unwrap_or(usize::MAX));
    let mut ranked = std::collections::BinaryHeap::new();
    let mut entries_found = 0;
    for (index, row) in raw_rows.iter().enumerate() {
        if !ignored_assets_handling.keeps(&row.identifier, ignored_assets) {
            continue;
        }
        entries_found += 1;
        if keep == 0 {
            continue;
        }
        let distance = |text: &Option<String>| {
            levenshtein(term, &text.as_deref().unwrap_or("").to_lowercase())
        };
        let key = (distance(&row.name).min(distance(&row.symbol)), index);
        if ranked.len() < keep {
            ranked.push(key);
        } else if let Some(mut worst) = ranked.peek_mut() {
            if key < *worst {
                *worst = key;
            }
        }
    }

    let page_rows = ranked
        .into_sorted_vec()
        .into_iter()
        .skip(offset)
        .map(|(_, index)| std::mem::take(&mut raw_rows[index]))
        .collect();
    (page_rows, entries_found)
}

pub(super) fn list(
    globaldb: &GlobalDB,
    payload: AssetsAllRequest,
    asset_type: Option<AssetType>,
    chain_id: Option<ChainID>,
    normalized_address: Option<String>,
    ignored_assets: HashSet<String>,
) -> Result<(Vec<JsonValue>, usize, usize), String> {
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
        if ids.len() > SQLITE_SAFE_VARIABLE_LIMIT {
            // One binding preserves global ordering, counts and pagination across the entire set.
            conditions.push("identifier IN (SELECT value FROM json_each(?))".to_string());
            bindings.push(Value::Text(
                serde_json::to_string(ids).map_err(|e| e.to_string())?,
            ));
        } else if ids.is_empty() {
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
        "SELECT page.* FROM ({parent_query}) AS page {join_clause}{where_clause}
        ORDER BY {order_col} COLLATE NOCASE {order_dir}, identifier ASC"
    );
    let levenshtein_term = payload
        .name
        .as_deref()
        .or(payload.symbol.as_deref())
        .map(str::to_lowercase);
    let offset = payload.offset.unwrap_or(0);
    let limit = payload.limit;

    let ignored_assets_handling = payload.ignored_assets_handling;
    let levenshtein_term = levenshtein_term.as_deref();
    let (rebasing_ids, entries_total, page_rows, entries_found) = {
        let conn = globaldb.conn.blocking_lock();

        let rebasing_ids = conn
            .prepare(
                "SELECT a.identifier FROM asset_flags f
                 JOIN assets a ON a.identifier = f.identifier WHERE f.flag='rebasing'",
            )
            .and_then(|mut stmt| {
                stmt.query_map([], |row| row.get::<_, String>(0))?
                    .collect::<rusqlite::Result<HashSet<_>>>()
            })
            .map_err(|e| e.to_string())?;

        let entries_total: usize = conn
            .query_row("SELECT COUNT(*) FROM assets", [], |row| {
                row.get::<_, i64>(0)
            })
            .map_err(|e| e.to_string())?
            .max(0) as usize;

        if let Some(term) = levenshtein_term {
            let raw_rows: Vec<RawAllAssetRow> = {
                let mut stmt = conn.prepare(&full_query).map_err(|e| e.to_string())?;
                let rows = stmt
                    .query_map(
                        rusqlite::params_from_iter(bindings.iter()),
                        read_all_asset_row,
                    )
                    .map_err(|e| e.to_string())?
                    .collect::<rusqlite::Result<Vec<_>>>()
                    .map_err(|e| e.to_string())?;
                rows
            };
            // Release the globaldb lock before Levenshtein ranking and ignored-asset filtering
            // so concurrent readers are not blocked.
            drop(conn);

            let (page_rows, entries_found) = ranked_page(
                raw_rows,
                term,
                ignored_assets_handling,
                &ignored_assets,
                offset,
                limit,
            );
            (rebasing_ids, entries_total, page_rows, entries_found)
        } else if ignored_assets_handling == IgnoredAssetsHandling::None {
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

            let paged_query = format!("{full_query} LIMIT ? OFFSET ?");
            let mut paged_bindings = bindings.to_vec();
            paged_bindings.push(Value::Integer(
                limit.map_or(-1, |lim| i64::try_from(lim).unwrap_or(i64::MAX)),
            ));
            paged_bindings.push(Value::Integer(i64::try_from(offset).unwrap_or(i64::MAX)));

            let page_rows: Vec<RawAllAssetRow> = {
                let mut stmt = conn.prepare(&paged_query).map_err(|e| e.to_string())?;
                let rows = stmt
                    .query_map(
                        rusqlite::params_from_iter(paged_bindings.iter()),
                        read_all_asset_row,
                    )
                    .map_err(|e| e.to_string())?
                    .collect::<rusqlite::Result<Vec<_>>>()
                    .map_err(|e| e.to_string())?;
                rows
            };

            (rebasing_ids, entries_total, page_rows, entries_found)
        } else {
            let mut page_rows: Vec<RawAllAssetRow> = Vec::new();
            let mut entries_found: usize = 0;
            {
                let mut stmt = conn.prepare(&full_query).map_err(|e| e.to_string())?;
                let mut rows = stmt
                    .query(rusqlite::params_from_iter(bindings.iter()))
                    .map_err(|e| e.to_string())?;
                while let Some(row) = rows.next().map_err(|e| e.to_string())? {
                    let id: String = row.get(0).map_err(|e| e.to_string())?;
                    if !ignored_assets_handling.keeps(&id, &ignored_assets) {
                        continue;
                    }
                    if entries_found >= offset && limit.is_none_or(|lim| page_rows.len() < lim) {
                        page_rows.push(read_all_asset_row(row).map_err(|e| e.to_string())?);
                    }
                    entries_found += 1;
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
                if matches!(token_kind, TokenKind::Erc721 | TokenKind::Erc1155) {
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
        let conn = globaldb.conn.blocking_lock();
        let mut underlying_map: HashMap<String, Vec<UnderlyingTokenEntry>> = HashMap::new();
        for chunk in evm_identifiers.chunks(SQLITE_SAFE_VARIABLE_LIMIT) {
            let placeholders = std::iter::repeat_n("?", chunk.len())
                .collect::<Vec<_>>()
                .join(",");
            // The token identifier owns the NOCASE collation and its matching index.
            let ut_query = format!(
                "SELECT parent_token_entry, address, token_kind, weight FROM \
                 underlying_tokens_list LEFT JOIN evm_tokens ON \
                 evm_tokens.identifier=underlying_tokens_list.identifier \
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
}
