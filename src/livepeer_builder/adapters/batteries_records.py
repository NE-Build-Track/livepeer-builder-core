"""A Batteries grant, allocation or new key, read from the object that answers for it (#114, C21).

Split from ``batteries.py``, which holds the HTTP calls: this module holds no client, only what one
object of a management answer must look like to be a ``GrantRecord``, a ``TenantGrant``, an ``Allowance``
or a ``NewAllocationKey``. Anything else is an answer the engine cannot read: a ``ProviderError`` that is
no refusal and quotes no value, never an empty text and never a zero. Baseline:
livepeer/clearinghouse-batteries v0.0.3 (docs/references/batteries-api.md).
"""

import json
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import SecretStr

from livepeer_builder.contracts import (
    Allowance,
    Currency,
    GrantRecord,
    Money,
    NewAllocationKey,
    TenantGrant,
)
from livepeer_builder.contracts.costs import storable_fee
from livepeer_builder.errors import ProviderError

_NO_AMOUNT = ("", "[error]")  # what Batteries serves, with null, for an amount it has not or cannot convert
Held = tuple[Decimal, Decimal, Decimal]  # of a grant's allocations: allotted, spent, still held unspent
NOTHING_HELD: Held = (Decimal(0), Decimal(0), Decimal(0))  # a grant with no allocation


def grant_from_item(item: dict[str, Any], *, on_a_page: bool = False) -> GrantRecord:
    """A grant as Batteries serves it, in a list or alone: ``id`` a non-empty string, ``currency``
    ``usd`` or ``eth`` (``_currency``), and ``name``, ``status``, the total and ``metadata`` strings
    where present. Any other object is an
    answer the engine cannot read (#114, C21), never a grant with no tag: a resumed create would read
    "no such grant" and create a second one.

    ``on_a_page`` is for a page that is read to find one grant by its tag (``grant_page``, #158). There
    an id with a lone surrogate is served as it is: refused, one such grant, of anyone's, failed its
    page for every search, and the tagged grant on that page was never found. The engine checks the id
    of the grant it takes (``services.grants.tenant_id_of``) before a record or a path names it. A name
    or a status with one is served there the same way, and so is a currency that is no ``usd`` or ``eth``
    (A11): the search reads a grant's tag and no more, so one grant's currency, of anyone's, does not fail
    every resumed onboarding. Every other read takes the currency by ``_currency``."""
    currency = _optional(item, "currency").upper() if on_a_page else _currency(item)
    return GrantRecord(
        id=required(item, "id", text=not on_a_page),
        name=_optional(item, "name", text=not on_a_page),
        status=_optional(item, "status", text=not on_a_page),
        currency=currency,
        total=_optional(item, f"total_{currency.lower()}", text=not on_a_page)
        if currency in ("USD", "ETH")
        else "",
        metadata=_metadata(_optional(item, "metadata")),
    )


def tenant_grant(item: dict[str, Any], held: Held) -> TenantGrant:
    """A grant as Batteries serves it, as the tenant whose id it is. Batteries serves a grant's total and
    no unallocated balance (v0.0.3, ``internal/store/manage.go``, ``listQuery``), so that is the total
    less ``allotted``, what the grant's allocations hold: each one's ``allocated`` amount, which a revoke
    lowers by what it returns. The grant is read first: an allotment made between the two reads is
    counted and a top-up is not yet, so the difference is held at zero, below which the provider never
    lets the balance go. A figure to show, never one the engine refuses by.

    ``held`` is what the grant's allocations hold, what they have spent and what they still hold
    unspent. The second is the tenant's payment usage (#166): Batteries serves ``spent_<currency>`` on
    each allocation, a revoked one too. The third is ``allocated_unspent`` (#167). A revoked allocation
    adds nothing to it: the revoke that returned its unspent funds to the grant lowered its ``allocated``
    to what it had spent, so those funds are in the unallocated balance and counted there only."""
    currency = _currency(item)
    total = amount_of(item, "total")
    allotted, spent, unspent = held
    return TenantGrant(
        tenant_id=required(item, "id"),
        name=_optional(item, "name", text=True),
        status=_optional(item, "status", text=True),
        total=Money(amount=total, currency=currency),
        unallocated=Money(amount=max(total - allotted, Decimal(0)), currency=currency),
        spent=Money(amount=spent, currency=currency),
        allocated_unspent=Money(amount=unspent, currency=currency),
    )


