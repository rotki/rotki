from typing import Final

from rotkehlchen.types import SolanaAddress

# CoW Protocol Solana production settlement program
# https://github.com/cowprotocol/solana-programs
COWSWAP_SETTLEMENT_PROGRAM: Final = SolanaAddress('Moook87DzJ25dELx3LXJ3dnu5a4ERVFwKo1PWWF4p7Y')

BEGIN_SETTLE_DISCRIMINATOR: Final = 0
FINALIZE_SETTLE_DISCRIMINATOR: Final = 1

# BeginSettle wire format:
# [discriminator: u8][finalize_ix_index: u16 LE][auction_id: i64 LE][n: u8]
# [transfer_count: u8 * n][amount: u64 LE * T]
BEGIN_SETTLE_HEADER_LEN: Final = 12
# Fixed accounts: [solver, instructions_sysvar, state_pda, spl_token_program, token_2022_program]
BEGIN_SETTLE_FIXED_ACCOUNTS: Final = 5
# Per-order fixed accounts before destinations: [order_pda, sell_token_account, sell_mint]
BEGIN_SETTLE_ORDER_FIXED_ACCOUNTS: Final = 3

# FinalizeSettle wire format:
# [discriminator: u8][begin_ix_index: u16 LE][bump: u8 * n][amount: u64 LE * n]
FINALIZE_SETTLE_HEADER_LEN: Final = 3
# Fixed accounts: [instructions_sysvar, state_pda, spl_token_program, token_2022_program]
FINALIZE_SETTLE_FIXED_ACCOUNTS: Final = 4
# Per-push accounts: [source_buffer, destination, mint]
FINALIZE_SETTLE_PUSH_ACCOUNTS: Final = 3
# Per-push bytes in instruction data: 1 byte bump + 8 bytes u64 LE amount
FINALIZE_SETTLE_PUSH_DATA_LEN: Final = 9
