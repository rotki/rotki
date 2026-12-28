use super::errors::DBOutput;
use crate::blockchain::{RpcNode, SupportedBlockchain};
use crate::database::sql_utils::SQLITE_SAFE_VARIABLE_LIMIT;
use crate::spam_detection::canonical_skeleton;
use crate::types::{PriceOracle, SerializableDBEnum};
use rusqlite::{types::Type, types::Value, Connection, Result};
use serde::Serialize;
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Arc;
use tokio::sync::Mutex;

/// In-memory index of curated asset collections for same-chain conflict lookups.
#[derive(Debug, Default)]
pub struct SpamCollectionIndex {
    collection_members: HashMap<i64, HashSet<(u32, String)>>,
    by_chain_symbol: HashMap<(u32, String), HashSet<i64>>,
    by_chain_name: HashMap<(u32, String), HashSet<i64>>,
}

impl SpamCollectionIndex {
    /// Return `(symbol_conflict, name_conflict)` for an EVM token on `chain_id`.
    ///
    /// A conflict is `Some(true)` only when a curated collection matching the token's
    /// normalized symbol/name already contains a different EVM contract on `chain_id`,
    /// while `(chain_id, address)` is not a member of any matching collection.
    pub fn conflicts(
        &self,
        chain_id: u32,
        address: &str,
        name: Option<&str>,
        symbol: Option<&str>,
    ) -> (Option<bool>, Option<bool>) {
        let token_key = (chain_id, address.to_ascii_lowercase());
        let symbol_conflict = symbol.map(|raw| {
            let key = canonical_skeleton(raw);
            if key.is_empty() {
                return false;
            }
            self.by_chain_symbol
                .get(&(chain_id, key))
                .is_some_and(|cids| {
                    !cids.iter().any(|cid| {
                        self.collection_members
                            .get(cid)
                            .is_some_and(|members| members.contains(&token_key))
                    })
                })
        });
        let name_conflict = name.map(|raw| {
            let key = canonical_skeleton(raw);
            if key.is_empty() {
                return false;
            }
            self.by_chain_name
                .get(&(chain_id, key))
                .is_some_and(|cids| {
                    !cids.iter().any(|cid| {
                        self.collection_members
                            .get(cid)
                            .is_some_and(|members| members.contains(&token_key))
                    })
                })
        });
        (symbol_conflict, name_conflict)
    }
}

#[derive(PartialEq)]
struct CollectionInput {
    cid: i64,
    chain: Option<u32>,
    address: Option<String>,
    name: Option<String>,
    symbol: Option<String>,
}

impl CollectionInput {
    fn load(conn: &Connection) -> Result<Vec<Self>> {
        // Read labels and members in one SQLite snapshot, in stable order for comparison.
        let mut stmt = conn.prepare(
            "WITH members(cid, asset) AS (
                SELECT id, main_asset FROM asset_collections
                UNION
                SELECT collection_id, asset FROM multiasset_mappings
            )
            SELECT id AS cid, NULL AS chain, NULL AS address, name, symbol, NULL AS asset
            FROM asset_collections
            UNION ALL
            SELECT m.cid, e.chain, e.address, a.name, d.symbol, m.asset
            FROM members m
            JOIN asset_collections c ON c.id = m.cid
            LEFT JOIN evm_tokens e ON e.identifier = m.asset COLLATE NOCASE
            LEFT JOIN assets a ON a.identifier = m.asset COLLATE NOCASE
            LEFT JOIN common_asset_details d ON d.identifier = m.asset COLLATE NOCASE
            ORDER BY cid, asset",
        )?;
        let rows = stmt.query_map([], |row| {
            Ok(Self {
                cid: row.get(0)?,
                chain: row.get(1)?,
                address: row.get(2)?,
                name: row.get(3)?,
                symbol: row.get(4)?,
            })
        })?;
        rows.collect()
    }
}

