"""Keep annual tests independent of the temporary accounting rollout switch."""
from typing import Final

import pytest

from rotkehlchen.api import rest

ANNUAL_CLOSE_MARKS: Final = (
    [pytest.mark.accounting_update] if hasattr(rest, 'accounting_update_required') else []
)


def disable_annual_close_build(monkeypatch: pytest.MonkeyPatch) -> None:
    if len(ANNUAL_CLOSE_MARKS) == 0:
        pytest.skip('This build has no experimental accounting switch')
    monkeypatch.delenv('ROTKI_ACCOUNTING_UPDATE')
