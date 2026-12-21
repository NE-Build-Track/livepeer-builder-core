"""A claim the engine refuses is repeated nowhere (review of #106).

The refusal's own text never held the value. But it was raised while Pydantic's error was being handled,
and that error holds the value it refused: as the refusal's cause or its context, it is printed with any
traceback of the refusal, and an actor id, a tenant id or a role with it.
"""

import traceback
from collections.abc import Callable

import pytest

from livepeer_builder.adapters.jwt_claims import identity, role
from livepeer_builder.errors import NotAuthenticated

# Each value is named here and nowhere below: a traceback prints the source line of each frame.
ACTOR = "actor-7f3a"
TENANT = "tenant-9c1e"
ROLE = "superuser-of-acme"
LONG = ACTOR + "x" * 200  # longer than a record keeps
NUL = TENANT + "\x00"

REFUSED: dict[str, tuple[Callable[[], object], str]] = {
    "an id too long": (lambda: identity({"sub": LONG}, "sub"), ACTOR),
    "an id with a NUL": (lambda: identity({"tenant": NUL}, "tenant"), TENANT),
    "an unknown role": (lambda: role({"role": ROLE}, "role"), ROLE),
    "a role in a list": (lambda: role({"role": [ROLE]}, "role"), ROLE),
}


@pytest.mark.parametrize(("read", "value"), REFUSED.values(), ids=REFUSED.keys())
def test_a_refused_claim_is_in_no_traceback_of_its_refusal(read: Callable[[], object], value: str) -> None:
    with pytest.raises(NotAuthenticated) as refused:
        read()
    error = refused.value
    assert error.__cause__ is None, "the refusal is raised from Pydantic's error, which holds the value"
    assert error.__context__ is None, "the refusal was raised while Pydantic's error was being handled"
    assert value not in "".join(traceback.format_exception(error))


def test_a_claim_the_engine_takes_is_returned_as_it_is() -> None:
    assert identity({"sub": "x" * 200}, "sub") == "x" * 200
    assert role({"role": "auditor"}, "role") == "auditor"
    assert role({}, "role") == "actor"
