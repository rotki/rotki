use serde::{Deserialize, Deserializer};
use std::collections::HashSet;

fn deserialize_empty_as_none<'de, D>(deserializer: D) -> Result<Option<String>, D::Error>
where
    D: Deserializer<'de>,
{
    let opt = Option::<String>::deserialize(deserializer)?;
    Ok(opt.filter(|s| !s.is_empty()))
}

#[derive(Deserialize, Default, PartialEq, Eq, Clone, Copy)]
#[serde(rename_all = "snake_case")]
pub enum IgnoredAssetsHandling {
    #[default]
    None,
    Exclude,
    ShowOnly,
}

impl IgnoredAssetsHandling {
    pub fn keeps(self, id: &str, ignored: &HashSet<String>) -> bool {
        match self {
            IgnoredAssetsHandling::None => true,
            IgnoredAssetsHandling::Exclude => !ignored.contains(id),
            IgnoredAssetsHandling::ShowOnly => ignored.contains(id),
        }
    }
}

#[derive(Deserialize, Default)]
pub struct AssetsAllRequest {
    #[serde(default, deserialize_with = "deserialize_empty_as_none")]
    pub name: Option<String>,
    #[serde(default, deserialize_with = "deserialize_empty_as_none")]
    pub symbol: Option<String>,
    #[serde(default)]
    pub asset_type: Option<String>,
    #[serde(default)]
    pub asset_flag: Option<String>,
    #[serde(default, deserialize_with = "deserialize_empty_as_none")]
    pub address: Option<String>,
    #[serde(default, deserialize_with = "deserialize_empty_as_none")]
    pub evm_chain: Option<String>,
    #[serde(default)]
    pub ignored_assets_handling: IgnoredAssetsHandling,
    #[serde(default)]
    pub show_user_owned_assets_only: bool,
    #[serde(default)]
    pub show_whitelisted_assets_only: bool,
    #[serde(default)]
    pub identifiers: Option<Vec<String>>,
    #[serde(default)]
    pub limit: Option<usize>,
    #[serde(default)]
    pub offset: Option<usize>,
    #[serde(default)]
    pub order_by_attributes: Option<Vec<String>>,
    #[serde(default)]
    pub ascending: Option<Vec<bool>>,
}

#[derive(Deserialize)]
pub struct AssetsIdentifier {
    pub identifiers: Vec<String>,
}

/// How an asset search treats nfts.
///
/// Nfts are searched by a query of their own, separate from the asset search, so all three states
/// choose which queries to run rather than filter what comes back. That matters for `ShowOnly`:
/// both result sets are ranked and truncated to `limit` together, so a caller cannot get "nfts
/// only" by filtering the response of an `Include` search.
#[derive(Deserialize, Default, PartialEq, Eq, Clone, Copy)]
#[serde(rename_all = "snake_case")]
pub enum NftHandling {
    #[default]
    Exclude,
    Include,
    ShowOnly,
}

#[derive(Deserialize)]
pub struct AssetsLevenshteinSearch {
    pub value: Option<String>,
    pub evm_chain: Option<String>,
    pub asset_type: Option<String>,
    pub address: Option<String>,
    pub limit: usize,
    #[serde(default)]
    pub nft_handling: NftHandling,
}

#[derive(Deserialize)]
pub struct SpamPredictionEntry {
    pub identifier: String,
    #[serde(default)]
    pub tx_reference: Option<String>,
}

#[derive(Deserialize)]
pub struct SpamPredictionsRequest {
    pub tokens: Vec<SpamPredictionEntry>,
}