impl SpamCollectionIndex {
    fn build(inputs: &[CollectionInput]) -> Self {
        let mut collection_members: HashMap<i64, HashSet<(u32, String)>> = HashMap::new();
        let mut chains_by_cid: HashMap<i64, HashSet<u32>> = HashMap::new();
        let mut symbols_by_cid: HashMap<i64, HashSet<String>> = HashMap::new();
        let mut names_by_cid: HashMap<i64, HashSet<String>> = HashMap::new();

        for input in inputs {
            let cid = input.cid;
            if let (Some(chain_id), Some(addr)) = (input.chain, &input.address) {
                collection_members
                    .entry(cid)
                    .or_default()
                    .insert((chain_id, addr.to_ascii_lowercase()));
                chains_by_cid.entry(cid).or_default().insert(chain_id);
            }
            for (label, keys) in [
                (&input.symbol, &mut symbols_by_cid),
                (&input.name, &mut names_by_cid),
            ] {
                if let Some(label) = label {
                    let key = canonical_skeleton(label);
                    if !key.is_empty() {
                        keys.entry(cid).or_default().insert(key);
                    }
                }
            }
        }

        let mut by_chain_symbol: HashMap<(u32, String), HashSet<i64>> = HashMap::new();
        let mut by_chain_name: HashMap<(u32, String), HashSet<i64>> = HashMap::new();
        for (cid, chains) in chains_by_cid {
            let empty_set = HashSet::new();
            let symbols = symbols_by_cid.get(&cid).unwrap_or(&empty_set);
            let names = names_by_cid.get(&cid).unwrap_or(&empty_set);
            for chain_id in chains {
                for symbol_key in symbols {
                    by_chain_symbol
                        .entry((chain_id, symbol_key.clone()))
                        .or_default()
                        .insert(cid);
                }
                for name_key in names {
                    by_chain_name
                        .entry((chain_id, name_key.clone()))
                        .or_default()
                        .insert(cid);
                }
            }
        }

        Self {
            collection_members,
            by_chain_symbol,
            by_chain_name,
        }
    }
}

struct CollectionIndexCache {
    version: (i64, u64),
    inputs: Vec<CollectionInput>,
    index: Arc<SpamCollectionIndex>,
}

#[derive(Clone)]
pub struct GlobalDB {
    pub conn: Arc<Mutex<Connection>>,
    workers: Arc<tokio::sync::Semaphore>,
    collection_index_cache: Arc<Mutex<Option<CollectionIndexCache>>>,
}

#[derive(Clone, Serialize)]
pub struct OraclePriceEntry {
    pub from_asset: String,
    pub to_asset: String,
    pub source_type: String,
    pub timestamp: i64,
    pub price: String,
}

#[derive(Clone, Serialize)]
pub struct OraclePricesQueryResult {
    pub entries: Vec<OraclePriceEntry>,
    pub entries_found: i64,
    pub entries_total: i64,
    pub entries_limit: i64,
}

#[derive(Clone)]
pub struct SpamTokenMetadata {
    pub identifier: String,
    pub name: Option<String>,
    pub symbol: Option<String>,
    pub decimals: Option<u32>,
    pub chain: u32,
    pub address: String,
}

#[derive(Clone, Default)]
pub struct OraclePricesQueryFilters {
    pub from_asset: Option<String>,
    pub to_asset: Option<String>,
    pub source_type: Option<String>,
    pub from_timestamp: Option<i64>,
    pub to_timestamp: Option<i64>,
    pub limit: Option<u32>,
    pub offset: Option<u32>,
}

/// The GlobalDB handler for Colibri
/// We assume its updated and up to date
/// from the rotki python backend
impl GlobalDB {
    pub async fn new(path: PathBuf) -> DBOutput<Self> {
        let conn = tokio::task::spawn_blocking(move || {
            Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE)
        })
        .await??;
        let conn = Arc::new(Mutex::new(conn));

