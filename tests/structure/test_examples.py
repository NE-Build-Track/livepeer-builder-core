"""Each example says which engines it runs on (reviews of #106).

The examples named ``livepeer-builder`` with no version, so an installer could give them an M3 engine,
which has no events feed for the commerce example and no tenants for the other two. Then they named 0.4.0
or later, and 0.4.0 is not enough either: its session proxy sends every header of a caller on to a
runner's app, the signed sign-in headers the examples' authenticator reads among them. The engine keeps
an authenticator's own headers from the app since #337 (``credential_headers``), which the examples
rely on. So an example needs an engine later than 0.4.0. A wheel built from this checkout is a later
development version, and is taken; the next release is too.
"""

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

EXAMPLES = sorted(
    path.parent for path in (Path(__file__).resolve().parents[2] / "examples").glob("*/pyproject.toml")
)
SERVED = ("commerce", "service")  # the examples that serve the engine over HTTP


def test_there_are_three_examples() -> None:
    assert [example.name for example in EXAMPLES] == ["commerce", "embedded", "service"]


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda example: example.name)
def test_an_example_needs_an_engine_later_than_0_4_0(example: Path) -> None:
    needs = map(
        Requirement, tomllib.loads((example / "pyproject.toml").read_text())["project"]["dependencies"]
    )
    engine = [need for need in needs if canonicalize_name(need.name) == "livepeer-builder"]
    assert len(engine) == 1, "an example needs the engine, named once"
    versions = engine[0].specifier
    assert not versions.contains("0.3.0", prereleases=True), "an M3 engine satisfies this example"
    assert not versions.contains("0.4.0"), (
        "0.4.0 satisfies this example: its session proxy hands the sign-in headers to a runner's app"
    )
    for later in ("0.4.1.dev120", "0.4.1.dev143+g1380dfc4"):
        assert versions.contains(later, prereleases=True), "a wheel built from a checkout is taken"
    assert versions.contains("0.4.1") and versions.contains("0.5.0"), "the next release is taken"
    assert engine[0].extras == ({"server"} if example.name in SERVED else set())
