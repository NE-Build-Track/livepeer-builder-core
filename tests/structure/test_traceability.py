"""ISS-23: a traceability file cites checks by name (``tests/...::test_name``), so every name it cites must
exist. scripts/check_docs.py runs the check on every traceability file; these pin what it catches."""

import runpy
from collections.abc import Callable
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_docs.py"
Check = Callable[[str], list[str]]


def missing_citations() -> Check:
    check: Check = runpy.run_path(str(SCRIPT))["missing_test_citations"]
    return check


def test_a_cited_test_that_does_not_exist_is_reported() -> None:
    text = "| Revoked | ... | `tests/unit/test_access.py::test_no_such_check` | U | fixture | ISS-23 |"
    assert missing_citations()(text) == ["tests/unit/test_access.py::test_no_such_check"]


def test_a_cited_file_that_does_not_exist_is_reported() -> None:
    assert missing_citations()("`tests/unit/test_nowhere.py::test_x`") == [
        "tests/unit/test_nowhere.py::test_x"
    ]


def test_every_m4_row_is_tagged_injected_or_observed() -> None:
    """ISS-35: a failure a test makes and one seen on real components are different evidence. A row that does
    not say which it is reads as the stronger."""
    text = (SCRIPT.parents[1] / "docs" / "product-specs" / "m4-traceability.md").read_text()
    rows = [line for line in text.splitlines() if line.startswith("| ") and line.count(" | ") >= 2]
    rows = [row for row in rows if not row.startswith(("| Behavior |", "| --- |"))]
    assert len(rows) > 30
    tags = ("injected", "observed", "observed, **to do**")
    untagged = [row[:80] for row in rows if row.rstrip(" |").rsplit(" | ", 1)[-1] not in tags]
    assert not untagged, f"end each row with one of {tags}: {untagged}"


def test_existing_tests_pass_whether_async_or_parametrized() -> None:
    text = (
        "`tests/unit/test_admin_route_sweep.py::"
        "test_every_admin_route_is_denied_to_actor_and_auditor_keys_and_needs_a_credential`, "
        "`tests/structure/test_traceability.py::test_a_cited_test_that_does_not_exist_is_reported`, "
        "`tests/unit/test_ownership.py::test_a_missing_permission_is_403_before_any_lookup[get]`"
    )
    assert missing_citations()(text) == []