        Ok(GlobalDB {
            conn,
            workers: Arc::new(tokio::sync::Semaphore::new(4)),
            collection_index_cache: Arc::new(Mutex::new(None)),
        })
    }

    /// Bound blocking jobs per database. Searches release the connection between
    /// batches, leaving room for short reads while other jobs rank candidates.
    pub async fn run<T: Send + 'static>(
        &self,
        work: impl FnOnce(&Self) -> T + Send + 'static,
    ) -> Result<T, tokio::task::JoinError> {
        let permit = self
            .workers
            .clone()
            .acquire_owned()
            .await
            .expect("private semaphore stays open");
        let db = self.clone();
        tokio::task::spawn_blocking(move || {
            let _permit = permit;
            work(&db)
        })
        .await
    }

    pub(super) async fn read<T: Send + 'static>(
        &self,
        query: impl FnOnce(&Connection) -> Result<T> + Send + 'static,
    ) -> DBOutput<T> {
        Ok(self
            .run(move |db| query(&db.conn.blocking_lock()))
            .await??)
    }

    /// Build or return the cached same-chain asset collection conflict index.
    pub async fn get_spam_collection_index(&self) -> DBOutput<Arc<SpamCollectionIndex>> {
        let mut cache = self.collection_index_cache.clone().lock_owned().await;
        self.run(move |db| -> Result<_> {
            let conn = db.conn.blocking_lock();
            // data_version tracks commits from core, total_changes covers this connection.
            let version = (
                conn.query_row("PRAGMA data_version", [], |row| row.get::<_, i64>(0))?,
                conn.total_changes(),
            );
            if let Some(cached) = cache.as_ref() {
                if cached.version == version {
                    return Ok(Arc::clone(&cached.index));
                }
            }

            let inputs = CollectionInput::load(&conn)?;
            drop(conn);
            if let Some(cached) = cache.as_mut() {
                if cached.inputs == inputs {
                    cached.version = version;
                    return Ok(Arc::clone(&cached.index));
                }
            }

            let index = Arc::new(SpamCollectionIndex::build(&inputs));
            *cache = Some(CollectionIndexCache {
                version,
                inputs,
                index: Arc::clone(&index),
            });
            Ok(index)
        })
        .await?
        .map_err(Into::into)
    }

    /// Returns the coingecko id of the asset, if it has one. The globaldb stores an empty
    /// string for many assets without one, so that is treated as no id as well.
    pub async fn get_coingecko_id(&self, asset_id: &str) -> DBOutput<Option<String>> {
        let asset_id = asset_id.to_owned();
        self.read(move |conn| {
            let mut stmt =
                conn.prepare("SELECT coingecko FROM common_asset_details WHERE identifier = ?")?;
            let mut rows = stmt.query([asset_id])?;

            if let Some(row) = rows.next()? {
                Ok(row.get::<_, Option<String>>(0)?.filter(|id| !id.is_empty()))
            } else {
                Ok(None)
            }
        })
        .await
    }

    /// Resolve the local metadata needed to score EVM tokens for spam.
    ///
    /// Only EVM tokens whose kind is ERC20 are scored. An identifier that is unknown, is not
    /// an ERC20 EVM token, or whose row cannot be read is left out of the result.
    pub async fn get_spam_tokens_metadata(
        &self,
        identifiers: &[String],
    ) -> DBOutput<HashMap<String, SpamTokenMetadata>> {
        let identifiers = identifiers.to_vec();
        self.read(move |conn| {
            let mut result = HashMap::with_capacity(identifiers.len());
            let fixed_params = [
                Value::Text(crate::types::AssetType::EvmToken.serialize_for_db()),
                Value::Text("A".to_string()),
            ];
            let chunk_size = SQLITE_SAFE_VARIABLE_LIMIT
                .saturating_sub(fixed_params.len())
                .max(1);
            for chunk in identifiers.chunks(chunk_size) {
                let placeholders: String = std::iter::repeat_n("?", chunk.len())
                    .collect::<Vec<_>>()
                    .join(",");
                let query = format!(
                    "SELECT a.identifier, a.name, c.symbol, b.decimals, b.chain, b.address
                 FROM assets AS a
                 JOIN evm_tokens AS b ON b.identifier = a.identifier
                 JOIN common_asset_details AS c ON c.identifier = b.identifier
                 WHERE a.type = ? AND b.token_kind = ? AND a.identifier IN ({placeholders})"
                );
                let params = fixed_params
                    .iter()
                    .cloned()
                    .chain(chunk.iter().map(|id| Value::Text(id.clone())));

                let mut stmt = conn.prepare(&query)?;
                let mut rows = stmt.query(rusqlite::params_from_iter(params))?;
                while let Some(row) = rows.next()? {
                    let identifier: String = row.get(0)?;
                    let metadata: Result<SpamTokenMetadata> = (|| {
                        Ok(SpamTokenMetadata {
                            identifier: identifier.clone(),
                            name: row.get(1)?,
                            symbol: row.get(2)?,
                            decimals: row.get(3)?,
                            chain: row.get(4)?,
                            address: row.get(5)?,
                        })
                    })();
                    match metadata {
                        Ok(metadata) => {
                            result.insert(identifier, metadata);
                        }
                        Err(e) => log::error!("Skipping spam metadata of {identifier}: {e}"),
                    }
                }
            }

            Ok(result)
        })
        .await
    }

    pub async fn get_collection_main_asset(&self, asset_id: &str) -> DBOutput<Option<String>> {
        let asset_id = asset_id.to_owned();
        self.read(move |conn| {
            const WETH_IDENTIFIERS: [&str; 7] = [
                // Handle WETH differently since it's in the ETH collection and we want WETH icon
                "eip155:1/erc20:0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
                "eip155:10/erc20:0x4200000000000000000000000000000000000006",
                "eip155:100/erc20:0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1",
                "eip155:8453/erc20:0x4200000000000000000000000000000000000006",
                "eip155:534352/erc20:0x5300000000000000000000000000000000000004",
                "eip155:137/erc20:0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619",
                "eip155:42161/erc20:0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
            ];
            if WETH_IDENTIFIERS.contains(&asset_id.as_str()) {
                return Ok(Some(WETH_IDENTIFIERS[0].to_string()));
            }
            conn.prepare(
                "SELECT ac.main_asset FROM asset_collections AS ac
             INNER JOIN multiasset_mappings AS mm ON mm.collection_id = ac.id
             WHERE mm.asset = ?",
            )
            .and_then(|mut stmt| {
                // Execute the query with the identifier parameter
                stmt.query_row([asset_id], |row| row.get(0))
                    .map(Some)
                    .or_else(|e| match e {
                        rusqlite::Error::QueryReturnedNoRows => Ok(None),
                        _ => Err(e),
                    })
            })
        })
        .await
    }

    pub async fn get_single_underlying_token_with_protocol(
        &self,
        asset_id: &str,
    ) -> DBOutput<Option<String>> {
        let asset_id = asset_id.to_owned();
        self.read(move |conn| {
            let mut stmt = conn.prepare(
                "SELECT ut.identifier
             FROM underlying_tokens_list ut
             JOIN evm_tokens et ON et.identifier = ut.parent_token_entry
             WHERE ut.parent_token_entry = ?
               AND et.protocol IS NOT NULL
               AND et.protocol != ''",
            )?;
            let mut rows = stmt.query([asset_id])?;
            let mut underlying: Option<String> = None;
            while let Some(row) = rows.next()? {
                let identifier: String = row.get(0)?;
                if underlying.is_some() {
                    return Ok(None);
                }
                underlying = Some(identifier);
            }
            Ok(underlying)
        })
        .await
    }

    /// Get all active RPC endpoints for a specific blockchain.
    pub async fn get_rpc_nodes(&self, blockchain: SupportedBlockchain) -> DBOutput<Vec<RpcNode>> {
        self.read(move |conn| {
            let mut stmt = conn.prepare(
                "SELECT name, endpoint FROM default_rpc_nodes
                 WHERE blockchain=? AND name NOT LIKE '%etherscan%' AND active=1
                 AND (CAST(weight as decimal) != 0 OR owned == 1) ORDER BY name",
            )?;
            let nodes = stmt.query_map([blockchain.as_str()], |row| {
                Ok(RpcNode {
                    name: row.get(0)?,
                    endpoint: row.get(1)?,
                    blockchain,
                })
            })?;
            nodes.collect()
        })
        .await
    }

    pub async fn get_assets_in_collection(&self, collection_id: u32) -> DBOutput<Vec<String>> {
        self.read(move |conn| {
            conn.prepare("SELECT asset FROM multiasset_mappings WHERE collection_id=?")
                .and_then(|mut stmt| {
                    let mut rows = stmt.query(rusqlite::params![collection_id])?;
                    let mut assets_in_collection = Vec::new();
                    while let Some(row) = rows.next()? {
                        let asset_id: String = row.get(0)?;
                        assets_in_collection.push(asset_id)
                    }

                    Ok(assets_in_collection)
                })
        })
        .await
    }

    /// Checks if the given asset is a Uniswap V3 or V4 position NFT
    pub async fn is_uniswap_position(&self, asset_id: &str) -> DBOutput<bool> {
        let asset_id = asset_id.to_owned();
        self.read(move |conn| {
            let mut stmt = conn.prepare(
                "SELECT 1 FROM evm_tokens
             WHERE identifier = ?
             AND protocol IN ('UNI-V3', 'UNI-V4')
             LIMIT 1",
            )?;
            let result = stmt.exists(rusqlite::params![asset_id])?;
            Ok(result)
        })
        .await
    }

    pub async fn query_oracle_prices(
        &self,
        filters: OraclePricesQueryFilters,
    ) -> DBOutput<OraclePricesQueryResult> {
        self.read(move |conn| {
            let mut conditions: Vec<String> = Vec::new();
            let mut params: Vec<Value> = Vec::new();
            let OraclePricesQueryFilters {
                from_asset,
                to_asset,
                source_type,
                from_timestamp,
                to_timestamp,
                limit,
                offset,
            } = filters;

            if let Some(from_asset) = from_asset {
                conditions.push("from_asset = ?".to_string());
                params.push(Value::Text(from_asset));
            }
            if let Some(to_asset) = to_asset {
                conditions.push("to_asset = ?".to_string());
                params.push(Value::Text(to_asset));
            }
            if let Some(source_type) = source_type {
                conditions.push("source_type = ?".to_string());
                params.push(Value::Text(source_type));
            }
            if let Some(from_timestamp) = from_timestamp {
                conditions.push("timestamp >= ?".to_string());
                params.push(Value::Integer(from_timestamp));
            }
            if let Some(to_timestamp) = to_timestamp {
                conditions.push("timestamp <= ?".to_string());
                params.push(Value::Integer(to_timestamp));
            }

            let where_clause = if conditions.is_empty() {
                String::new()
            } else {
                format!("WHERE {}", conditions.join(" AND "))
            };

            let total_found_query = format!("SELECT COUNT(*) FROM price_history {where_clause}");
            let entries_found: i64 = conn.query_row(
                &total_found_query,
                rusqlite::params_from_iter(params.iter()),
                |row| row.get(0),
            )?;
            let entries_total = if conditions.is_empty() {
                entries_found
            } else {
                conn.query_row("SELECT COUNT(*) FROM price_history", [], |row| row.get(0))?
            };

            let mut paginated_params = params;
            paginated_params.push(Value::Integer(i64::from(limit.unwrap_or(100))));
            paginated_params.push(Value::Integer(i64::from(offset.unwrap_or(0))));

            let query = format!(
                "SELECT from_asset, to_asset, source_type, timestamp, price
            FROM price_history
            {where_clause}
            ORDER BY timestamp DESC, from_asset, to_asset, source_type
            LIMIT ? OFFSET ?"
            );

            let mut stmt = conn.prepare(&query)?;
            let mut rows = stmt.query(rusqlite::params_from_iter(paginated_params.iter()))?;
            let mut prices: Vec<OraclePriceEntry> = Vec::new();
            while let Some(row) = rows.next()? {
                let db_source_type: String = row.get(2)?;
                let source_type = PriceOracle::deserialize_from_db(&db_source_type)
                    .map_err(|error| {
                        rusqlite::Error::FromSqlConversionFailure(
                            2,
                            Type::Text,
                            Box::new(std::io::Error::new(std::io::ErrorKind::InvalidData, error)),
                        )
                    })?
                    .serialize();

                prices.push(OraclePriceEntry {
                    from_asset: row.get(0)?,
                    to_asset: row.get(1)?,
                    source_type,
                    timestamp: row.get(3)?,
                    price: row.get(4)?,
                });
            }

            Ok(OraclePricesQueryResult {
                entries: prices,
                entries_found,
                entries_total,
                entries_limit: -1,
            })
        })
        .await
    }

    /// For each identifier, reports whether an oracle ever recorded a price for it.
    ///
    /// Oracle rows in `price_history` are only written after a successful non-zero
    /// oracle response, so any such row means the oracle genuinely priced the asset at
    /// some point. Manual (`A`) and manual-current (`E`) rows are user-entered and do
    /// not count as the oracle having worked. An asset with no oracle row is
    /// "unsupported" rather than "missing", which lets the caller drop it from a
    /// missing-price count.
    pub async fn assets_have_oracle_price(
        &self,
        identifiers: &[String],
    ) -> DBOutput<HashMap<String, bool>> {
        let identifiers = identifiers.to_vec();
        self.read(move |conn| {
            let mut result: HashMap<String, bool> =
                identifiers.iter().map(|id| (id.clone(), false)).collect();
            if identifiers.is_empty() {
                return Ok(result);
            }

            let excluded = [
                PriceOracle::Manual.serialize_for_db(),
                PriceOracle::ManualCurrent.serialize_for_db(),
            ];

            let chunk_size = SQLITE_SAFE_VARIABLE_LIMIT
                .saturating_sub(excluded.len())
                .max(1);
            for chunk in identifiers.chunks(chunk_size) {
                let placeholders: String = std::iter::repeat_n("?", chunk.len())
                    .collect::<Vec<_>>()
                    .join(",");
                let query = format!(
                    "SELECT DISTINCT from_asset FROM price_history
                WHERE from_asset IN ({placeholders})
                AND source_type NOT IN (?, ?)"
                );
                let mut params: Vec<Value> =
                    chunk.iter().map(|id| Value::Text(id.clone())).collect();
                params.extend(excluded.iter().map(|code| Value::Text(code.clone())));

                let mut stmt = conn.prepare(&query)?;
                let mut rows = stmt.query(rusqlite::params_from_iter(params.iter()))?;
                while let Some(row) = rows.next()? {
                    let identifier: String = row.get(0)?;
                    result.insert(identifier, true);
                }
            }

            Ok(result)
        })
        .await
    }
}

