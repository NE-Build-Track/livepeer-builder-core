"""The body of every error answer: an RFC 9457 problem (ISS-29, D72; docs/contracts/engine.md#problems)."""

from typing import Any

from pydantic import BaseModel, ConfigDict

from livepeer_builder.contracts.jobs import FailureCategory, Recovery


class ProblemBody(BaseModel):
    """An error answer, sent as ``application/problem+json``. ``code`` is what a client branches on: a
    stable, open set. A problem has more members by code (``job``, ``kind``, ``reason``, ``operation``,
    ``actor``, ``milestone``, ``ticket``, ``limit_bytes``), so a client tolerates a member it does not
    know. ``errors`` lists the fields a 422 refused, as FastAPI reports them."""

    model_config = ConfigDict(extra="allow", frozen=True)

    type: str
    title: str
    status: int
    detail: str
    code: str
    category: FailureCategory | None = None
    recovery: Recovery | None = None
    errors: list[dict[str, Any]] | None = None
