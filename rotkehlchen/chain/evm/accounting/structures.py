from enum import auto
from typing import Any

from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.utils.mixins.enums import DBCharEnumMixIn


class TxAccountingTreatment(DBCharEnumMixIn):
    SWAP = auto()
    BASIS_TRANSFER = auto()
    LIQUIDITY_POOL = 12  # DB character L, preserving A and B for existing treatments


ACCOUNTING_SETTING_DB_TUPLE = tuple[
    int,  # taxable
    int,  # count_entire_amount_spend
    int,  # count_cost_basis_pnl
    str | None,  # accounting_treatment
]


class BaseEventSettings:
    """Acounting settings for history base entry events"""
    def __init__(
            self,
            taxable: bool,
            count_entire_amount_spend: bool,
            count_cost_basis_pnl: bool,
            accounting_treatment: TxAccountingTreatment | None = None,
    ):
        self.taxable = taxable
        self.count_entire_amount_spend = count_entire_amount_spend
        self.count_cost_basis_pnl = count_cost_basis_pnl
        self.accounting_treatment = accounting_treatment

    @classmethod
    def deserialize_from_db(cls, entry: ACCOUNTING_SETTING_DB_TUPLE) -> BaseEventSettings:
        return cls(
            taxable=bool(entry[0]),
            count_entire_amount_spend=bool(entry[1]),
            count_cost_basis_pnl=bool(entry[2]),
            accounting_treatment=TxAccountingTreatment.deserialize_from_db(entry[3]) if entry[3] else None,  # noqa: E501
        )

    def serialize_for_db(self) -> ACCOUNTING_SETTING_DB_TUPLE:
        return (
            self.taxable,
            self.count_entire_amount_spend,
            self.count_cost_basis_pnl,
            self.accounting_treatment.serialize_for_db() if self.accounting_treatment else None,
        )

    def serialize(self) -> dict[str, Any]:
        return {
            'taxable': {'value': self.taxable},
            'count_cost_basis_pnl': {'value': self.count_cost_basis_pnl},
            'count_entire_amount_spend': {'value': self.count_entire_amount_spend},
            'accounting_treatment': self.accounting_treatment.serialize() if self.accounting_treatment else None,  # noqa: E501
        }

    @classmethod
    def deserialize(cls, entry: dict[str, Any]) -> BaseEventSettings:
        """Deserialize the accounting settings from a serialized dict.

        - May raise a DeserializationError if any required fields are missing
        """
        try:
            return cls(
                taxable=entry['taxable']['value'],
                count_entire_amount_spend=entry['count_entire_amount_spend']['value'],
                count_cost_basis_pnl=entry['count_cost_basis_pnl']['value'],
                accounting_treatment=TxAccountingTreatment.deserialize(entry['accounting_treatment']) if entry['accounting_treatment'] else None,  # noqa: E501
            )
        except KeyError as e:
            raise DeserializationError(f'Failed to deserialize BaseEventSettings from {entry} due to missing key {e}') from e  # noqa: E501

    def __hash__(self) -> int:
        return hash(f'{self.taxable}{self.count_entire_amount_spend}{self.count_cost_basis_pnl}{self.accounting_treatment!s}')  # noqa: E501

    def __eq__(self, other: object) -> bool:
        return hash(self) == hash(other)