/// macro that creates a copy of the globaldb in the rotkehlchen data folder
/// and stores it in a temp folder.
///
/// Resolves to `(GlobalDB, TempDir)`. The `TempDir` guard deletes the 18MB copy
/// when it is dropped, so keep it alive for as long as the `GlobalDB` is used.
#[cfg(test)]
#[macro_export]
macro_rules! create_globaldb {
    () => {{
        use std::path::PathBuf;
        use tokio::fs;
        use $crate::globaldb::GlobalDB;

        let tmp_dir = tempfile::tempdir().expect("Failed to create temp folder for globaldb");
        let db_path = tmp_dir.path().join("global.db");
        let root_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        fs::copy(
            (root_path.parent())
                .unwrap()
                .join("rotkehlchen")
                .join("data")
                .join("global.db"),
            &db_path,
        )
        .await
        .expect("Failed to copy globaldb in create_globaldb macro");

        async move { GlobalDB::new(db_path).await.map(|db| (db, tmp_dir)) }
    }};
}

#[cfg(test)]
mod test {
    #[tokio::test]
    async fn collection_index_reuses_cache_after_external_price_updates() {
        let (db, dir) = create_globaldb!().await.unwrap();
        let before = db.get_spam_collection_index().await.unwrap();
        assert!(std::sync::Arc::ptr_eq(
            &before,
            &db.get_spam_collection_index().await.unwrap()
        ));
        let writer = rusqlite::Connection::open(dir.path().join("global.db")).unwrap();
        writer
            .execute(
                "INSERT INTO price_history(from_asset, to_asset, timestamp, price)
                 VALUES('BTC', 'USD', 1, '1')",
                [],
            )
            .unwrap();
        assert!(std::sync::Arc::ptr_eq(
            &before,
            &db.get_spam_collection_index().await.unwrap()
        ));
    }

