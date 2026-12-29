"""Read external evidence for review without storing uploads or changing history."""
from typing import TYPE_CHECKING, Any

from .engine import year_bounds

if TYPE_CHECKING:
    from rotkehlchen.db.dbhandler import DBHandler


def preview(database: DBHandler, inputs: dict[str, Any]) -> dict[str, Any]:
    start, end = year_bounds(inputs['year'])
    if 'payments_csv' in inputs:
        from .history import iter_movements
        from .payments import preview_payments

        return preview_payments(
            legs=iter_movements(
                database=database,
                start=start,
                end=end,
                principal_protocols=frozenset(inputs.get('principal_protocols', [])),
            ),
            data=inputs['payments_csv'],
            column=inputs.get('payment_column', 'External ID'),
        )

    from .kusama import preview_kusama

    return preview_kusama(
        files=inputs['kusama_files'],
        start=start,
        end=end,
        address=inputs.get('kusama_address'),
    )
