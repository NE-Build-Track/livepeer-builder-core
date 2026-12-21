"""Each example says the oldest engine it runs on (review of #106).

The examples named ``livepeer-builder`` with no version, so an installer could give them an M3 engine,
which has no events feed for the commerce example and no tenants for the other two. They run on 0.4.0,
the first M4 release: the examples' own tests pass against that wheel. A wheel built from this checkout
is a later development version, and is taken too.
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
def test_an_example_names_the_oldest_engine_it_runs_on(example: Path) -> None:
    needs = map(
        Requirement, tomllib.loads((example / "pyproject.toml").read_text())["project"]["dependencies"]
    )
    engine = [need for need in needs if canonicalize_name(need.name) == "livepeer-builder"]
    assert len(engine) == 1, "an example needs the engine, named once"
    versions = engine[0].specifier
    assert not versions.contains("0.3.0", prereleases=True), "an M3 engine satisfies this example"
    assert versions.contains("0.4.0"), "the first M4 release runs this example"
    assert versions.contains("0.4.1.dev120", prereleases=True), "a wheel built from a checkout is taken"
    assert engine[0].extras == ({"server"} if example.name in SERVED else set())
