from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from rotkehlchen.accounting.cost_basis.pools import ASSET_MOVEMENT_TRANSIT_LOCATION

if TYPE_CHECKING:
    from rotkehlchen.fval import FVal
    from rotkehlchen.tasks.historical_balances import Bucket

TREATMENTS: Final = (
    'income', 'expense', 'payment', 'neutral', 'exclude', 'grant', 'donation', 'invoiced',
)
OVERRIDE_TREATMENTS: Final = (*TREATMENTS, 'receipt_units')
ANNUAL_CLOSE_DISABLED: Final = 'Annual close is disabled'
UNPAIRED_CONVERSION: Final = 'Expected a one-to-one conversion in this group.'


@dataclass(frozen=True)
class Movement:
    """One ordered economic leg. Custody buckets retain native asset identities."""

    ref: str
    timestamp: int
    amount: FVal
    source: Bucket | None
    destination: Bucket | None
    category: str
    treatment: str
    notes: str = ''
    pair: str = ''
    problem: str = ''
    group: str = ''
    matched_ref: str = ''
    manual_price: FVal | None = None
    wrapped_asset: str = ''
    wrapped_amount: FVal | None = None
    payment_tx: str = ''
    source_ids: tuple[int, ...] = ()
    source_keys: tuple[str, ...] = ()
    source_details: tuple[tuple[str, str], ...] = ()
    arrival_timestamp: int | None = None
    additional: bool = False
    generated_profit: bool = False
    boundary_transfer: bool = False

    @property
    def bucket(self) -> Bucket:
        if self.source is not None and self.source.location != ASSET_MOVEMENT_TRANSIT_LOCATION:
            return self.source

        assert self.destination is not None
        return self.destination
