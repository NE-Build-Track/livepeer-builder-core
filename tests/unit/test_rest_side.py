"""ISS-29, D72 point 6: the REST side of the facade contract maps every problem code back to the error the
facade raises (``tests/unit/rest_client.py``).

The table is complete: every code REST answers an actor's call with is mapped, and every other code is
named here with why an actor's facade call never meets it. It is invertible: the error a code maps to is
described with that code again, so a REST answer and a facade error say the same thing.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from livepeer_builder.contracts import Failure, Job
from livepeer_builder.problems import _TITLES, describe
from tests.unit.rest_client import PROBLEM_ERRORS

# The codes no call of the actor facade (``ActorApi``) is answered with, and why.
NOT_ON_THE_ACTOR_FACADE = {
    "provider_rejected": "the provider refused an admin's command (allotment, a tenant's grant)",
    "provider_error": "the provider answered an admin's command with an error",
    "provider_outcome_unknown": "an admin's command left for the provider and no answer says if it applied",
    "already_allotted": "an admin's allotment",
    "cursor_mismatch": "a tenant's usage page, read by a tenant admin",
    "secret_reference_not_kept": "a payment key handed over to an engine, at allotment",
    "not_implemented": "the events feed, held (D60); sessions are served by an engine that runs jobs",
    "internal": "a defect, never a contract: the REST side fails the case on it",
}


def body(code: str) -> dict[str, object]:
    job = Job(
        id=uuid4(), actor_id="alice", tenant_id="default", operation_ref="op-1", mode="immediate",
        app="example/echo", capability=None, model=None, state="failed", attempts=(), failure=None,
        result=None, usage=None, created_at=datetime(2026, 1, 1, tzinfo=UTC),
        completed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )  # fmt: skip
    failed = job.model_copy(update={"failure": Failure(kind="no_offering", message="none")})
    held = failed if code == "job_failed" else job
    if code == "job_not_finished":
        held = job.model_copy(update={"state": "running", "completed_at": None})
    return {
        "code": code,
        "detail": f"the {code}",
        "errors": [{"msg": "the field"}],
        "job": held.model_dump(mode="json"),
    }


def test_every_code_is_mapped_or_named_as_off_the_actor_facade() -> None:
    codes = set(_TITLES)
    assert set(PROBLEM_ERRORS) <= codes, "the REST side maps a code REST never answers with"
    assert set(PROBLEM_ERRORS).isdisjoint(NOT_ON_THE_ACTOR_FACADE)
    assert codes - set(PROBLEM_ERRORS) == set(NOT_ON_THE_ACTOR_FACADE)


# REST's own 422, for a request whose shape is wrong before any engine call: the facade's nearest error,
# InvalidRequest, is described as invalid_request.
REST_ONLY = {"validation_failed": "invalid_request"}


@pytest.mark.parametrize("code", sorted(PROBLEM_ERRORS))
def test_each_mapped_error_is_described_with_its_code_again(code: str) -> None:
    assert describe(PROBLEM_ERRORS[code](body(code))).code == REST_ONLY.get(code, code)
