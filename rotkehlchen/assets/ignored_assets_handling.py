from enum import auto
from typing import Literal

from rotkehlchen.utils.mixins.enums import SerializableEnumNameMixin


class IgnoredAssetsHandling(SerializableEnumNameMixin):
    NONE = auto()
    EXCLUDE = auto()
    SHOW_ONLY = auto()

    def operator(self) -> Literal['IN', 'NOT IN']:
        """Caller should make sure this is narrowed between exclude and show only"""
        if self == IgnoredAssetsHandling.EXCLUDE:
            return 'NOT IN'
        return 'IN'
