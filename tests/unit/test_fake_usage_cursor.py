"""``FakeUsageSource`` refuses a malformed cursor as Batteries does, with ``CursorMismatch``."""

import sys
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from livepeer_builder.contracts import UsageRow
from livepeer_builder.errors import CursorMismatch
from livepeer_builder.testing import FakeUsageSource


# a superscript two, an Arabic-Indic one, a letter, and another list's cursor
@pytest.mark.parametrize("cursor", ["c\u00b2", "c\u0661", "cx", "d1"])
async def test_a_cursor_that_is_no_ascii_number_is_a_cursor_mismatch(cursor: str) -> None:
    with pytest.raises(CursorMismatch):
        await FakeUsageSource().page(cursor)


def row(number: int) -> UsageRow:
    return UsageRow(
        id=f"u{number}",
        event_id=None,
        status="applied",
        manifest_id=None,
        allocation_id="alloc-1",
        payment_session_id=None,
        request_id=None,
        pipeline=None,
        computed_fee_eth=None,
        computed_fee_usd=None,
        currency=None,
        created_at=datetime(2026, 12, 21, tzinfo=UTC),
    )


LIMIT = 4300  # Python's own default for the digits ``int`` reads


@pytest.fixture
def int_limit() -> Iterator[None]:
    """The limit the test is written for, whatever the process was started with: ``PYTHONINTMAXSTRDIGITS``
    may raise it or turn it off, and the offsets below would then be read (review of #349)."""
    before = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(LIMIT)
    yield
    sys.set_int_max_str_digits(before)


@pytest.mark.usefixtures("int_limit")
@pytest.mark.parametrize("digits", [LIMIT + 1, 5000])
async def test_an_offset_with_more_digits_than_int_reads_is_a_cursor_mismatch(digits: int) -> None:
    """Review of #106. Every character is an ASCII digit, and ``int`` still refuses the text when it has
    more digits than its limit. That is no cursor of the fake's, so it is refused as any other is, in the
    list of every row and in one tenant's."""
    source = FakeUsageSource([row(1), row(2)], page_size=1, grant_of={"alloc-1": "acme"})
    every = (await source.page(None)).next_cursor
    tenant = (await source.tenant_page("acme", None)).next_cursor
    assert every.endswith("1") and tenant.endswith("1")
    with pytest.raises(CursorMismatch):
        await source.page(every + "9" * digits)
    with pytest.raises(CursorMismatch):
        await source.tenant_page("acme", tenant + "9" * digits)
    assert [item.id for item in (await source.tenant_page("acme", tenant)).items] == ["u2"]
