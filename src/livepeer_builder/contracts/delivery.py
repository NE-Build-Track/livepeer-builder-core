"""Tenant delivery decisions and the immutable transfer reserved for a signer rejection."""

from typing import Annotated, Literal

from pydantic import Field

from livepeer_builder.contracts.common import Contract, Money, StoredText


class DeliveryMark(Contract):
    outcome: Literal["delivered", "failed"]
    # A signed-ticket event identifies one payment window. Non-streaming requests omit this.
    window: Annotated[StoredText, Field(min_length=1)] | None = None


class CreditBatch(Contract):
    reference: str
    allocation_id: str
    amount: Money
