from typing import Final

from rotkehlchen.fval import FVal

ZERO: Final = FVal(0)
ONE: Final = FVal(1)
EXP18_INT: Final = int(1e18)
# Tolerance used when querying claims in the database since we need to cast
# to float and we can loose precision in SQL. With lower tolerance the ens
# airdrop fails to get detected.
AIRDROPS_TOLERANCE: Final = FVal(10e-13)

# Could also try to extend HTTPStatus but looks complicated
# https://stackoverflow.com/questions/45028991/best-way-to-extend-httpstatus-with-custom-value
HTTP_STATUS_INTERNAL_DB_ERROR: Final = 542

NFT_DIRECTIVE: Final = '_nft_'

# API URLS
KRAKEN_BASE_URL: Final = 'https://api.kraken.com'
KRAKEN_API_VERSION: Final = '0'
KRAKEN_FUTURES_BASE_URL: Final = 'https://futures.kraken.com'
KRAKEN_FUTURES_API_VERSION: Final = 'v3'

DEFAULT_MAX_LOG_SIZE_IN_MB: Final = 300
DEFAULT_MAX_LOG_BACKUP_FILES: Final = 3
# Interval (in sqlite VM instructions) at which the DB progress callback fires.
# Since the gevent removal the callback is only a cancellation checkpoint, so the
# interval only bounds cancellation latency: 100k instructions is well under a
# millisecond of statement execution. The old value of 5000 dates from when the
# callback was the cooperative-scheduling yield and made scan-heavy queries pay a
# GIL reacquisition mid-statement every 5000 instructions -- a measured 7x slowdown
# next to CPU-bound threads (decoding, PnL processing).
DEFAULT_SQL_VM_INSTRUCTIONS_CB: Final = 100000
DEFAULT_LOGLEVEL: Final = 'DEBUG'
VALID_LOGLEVELS: Final = ('TRACE', 'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')

GLOBALDIR_NAME: Final = 'global'
GLOBALDB_NAME: Final = 'global.db'
USERSDIR_NAME: Final = 'users'
USERDB_NAME: Final = 'rotkehlchen.db'
# Prefix of the user directories moved aside after a failed login or account creation. They
# are kept in the users directory for recovery but are not profiles that can be logged into.
AUTO_BACKUP_DIR_PREFIX: Final = 'auto_backup_'
IMAGESDIR_NAME: Final = 'images'
ASSETIMAGESDIR_NAME: Final = 'assets'
AVATARIMAGESDIR_NAME: Final = 'avatars'
NFTIMAGESDIR_NAME: Final = 'nfts'
ALLASSETIMAGESDIR_NAME: Final = 'all'
CUSTOMASSETIMAGESDIR_NAME: Final = 'custom'
MISCDIR_NAME: Final = 'misc'
APPDIR_NAME: Final = 'app'
AIRDROPSDIR_NAME: Final = 'airdrops'
AIRDROPSPOAPDIR_NAME: Final = 'airdrops_poap'

DEFAULT_BALANCE_LABEL: Final = 'address'

CONTRACT_TAG_NAME: Final = 'Contract'
CONTRACT_TAG_DESCRIPTION: Final = 'System tag for smart contract addresses'
CONTRACT_TAG_BACKGROUND_COLOR: Final = '9370DB'
CONTRACT_TAG_FOREGROUND_COLOR: Final = 'FFFFFF'
