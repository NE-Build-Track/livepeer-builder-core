"""ISS-29, D72 point 6: the REST side of the facade contract maps every problem code back to the error the
facade raises (``tests/unit/rest_client.py``).

The table is complete: every code REST answers an actor's call with is mapped, and every other code is
named here with why an actor's facade call never meets it. It is invertible: the error a code maps to is
described with that code again, so a REST answer and a facade error say the same thing.
"""

import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from livepeer_builder.contracts import Failure, Job
from livepeer_builder.problems import _TITLES, describe
from tests.unit.rest_client import PROBLEM_ERRORS, RETRY_AFTER_S

SOURCE = Path(__file__).resolve().parents[2] / "src" / "livepeer_builder"

# The codes no call of the actor facade (``ActorApi``) is answered with, and why.
NOT_ON_THE_ACTOR_FACADE = {
    "provider_rejected": "the provider refused an admin's command (allotment, a tenant's grant)",
    "provider_error": "the provider answered an admin's command with an error",
    "provider_outcome_unknown": "an admin's command left for the provider and no answer says if it applied",
    "already_allotted": "an admin's allotment",
    "cursor_mismatch": "a tenant's usage page, read by a tenant admin",
    "secret_reference_not_kept": "a payment key handed over to an engine, at allotment",
    "not_implemented": "the events feed and sessions are served by an engine that runs jobs, over a store that keeps them",
    "internal": "a defect, never a contract: the REST side fails the case on it",
    "request_too_large": "the HTTP layer's limit on a request's size, before any facade call: no facade error",
    "runner_list_unread": "the clearinghouse's runner list, read by an enterprise's engine",
}


def answered_codes() -> set[str]:
    """Every code REST answers with: those ``describe`` names, and each a handler writes itself
    (``problem(413, "request_too_large", ...)``), so a code no table lists still counts (Cursor, #235)."""
    written = {
        found
        for module in SOURCE.rglob("*.py")
        for found in re.findall(r'problem\(\s*\d{3},\s*"([a-z_]+)"', module.read_text())
    }
    return set(_TITLES) | written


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
        "floor": 4,  # cursor_expired's three (ISS-46)
        "resume_after": 9,
        "epoch": "e-1",
    }


def test_every_code_is_mapped_or_named_as_off_the_actor_facade() -> None:
    codes = answered_codes()
    assert {"request_too_large", "runner_list_unread"} <= codes  # written by handlers, in no table
    assert set(PROBLEM_ERRORS) <= codes, "the REST side maps a code REST never answers with"
    assert set(PROBLEM_ERRORS).isdisjoint(NOT_ON_THE_ACTOR_FACADE)
    assert codes - set(PROBLEM_ERRORS) == set(NOT_ON_THE_ACTOR_FACADE)


# REST's own 422, for a request whose shape is wrong before any engine call: the facade's nearest error,
# InvalidRequest, is described as invalid_request.
REST_ONLY = {"validation_failed": "invalid_request"}


@pytest.mark.parametrize("code", sorted(PROBLEM_ERRORS))
def test_each_mapped_error_is_described_with_its_code_again(code: str) -> None:
    assert describe(PROBLEM_ERRORS[code](body(code))).code == REST_ONLY.get(code, code)


@pytest.mark.parametrize("code", sorted(set(PROBLEM_ERRORS) - set(REST_ONLY)))
def test_a_mapped_error_says_again_what_rest_said(code: str) -> None:
    """The problem REST answered, mapped back and described again, has the same detail and Retry-After:
    result_expired's detail is not wrapped twice, and a wait that is not the default comes back (Cursor,
    #235)."""
    first = describe(PROBLEM_ERRORS[code]({**body(code), RETRY_AFTER_S: "7"}))
    if code in ("job_not_finished", "operation_in_progress", "no_capacity"):
        assert first.headers["Retry-After"] == "7"
    answered = {**first.body, "job": first.body.get("job", body(code)["job"])}  # a conflict: by header
    if "Retry-After" in first.headers:
        answered[RETRY_AFTER_S] = first.headers["Retry-After"]
    again = describe(PROBLEM_ERRORS[code](answered))
    assert (again.detail, again.headers.get("Retry-After")) == (
        first.detail,
        first.headers.get("Retry-After"),
    )
