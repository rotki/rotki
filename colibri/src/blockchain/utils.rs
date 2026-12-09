use sha3::{Digest, Keccak256};
use std::fmt::{Display, Formatter};

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct EvmAddress([u8; 20]);

impl EvmAddress {
    pub fn parse_checksummed(value: &str) -> Option<Self> {
        let address = value.strip_prefix("0x")?;
        if address.len() != 40 {
            return None;
        }

        let bytes: [u8; 20] = hex::decode(address).ok()?.try_into().ok()?;
        let lowercase = address.to_ascii_lowercase();
        let hash = Keccak256::digest(lowercase.as_bytes());
        for (index, character) in address.bytes().enumerate() {
            if character.is_ascii_alphabetic() {
                let hash_nibble = if index % 2 == 0 {
                    hash[index / 2] >> 4
                } else {
                    hash[index / 2] & 0x0f
                };
                if character.is_ascii_uppercase() != (hash_nibble >= 8) {
                    return None;
                }
            }
        }

        Some(Self(bytes))
    }
}

/// Converts any valid 40-hex-character `0x`/`0X` EVM address to its EIP-55 checksummed form.
pub fn to_checksum_address(value: &str) -> Option<String> {
    let hex_part = value
        .strip_prefix("0x")
        .or_else(|| value.strip_prefix("0X"))?;
    if hex_part.len() != 40 || hex::decode(hex_part).is_err() {
        return None;
    }

    let lowercase = hex_part.to_ascii_lowercase();
    let hash = Keccak256::digest(lowercase.as_bytes());
    let mut out = String::with_capacity(42);
    out.push_str("0x");
    for (index, ch) in lowercase.bytes().enumerate() {
        if ch.is_ascii_alphabetic() {
            let hash_nibble = if index % 2 == 0 {
                hash[index / 2] >> 4
            } else {
                hash[index / 2] & 0x0f
            };
            if hash_nibble >= 8 {
                out.push(ch.to_ascii_uppercase() as char);
            } else {
                out.push(ch as char);
            }
        } else {
            out.push(ch as char);
        }
    }
    Some(out)
}

/// Checks whether `address` is a valid base58-encoded 32-byte Solana address.
pub fn is_valid_solana_address(address: &str) -> bool {
    const ALPHABET: &[u8; 58] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
    if address.is_empty() {
        return false;
    }

    let mut bytes = Vec::new();
    for &b in address.as_bytes() {
        let Some(digit) = ALPHABET.iter().position(|&c| c == b) else {
            return false;
        };
        let mut carry = digit;
        for byte in bytes.iter_mut().rev() {
            carry += (*byte as usize) * 58;
            *byte = (carry & 0xff) as u8;
            carry >>= 8;
        }
        while carry > 0 {
            bytes.insert(0, (carry & 0xff) as u8);
            carry >>= 8;
        }
    }

    let leading_zeros = address.bytes().take_while(|&b| b == b'1').count();
    leading_zeros + bytes.len() == 32
}

impl Display for EvmAddress {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "0x{}", hex::encode(self.0))
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum AssetAddress {
    Evm(EvmAddress),
    Solana(String),
}

