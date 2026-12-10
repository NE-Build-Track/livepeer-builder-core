"""ISS-29: docs/contracts/rest.md is the REST contract, and it stays equal to what the engine serves.

Every operation the published specs hold (an engine in its ``both`` role, and a clearinghouse's public and
private listeners) has a row in ``rest.md``, and every row is an operation one of them serves. Every
member of the facade (``api.py``, and the ``EventFeed`` and ``SessionManager`` ports it exposes) is named
in ``rest.md``: on the row of the operation that calls it, or in the table of members with no route, with
the reason. A route or a facade member added later fails here until its row is written.
"""

import inspect
import json
import re
from pathlib import Path

from livepeer_builder import api
from livepeer_builder.docs_gen import render_openapi
from livepeer_builder.protocols import EventFeed, SessionManager

REST = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "rest.md"
OPERATION = re.compile(r"^\| `(GET|POST|PUT|PATCH|DELETE) (/[^`]*)` \|", re.MULTILINE)
# The facade, by the name a caller reaches each part with.
FACADES: list[tuple[str, type]] = [
    ("jobs", api.JobsApi),
    ("jobs.streaming", api.StreamingApi),
    ("costs", api.EngineCostsApi),
    ("discovery", api.DiscoveryApi),
    ("payments", api.AllowanceApi),
    ("keys", api.KeysApi),
    ("events", EventFeed),
    ("sessions", SessionManager),
    ("payments", api.PaymentsAdminApi),
    ("payments.tenants", api.TenantsApi),
    ("payments.usage", api.TenantUsageApi),
    ("payments.wallet", api.WalletApi),
    ("runner_list", api.RunnerListApi),
    ("", api.ActorApi),
    ("", api.ClearinghouseApi),
]


def documented() -> set[tuple[str, str]]:
    return set(OPERATION.findall(REST.read_text()))


async def served() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for role in ("both", "clearinghouse"):
        for path, operations in json.loads(await render_openapi(role))["paths"].items():
            found |= {(method.upper(), path) for method in operations}
    return found


def facade_members() -> set[str]:
    names: set[str] = set()
    for prefix, facade in FACADES:
        for name, member in inspect.getmembers(facade):
            if not name.startswith("_") and inspect.isfunction(member):
                names.add(f"{prefix}.{name}" if prefix else name)
    return names


async def test_every_served_operation_has_a_row_and_every_row_is_served() -> None:
    rows, routes = documented(), await served()
    missing = sorted(f"{method} {path}" for method, path in routes - rows)
    stale = sorted(f"{method} {path}" for method, path in rows - routes)
    assert not missing, f"add a row to docs/contracts/rest.md for each of {missing}"
    assert not stale, f"docs/contracts/rest.md has rows for operations no role serves: {stale}"


def test_every_facade_member_is_named_in_the_contract() -> None:
    text = REST.read_text()
    unnamed = sorted(name for name in facade_members() if f"`{name}`" not in text)
    assert not unnamed, (
        f"name each of {unnamed} in docs/contracts/rest.md: in the Facade column of the operation that "
        "calls it, or in 'Facade members with no route' with the reason"
    )


def test_each_operation_has_one_row() -> None:
    rows = OPERATION.findall(REST.read_text())
    repeated = sorted({f"{method} {path}" for method, path in rows if rows.count((method, path)) > 1})
    assert not repeated, f"docs/contracts/rest.md has more than one row for {repeated}"