def _currency(item: dict[str, Any]) -> Currency:
    """A grant's or an allocation's currency: Batteries serves each with ``usd`` or ``eth``. Any other,
    none or ``""`` included, is an answer the engine cannot read (#114, C21), never a currency the engine
    picks (A11: four readers picked three, and a USD grant with none was reported in ETH). It is read as
    text first: it names the amount read (``total_usd``), and one with a lone surrogate would be in an
    error no JSON answer holds (#158)."""
    currency = _optional(item, "currency", text=True).upper()
    if currency not in ("USD", "ETH"):
        raise ProviderError(200, "Batteries answered with no usable currency")
    return "USD" if currency == "USD" else "ETH"


def amount_of(item: dict[str, Any], name: str) -> Decimal:
    """``<name>_usd`` or ``<name>_eth``, by the item's currency (``_currency``): a decimal string, or
    an answer the engine cannot read (#114, C21), never a zero."""
    key = f"{name}_{_currency(item).lower()}"
    value = item.get(key)
    amount = _decimal(value) if isinstance(value, str) else None
    if amount is None or not _addable(amount):
        raise ProviderError(200, f"Batteries answered with no usable {key}")
    return amount


def _addable(amount: Decimal) -> bool:
    """Whether the engine reads ``amount`` as an amount of money: a finite number whose digits, written
    out, are no more than the 64 an amount is stored in (``storable_fee``). ``9E+999999`` is finite and
    is not one: the engine adds what a grant's allocations hold and have spent, and two such amounts
    cannot be added (``decimal.Overflow``, a 500; #158). Batteries writes no exponent."""
    return storable_fee(amount)


def required(body: dict[str, Any], key: str, *, text: bool = True) -> str:
    """A value the answer has to carry: a non-empty string, as Batteries serves every id and a new key's
    secret. Anything else, a missing key included, is an answer the engine cannot read (#114, C21): a
    ``ProviderError`` that is no refusal and quotes no value. So is a string with a lone surrogate
    (#158): it is no Unicode text, and no URL path, secret store or database takes it. ``text=False``
    takes such a string, for the one value that goes to none of them as it is read: the id of a grant
    on a page that is searched for a tag (``grant_from_item``)."""
    value = body.get(key)
    is_text = isinstance(value, str) and (not text or value.encode("utf-8", "ignore").decode() == value)
    if not isinstance(value, str) or not value or not is_text:
        raise ProviderError(200, f"Batteries answered with no usable {key}")
    return value


def _optional(body: dict[str, Any], key: str, *, text: bool = False) -> str:
    """A text the answer may leave out, ``""`` then. One that is no string is never turned into text.
    With ``text``, one with a lone surrogate is an answer the engine cannot read either, as an id with
    one is (``required``): it is a text the engine passes on in an answer, a grant's name or status or
    an allocation's status, and no JSON answer holds it. The tenant list answered a bare 500 for such
    a name, and ``GET /v1/allowance`` for such a status (#158)."""
    value = body.get(key, "")
    if not isinstance(value, str):
        raise ProviderError(200, f"Batteries answered with a {key} that is not a string")
    if text and value.encode("utf-8", "ignore").decode() != value:
        raise ProviderError(200, f"Batteries answered with a {key} that is not text")
    return value


def _metadata(raw: str) -> dict[str, str]:
    """A grant's metadata when it is a JSON object of strings (the engine's tag); free text reads as {},
    and so does JSON the decoder cannot read (nested past its depth, a number past its digit limit)."""
    try:
        parsed = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): value for key, value in parsed.items() if isinstance(value, str)}


def allowance_from_body(body: dict[str, Any]) -> Allowance:
    """Allocation reads carry allocated_/available_/spent_ suffixed by the allocation's currency."""
    currency = _currency(body)
    suffix = currency.lower()
    return Allowance(
        allocation_id=required(body, "id"),
        status=_optional(body, "status", text=True),
        granted=_money(body, f"allocated_{suffix}", currency),
        spent=_money(body, f"spent_{suffix}", currency),
        available=_money(body, f"available_{suffix}", currency),
    )


def new_key(body: dict[str, Any]) -> NewAllocationKey:
    return NewAllocationKey(
        allocation_id=required(body, "allocation_id"),
        api_key_id=required(body, "id"),
        secret=SecretStr(required(body, "api_key")),
    )


def _money(body: dict[str, Any], key: str, currency: Currency) -> Money | None:
    """An allocation's amount, or None where the answer states none or the engine reads none: unknown,
    never zero. A stated amount that is no finite number (``NaN``, ``Infinity``), or has more digits than
    an amount the engine keeps (``_addable``), is an answer the engine cannot read, as a grant's total
    is (``amount_of``)."""
    amount = _decimal(body.get(key))
    if amount is not None and not _addable(amount):
        raise ProviderError(200, f"Batteries answered with no usable {key}")
    return None if amount is None else Money(amount=amount, currency=currency)


def _decimal(value: Any) -> Decimal | None:
    if value is None or value in _NO_AMOUNT:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None