    #[tokio::test]
    async fn collection_index_tracks_external_renames_and_mapping_changes() {
        let (db, dir) = create_globaldb!().await.unwrap();
        let before = db.get_spam_collection_index().await.unwrap();
        let writer = rusqlite::Connection::open(dir.path().join("global.db")).unwrap();
        let symbol = "TestRenamedDai";
        let dai = "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F";
        let changed = writer
            .execute(
                "UPDATE asset_collections SET symbol=? WHERE main_asset=?",
                [symbol, dai],
            )
            .unwrap();
        assert_eq!(changed, 1);
        let after = db.get_spam_collection_index().await.unwrap();
        assert_eq!(
            before.conflicts(1, "other", None, Some(symbol)).0,
            Some(false)
        );
        assert_eq!(
            after.conflicts(1, "other", None, Some(symbol)).0,
            Some(true)
        );

        let address = "0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1";
        assert_eq!(
            after.conflicts(10, address, None, Some(symbol)).0,
            Some(false)
        );
        let weth = "eip155:10/erc20:0x4200000000000000000000000000000000000006";
        let changed = writer
            .execute(
                "UPDATE multiasset_mappings SET asset=? WHERE collection_id=(
                    SELECT id FROM asset_collections WHERE main_asset=?
                ) AND asset=?",
                rusqlite::params![weth, dai, format!("eip155:10/erc20:{address}")],
            )
            .unwrap();
        assert_eq!(changed, 1);
        let remapped = db.get_spam_collection_index().await.unwrap();
        assert_eq!(
            remapped.conflicts(10, address, None, Some(symbol)).0,
            Some(true)
        );
    }

    #[tokio::test]
    async fn missing_global_database_is_not_created() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("global.db");
        assert!(super::GlobalDB::new(path.clone()).await.is_err());
        assert!(!path.exists());
    }

    #[tokio::test]
    async fn global_reads_run_off_the_runtime_thread() {
        let (db, _dir) = create_globaldb!().await.unwrap();
        let caller = std::thread::current().id();
        assert_ne!(
            caller,
            db.read(|_| Ok(std::thread::current().id())).await.unwrap()
        );
    }

    /// Test that the collections and coingecko ids are queried correctly.
    #[tokio::test]
    async fn test_query_asset_data() {
        let (globaldb, _tmp_dir) = create_globaldb!().await.unwrap();
        let wsteth = "eip155:1/erc20:0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0"; // wsteth
        let random_token = "eip155:1/erc20:0x7694e242C36B3Dd9481C6FDCc8F7C91Fc5BEc2bA";
        assert_eq!(
            globaldb.get_coingecko_id(wsteth).await.unwrap(),
            Some("wrapped-steth".to_string())
        );
        assert_eq!(globaldb.get_coingecko_id(random_token).await.unwrap(), None);
        // stored with an empty coingecko id, which must not be used to query coingecko
        let empty_id_token = "eip155:1/erc20:0x00907f9921424583e7ffBfEdf84F92B7B2Be4977"; // aEthGHO
        assert_eq!(
            globaldb.get_coingecko_id(empty_id_token).await.unwrap(),
            None
        );

        assert_eq!(
            globaldb.get_collection_main_asset(wsteth).await.unwrap(),
            Some(wsteth.to_string()),
        );
        assert_eq!(
            globaldb
                .get_collection_main_asset(random_token)
                .await
                .unwrap(),
            None,
        );
    }

    #[tokio::test]
    async fn test_query_asset_collection() {
        let (globaldb, _tmp_dir) = create_globaldb!().await.unwrap();
        assert_eq!(
            // 44 is GNO
            globaldb.get_assets_in_collection(44).await.unwrap(),
            vec![
                "eip155:1/erc20:0x6810e776880C02933D47DB1b9fc05908e5386b96",
                "eip155:100/erc20:0x9C58BAcC331c9aa871AFD802DB6379a98e80CEdb",
                "eip155:42161/erc20:0xa0b862F60edEf4452F25B4160F177db44DeB6Cf1"
            ]
        );

        assert_eq!(
            // case for unknown collection
            globaldb.get_assets_in_collection(99999).await.unwrap(),
            Vec::<String>::new(),
        );
    }

    #[tokio::test]
    async fn test_query_oracle_prices_with_filters_and_pagination() {
        let (globaldb, _tmp_dir) = create_globaldb!().await.unwrap();
        {
            let conn = globaldb.conn.lock().await;
            conn.execute(
                "INSERT OR REPLACE INTO price_history(from_asset, to_asset, source_type, timestamp, price) VALUES(?, ?, ?, ?, ?)",
                rusqlite::params!["ETH", "USD", "B", 4102444800_i64, "1234.5"],
            )
            .unwrap();
            conn.execute(
                "INSERT OR REPLACE INTO price_history(from_asset, to_asset, source_type, timestamp, price) VALUES(?, ?, ?, ?, ?)",
                rusqlite::params!["ETH", "USD", "C", 4102444801_i64, "2234.5"],
            )
            .unwrap();
            conn.execute(
                "INSERT OR REPLACE INTO price_history(from_asset, to_asset, source_type, timestamp, price) VALUES(?, ?, ?, ?, ?)",
                rusqlite::params!["ETH", "USD", "B", 4102444802_i64, "3234.5"],
            )
            .unwrap();
        }

        let filtered = globaldb
            .query_oracle_prices(super::OraclePricesQueryFilters {
                from_asset: Some("ETH".to_string()),
                to_asset: Some("USD".to_string()),
                source_type: Some("B".to_string()),
                from_timestamp: Some(4102444800_i64),
                to_timestamp: Some(4102444803_i64),
                limit: Some(10),
                offset: Some(0),
            })
            .await
            .unwrap();

        assert_eq!(filtered.entries_found, 2);
        assert!(filtered.entries_total >= 3);
        assert_eq!(filtered.entries_limit, -1);
        assert_eq!(filtered.entries.len(), 2);
        assert_eq!(filtered.entries[0].timestamp, 4102444802_i64);
        assert_eq!(filtered.entries[1].timestamp, 4102444800_i64);
        assert_eq!(filtered.entries[0].source_type, "coingecko");
        assert_eq!(filtered.entries[1].source_type, "coingecko");

        let paginated = globaldb
            .query_oracle_prices(super::OraclePricesQueryFilters {
                from_asset: Some("ETH".to_string()),
                to_asset: Some("USD".to_string()),
                source_type: Some("B".to_string()),
                from_timestamp: Some(4102444800_i64),
                to_timestamp: Some(4102444803_i64),
                limit: Some(1),
                offset: Some(1),
            })
            .await
            .unwrap();

        assert_eq!(paginated.entries_found, 2);
        assert!(paginated.entries_total >= 3);
        assert_eq!(paginated.entries_limit, -1);
        assert_eq!(paginated.entries.len(), 1);
        assert_eq!(paginated.entries[0].timestamp, 4102444800_i64);
        assert_eq!(paginated.entries[0].price, "1234.5");
    }
}
