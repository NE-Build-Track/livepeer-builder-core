"""Base model and shared value types for every contract that crosses the engine boundary."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal
from urllib.parse import SplitResult, urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)


class Contract(BaseModel):
    """Frozen, strict base: the same class is used in-process and as the REST/MCP schema."""

    model_config = ConfigDict(frozen=True, extra="forbid")


Currency = Literal["USD", "ETH"]

# A background failure as ``GET /readyz`` shows it (#113, C7): a closed set, so the schema publishes it and
# an exception's text does not fit. What a discovery source or a usage source did, and, for cost sync,
# a failure in the engine's own store after the usage source answered.
SourceFailureCode = Literal["unavailable", "invalid_answer"]
FailureCode = Literal["unavailable", "invalid_answer", "store_error"]


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


# Text a record keeps (an id, a label, a reference): at most 200 characters (``store.schema.ID``) and no
# NUL. SQLite takes anything; PostgreSQL refuses either when the row is written, which for allotment
# is after the provider key was funded. So it is refused where the request is parsed. A lone surrogate
# (JSON's ``"\ud800"``) is refused there too, by pydantic itself: text with a length limit must be valid
# Unicode (``string_unicode``). ``tests/unit/test_stored_text.py`` pins that.
StoredText = Annotated[str, Field(max_length=200), AfterValidator(_no_nul)]
# A paging cursor (ISS-29): text the engine wrote and reads back, never stored. It names up to two ids, so
# it may be longer than one; the same NUL and Unicode rules hold. The bound is the longest cursor
# ``contracts/paging.py`` writes: base64url of the JSON of two stored ids of 200 characters. A control
# is escaped as ``\\u00XX`` (3235 characters). A non-BMP character is four UTF-8 bytes and is shorter.
# A shorter bound would make ``Link`` hand the caller a cursor the next request 422s.
CursorText = Annotated[str, Field(max_length=3235), AfterValidator(_no_nul)]


def _one_path_segment(value: str) -> str:
    if value in (".", "..") or any(c in "/\\?#%" or ord(c) < 32 or 127 <= ord(c) < 160 for c in value):
        raise ValueError(
            "must not contain '/', '\\', '?', '#', '%' or a control character, or be '.' or '..'"
        )
    return value


def _without_surrounding_whitespace(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


# A grant id: stored text that the payment provider's URL path reads as one segment, whatever a client or
# server normalizes (#113, C10). The engine places it in ``/v1/grants/{grant_id}/fund``, where ``..`` or a
# ``/`` would name another resource. It is held to no pattern such as a UUID: the provider chooses its ids.
# Whitespace around it is removed first, so the value checked is the value the engine uses: ``" .."`` is
# ``..`` and refused, ``" grant_1"`` is ``grant_1``, and only whitespace is no grant chosen.
GrantId = Annotated[
    StoredText, BeforeValidator(_without_surrounding_whitespace), AfterValidator(_one_path_segment)
]
_GRANT_ID = TypeAdapter(GrantId)


def names_a_grant(grant_id: str) -> bool:
    """Whether the engine's routes name a grant by ``grant_id`` as it is written: a ``GrantId`` with no
    white space around it, which a route would remove and so name another grant, and not empty. Asked of
    an id the payment provider answered with, before the engine takes the grant as a tenant or puts its
    id in a path (#158)."""
    try:
        return bool(grant_id) and _GRANT_ID.validate_python(grant_id) == grant_id
    except ValidationError:
        return False


class Money(Contract):
    """An exact amount in one currency. Serialized as a decimal string, never a float."""

    amount: Decimal
    currency: Currency

    @field_validator("amount")
    @classmethod
    def _finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("amount must be finite")
        return value

    @classmethod
    def zero(cls, currency: Currency) -> "Money":
        return cls(amount=Decimal(0), currency=currency)


# The payment provider's amount (Batteries v0.0.3, internal/units/eth.go and API.md): an unsigned decimal
# string with no exponent and at most 18 fractional digits. The engine sends ``format(amount, "f")``
# (adapters/batteries.py), so an amount refused here is one the provider would refuse after the ledger
# recorded the command, or one it would take as written (#112, C11).
AMOUNT_DECIMALS = 18
# The provider's own bound (256 digits once scaled) is effectively none, so the engine sets one: a single
# command never moves more than 10^9 USD or ETH (more than the ether in existence). It stops an amount
# typed in wei or with its digits run together, and with 18 places it keeps every amount within 28
# significant digits, exact in Python's default decimal context. A constant, not a setting.
MAX_AMOUNT = Decimal(10**9)


def _provider_amount(money: Money) -> Money:
    amount = money.amount
    if amount > MAX_AMOUNT:
        raise ValueError(f"amount must be at most {MAX_AMOUNT}")
    exponent = amount.as_tuple().exponent  # an int: Money is finite
    if isinstance(exponent, int) and exponent < -AMOUNT_DECIMALS:
        raise ValueError(f"amount must have at most {AMOUNT_DECIMALS} decimal places")
    return money


def _unsigned(money: Money) -> Money:
    if money.amount.is_signed():  # -0 too: the provider takes no sign
        raise ValueError("amount must be zero or more, with no sign")
    return money


# Top-ups and grants: within the provider's format and the engine's bound. That they are positive stays
# their command's rule (InvalidRequest, 400), as before, for an amount this check lets through. The
# check does not look at the sign, so a non-positive amount with more than 18 decimal places is refused
# here first (422): invalid either way, with another status.
TopUpAmount = Annotated[Money, AfterValidator(_provider_amount)]
# Allotment: zero or more (zero sets up an identity with no money), within the same format and bound.
AllotAmount = Annotated[Money, AfterValidator(_unsigned), AfterValidator(_provider_amount)]


def split_url(value: str) -> SplitResult | None:
    """The parts of an address, or None when ``urlsplit`` refuses it (an unclosed IPv6 literal, a port that
    is no number, or a character that would read as another one). Its own words can quote the address, and
    what refuses a setting repeats no value."""
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018  (read when it is asked for, and refused then)
    except ValueError:
        return None
    return parts


def split_http_url(value: str) -> SplitResult | None:
    """The parts of an address the engine can call over HTTP, or None: http or https, a host, no space."""
    parts = split_url(value)
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return None if any(char.isspace() for char in value) else parts


HIDDEN_INPUT = "[hidden]"  # what a refusal's errors() and json() say was given


def without_input(detail: Mapping[str, Any]) -> Any:  # one of pydantic's InitErrorDetails
    """A refused value as pydantic reported it, with ``HIDDEN_INPUT`` for what was given: the settings
    hold secrets, and no form of their refusal repeats one (``config.py``). A rule's exception in the
    context becomes its message, so the refusal's words stay the rule's own."""
    line = {"type": detail["type"], "loc": detail["loc"], "input": HIDDEN_INPUT}
    if "ctx" in detail:
        line["ctx"] = {
            name: str(value) if isinstance(value, BaseException) else value
            for name, value in detail["ctx"].items()
        }
    return line
