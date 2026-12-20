"""``FakeUsageSource`` refuses a malformed cursor as Batteries does, with ``CursorMismatch``."""

import pytest

from livepeer_builder.errors import CursorMismatch
from livepeer_builder.testing import FakeUsageSource


# a superscript two, an Arabic-Indic one, a letter, and another list's cursor
@pytest.mark.parametrize("cursor", ["c\u00b2", "c\u0661", "cx", "d1"])
async def test_a_cursor_that_is_no_ascii_number_is_a_cursor_mismatch(cursor: str) -> None:
    with pytest.raises(CursorMismatch):
        await FakeUsageSource().page(cursor)
