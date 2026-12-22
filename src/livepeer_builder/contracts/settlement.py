"""What ``lpb costs open`` reports and ``lpb costs settle`` answers (ISS-49, D88): the payments whose charges
the engine still waits for, and what an operator said of one."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from livepeer_builder.contracts.common import Contract

# Why a payment is still open. ``charge``: a charge is known to be missing. ``wait``: one may still come, and
# the next read of usage that is late enough settles it.
OpenFor = Literal["charge", "wait"]
AnswerKind = Literal["payment_session", "written_off"]


class OpenPayment(Contract):
    """One payment session of an ended job whose cost is not final."""

    job_id: UUID
    attempt_number: int
    seq: int  # which of the attempt's payment sessions, from 0
    tenant_id: str
    actor_id: str
    allocation_id: str | None
    manifest_id: str  # with the allocation, what to look for in the provider's usage
    payment_session_id: str
    ended_at: datetime | None  # the job's end
    answered: int | None
    unanswered: int | None
    charges: int  # of it that are stored
    open_for: OpenFor


class OpenPayments(Contract):
    revision: str  # the schema revision the database is at
    payments: tuple[OpenPayment, ...]


class PaymentAnswer(Contract):
    """What an operator said of one payment, as it is kept."""

    job_id: UUID
    attempt_number: int
    seq: int
    answer: AnswerKind
    payment_session_id: str | None
    answered_by: str
    reason: str
    answered_at: datetime


class Settlement(Contract):
    usage_rows_read: int  # new to the engine, in the read of usage the command made first
    answers: tuple[PaymentAnswer, ...]
