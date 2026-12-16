"""What ``lpb costs verify`` reports (ISS-35, D79): the costs the engine keeps, beside the same costs rebuilt
from its records and the provider's ledger."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from livepeer_builder.contracts.common import Contract

DifferenceKind = Literal["job_cost", "match", "allocation", "usage_row"]


class CostDifference(Contract):
    """One thing the engine keeps that a rebuild does not give. ``None`` on a side says it has none."""

    kind: DifferenceKind
    # job_cost: the job. match: "{job}/{attempt}/{manifest}". allocation: the allocation, for its fees that no
    # kept job's cost has (unattributed, and purged). usage_row: the provider's row id.
    id: str
    stored: dict[str, Any] | None
    rebuilt: dict[str, Any] | None


class SetAsideRecord(Contract):
    """A usage row cost sync could not read or store: in no cost, so an operator has to account for it."""

    id: str
    reason: str
    computed_fee_eth: Decimal | None
    computed_fee_usd: Decimal | None
    set_aside_at: datetime
    content: str | None  # up to 2000 characters of the row as received; None before migration 0026


class CostVerification(Contract):
    """``ok`` when nothing differs. Set-aside rows are named and are no difference: both sides leave them
    out."""

    ok: bool
    jobs: int  # ended jobs whose cost was compared
    usage_rows: int  # the provider's rows the rebuild read and stored
    rows_not_synced: int  # of those, the ones newer than the engine's last sync, which both sides were given
    differences: tuple[CostDifference, ...]
    set_aside: tuple[SetAsideRecord, ...]
