from enum import auto

from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin


class EventAccountingRuleStatus(SerializableEnumNameMixin):
    HAS_RULE = auto()
    PROCESSED = auto()
    NOT_PROCESSED = auto()