impl AssetAddress {
    /// Returns the address as a string, lowercased for EVM addresses
    pub fn as_str(&self) -> String {
        match self {
            AssetAddress::Evm(address) => address.to_string().to_ascii_lowercase(),
            AssetAddress::Solana(address) => address.clone(),
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct AssetIdentifier {
    pub chain_id: u64,
    pub contract_address: AssetAddress,
    pub token_id: Option<String>,
}

// Solana mainnet chain ID as used by smoldapp
const SOLANA_CHAIN_ID: u64 = 1151111081099710;
const SOLANA_ADDRESS_MIN_LENGTH: usize = 32;
const SOLANA_ADDRESS_MAX_LENGTH: usize = 44;

/// Parses an asset identifier supporting both EVM and Solana formats:
/// - EVM: "eip155:{chain_id}/{asset_type}:{contract_address}[/{token_id}]"
/// - Solana: "solana/{asset_type}:{contract_address}"
///
/// Examples:
///   - "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F" (ERC-20 token)
///   - "eip155:1/erc721:0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D/1" (ERC-721 NFT with token ID)
///   - "solana/token:So11111111111111111111111111111111111111112" (Solana SPL token)
///   - "solana/nft:7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU" (Solana NFT)
///
/// Returns None if the format is invalid or any required component is missing.
pub fn parse_asset_identifier(identifier: &str) -> Option<AssetIdentifier> {
    let parts: Vec<&str> = identifier.split('/').collect();
    if parts.len() < 2 {
        return None;
    }

    let blockchain_part = parts[0];
    if blockchain_part.starts_with("eip155:") {
        parse_evm_identifier(&parts)
    } else if blockchain_part == "solana" {
        parse_solana_identifier(&parts)
    } else {
        None
    }
}

/// Parse EVM (EIP-155) asset identifier
fn parse_evm_identifier(parts: &[&str]) -> Option<AssetIdentifier> {
    // Extract chain ID from "eip155:1" format
    let chain_parts: Vec<&str> = parts[0].splitn(2, ':').collect();
    debug_assert_eq!(chain_parts.len(), 2);
    debug_assert_eq!(chain_parts[0], "eip155");

    let chain_id = chain_parts[1].parse::<u64>().ok()?;

    // Parse asset type and contract address from "erc20:0x..." format
    let asset_parts: Vec<&str> = parts[1].splitn(2, ':').collect();
    if asset_parts.len() != 2 {
        return None;
    }

    let contract_address_str = asset_parts[1];
    if contract_address_str.is_empty() {
        return None;
    }

    let contract_address = EvmAddress::parse_checksummed(contract_address_str)?;
    let token_id = parts.get(2).map(|s| s.to_string());

    Some(AssetIdentifier {
        chain_id,
        contract_address: AssetAddress::Evm(contract_address),
        token_id,
    })
}

/// Parse Solana asset identifier
fn parse_solana_identifier(parts: &[&str]) -> Option<AssetIdentifier> {
    // Parse asset type and contract address from "token:So11..." format
    let asset_parts: Vec<&str> = parts[1].splitn(2, ':').collect();
    if asset_parts.len() != 2 {
        return None;
    }
    if !matches!(asset_parts[0], "token" | "nft") {
        return None;
    }

    // Validate Solana address format - base58 encoded, 32-44 characters
    let contract_address = asset_parts[1];
    if contract_address.is_empty()
        || contract_address.len() < SOLANA_ADDRESS_MIN_LENGTH
        || contract_address.len() > SOLANA_ADDRESS_MAX_LENGTH
    {
        return None;
    }

    Some(AssetIdentifier {
        chain_id: SOLANA_CHAIN_ID,
        contract_address: AssetAddress::Solana(contract_address.to_string()),
        token_id: None, // we don't need it for solana
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_asset_identifier_valid() {
        // Test ERC-20 format
        let erc20 = "eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F";
        let expected_erc20 = AssetIdentifier {
            chain_id: 1,
            contract_address: AssetAddress::Evm(
                EvmAddress::parse_checksummed("0x6B175474E89094C44Da98b954EedeAC495271d0F")
                    .unwrap(),
            ),
            token_id: None,
        };
        assert_eq!(parse_asset_identifier(erc20), Some(expected_erc20));

        // Test ERC-721 format
        let erc721 = "eip155:1/erc721:0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D/1";
        let expected_erc721 = AssetIdentifier {
            chain_id: 1,
            contract_address: AssetAddress::Evm(
                EvmAddress::parse_checksummed("0xBC4CA0EdA7647A8aB7C2061c2E118A18a936f13D")
                    .unwrap(),
            ),
            token_id: Some("1".to_string()),
        };
        assert_eq!(parse_asset_identifier(erc721), Some(expected_erc721));

        // Test Solana token format
        let solana_token = "solana/token:So11111111111111111111111111111111111111112";
        let expected_solana_token = AssetIdentifier {
            chain_id: SOLANA_CHAIN_ID,
            contract_address: AssetAddress::Solana(
                "So11111111111111111111111111111111111111112".to_string(),
            ),
            token_id: None,
        };
        assert_eq!(
            parse_asset_identifier(solana_token),
            Some(expected_solana_token)
        );

        // Test Solana NFT format
        let solana_nft = "solana/nft:7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU";
        let expected_solana_nft = AssetIdentifier {
            chain_id: SOLANA_CHAIN_ID,
            contract_address: AssetAddress::Solana(
                "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU".to_string(),
            ),
            token_id: None,
        };
        assert_eq!(
            parse_asset_identifier(solana_nft),
            Some(expected_solana_nft)
        );
    }

    #[test]
    fn test_parse_asset_identifier_invalid() {
        // Missing prefix
        assert_eq!(
            parse_asset_identifier("1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"),
            None
        );

        // Invalid prefix
        assert_eq!(
            parse_asset_identifier("eip123:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"),
            None
        );

        // Invalid chain ID
        assert_eq!(
            parse_asset_identifier("eip155:abc/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0F"),
            None
        );

        // Missing asset type
        assert_eq!(
            parse_asset_identifier("eip155:1:0x6B175474E89094C44Da98b954EedeAC495271d0F"),
            None
        );

        // Missing contract address
        assert_eq!(parse_asset_identifier("eip155:1/erc20:"), None);

        // Empty string
        assert_eq!(parse_asset_identifier(""), None);

        // Too few parts
        assert_eq!(parse_asset_identifier("eip155:1"), None);

        // Invalid hex address
        assert_eq!(
            parse_asset_identifier("eip155:1/erc20:0xInvalidAddress"),
            None
        );

        // Invalid EIP-55 checksum
        assert_eq!(
            parse_asset_identifier("eip155:1/erc20:0x6B175474E89094C44Da98b954EedeAC495271d0f"),
            None
        );

        // Invalid Solana asset type
        assert_eq!(
            parse_asset_identifier("solana/invalid:So11111111111111111111111111111111111111112"),
            None
        );

        // Solana address too short
        assert_eq!(parse_asset_identifier("solana/token:short"), None);

        // Solana address too long
        assert_eq!(
            parse_asset_identifier(
                "solana/token:ThisAddressIsTooLongForSolanaValidation12345678901234567890"
            ),
            None
        );

        // Missing Solana address
        assert_eq!(parse_asset_identifier("solana/token:"), None);
    }

    #[test]
    fn test_to_checksum_address() {
        assert_eq!(
            to_checksum_address("0x6b175474e89094c44da98b954eedeac495271d0f").as_deref(),
            Some("0x6B175474E89094C44Da98b954EedeAC495271d0F")
        );
        assert_eq!(
            to_checksum_address("0X6B175474E89094C44DA98B954EEDEAC495271D0F").as_deref(),
            Some("0x6B175474E89094C44Da98b954EedeAC495271d0F")
        );
        assert_eq!(to_checksum_address("0xInvalid"), None);
        assert_eq!(to_checksum_address("6b175474e89094c44da98b954eedeac495271d0f"), None);
    }

    #[test]
    fn test_is_valid_solana_address() {
        assert!(is_valid_solana_address(
            "So11111111111111111111111111111111111111112"
        ));
        assert!(is_valid_solana_address(
            "11111111111111111111111111111111"
        ));
        assert!(!is_valid_solana_address("short"));
        assert!(!is_valid_solana_address("0OIl"));
        assert!(!is_valid_solana_address(""));
    }
}
