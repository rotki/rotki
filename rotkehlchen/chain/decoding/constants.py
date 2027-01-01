from typing import Final

CPT_GAS: Final = 'gas'
# Keep cancellation and scheduler yields frequent within a single large transaction.
MIN_LOGS_PROCESSED_TO_SLEEP: Final[int] = 25
