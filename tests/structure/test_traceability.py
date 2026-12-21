"""ISS-23: a traceability file cites checks by name (``tests/...::test_name``), so every name it cites must
exist. scripts/check_docs.py runs the check on every traceability file; these pin what it catches."""

import re
import runpy
from collections.abc import Callable
from pathlib import Path

import pytest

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


EVIDENCE = ("Behavior", "Check", "Evidence")
HEADERS = (EVIDENCE, ("Evidence", "Meaning"), ("Limit", "What follows"))  # every table the file has
TAGS = ("injected", "observed", "observed, **to do**")
_DASHES = re.compile(r":?-+:?")
M4 = SCRIPT.parents[1] / "docs" / "product-specs" / "m4-traceability.md"


def pipes(line: str) -> list[int]:
    """Where the pipes that are not escaped are. A backslash escapes the one character after it, so of two
    backslashes the second is escaped, and a pipe after them is a pipe: it is the number of backslashes
    before it that says, not whether there is one (review of #348)."""
    found: list[int] = []
    at = 0
    while at < len(line):
        if line[at] == "\\":
            at += 1  # the character after it is escaped, a pipe or another backslash
        elif line[at] == "|":
            found.append(at)
        at += 1
    return found


def cells(row: str) -> list[str]:
    """A row's cells: one pipe at each end dropped, then split at every pipe that is not escaped. An empty
    cell is kept."""
    text = row.strip()
    cuts = pipes(text)
    starts = [0, *(cut + 1 for cut in cuts)]
    parts = [text[start:end] for start, end in zip(starts, [*cuts, len(text)], strict=True)]
    if cuts and cuts[0] == 0:
        parts = parts[1:]
    if cuts and cuts[-1] == len(text) - 1 and len(parts) > 1:
        parts = parts[:-1]
    return [part.strip() for part in parts]


def _is_row(line: str) -> bool:
    """Written as every row of the file is: from a pipe in the first column to a pipe at the end."""
    end = line.rstrip()
    cuts = pipes(end)
    return len(cuts) > 1 and cuts[0] == 0 and cuts[-1] == len(end) - 1


def table_faults(text: str) -> tuple[list[str], int]:
    """Every way ``text`` is not the one shape this check reads, and how many evidence rows it read.

    The check does not read Markdown as a renderer does. Four attempts at that each left a line that ended
    or hid a table, and the rows after it went unread with no error (reviews of #106 and #348). It holds
    the file to a shape instead, and anything else is a fault, so no row can leave the check quietly:

    - a line with a pipe is a line of a table, written from a pipe in the first column to a pipe at the end;
    - a table is one of ``HEADERS``, then its delimiter, then its rows, each with the header's number of
      cells, and only a blank line ends it;
    - a row of a Behavior / Check / Evidence table ends with one of ``TAGS``.
    """
    faults: list[str] = []
    evidence_rows = 0
    table: tuple[str, ...] | None = None
    wants_delimiter = False

    def fault(number: int, what: str) -> None:
        faults.append(f"line {number}: {what}")

    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            if wants_delimiter:
                fault(number - 1, "a table's header has no delimiter row under it")
            table, wants_delimiter = None, False
        elif table is None:
            if not pipes(line):
                continue  # prose
            head = tuple(cells(line))
            table, wants_delimiter = head, True
            if not _is_row(line):
                fault(number, "a pipe outside a table: write a row from `|` in the first column to `|`")
            elif head not in HEADERS:
                fault(
                    number, f"no table of this file begins {head}: a header changed, or a row lost its table"
                )
            else:
                continue
            table, wants_delimiter = (), False  # reported once, here: its other lines are not read
        elif not table:
            continue
        elif not _is_row(line):
            fault(number, "a table ends only at a blank line, and each row runs from `|` to `|`")
        elif wants_delimiter:
            wants_delimiter = False
            if len(cells(line)) != len(table) or not all(_DASHES.fullmatch(cell) for cell in cells(line)):
                fault(number, "the line under a header is its delimiter row, one `---` for each column")
        elif len(cells(line)) != len(table):
            fault(number, f"a row of this table has {len(table)} cells, not {len(cells(line))}")
        elif table == EVIDENCE:
            evidence_rows += 1
            if cells(line)[2] not in TAGS:
                fault(number, f"an evidence row ends with one of {TAGS}, not {cells(line)[2]!r}")
    if wants_delimiter:
        fault(len(text.splitlines()), "a table's header has no delimiter row under it")
    return faults, evidence_rows


def test_every_m4_row_is_tagged_injected_or_observed() -> None:
    """ISS-35: a failure a test makes and one seen on real components are different evidence. A row that does
    not say which it is reads as the stronger."""
    faults, evidence_rows = table_faults(M4.read_text())
    assert not faults, "docs/product-specs/m4-traceability.md: " + "; ".join(faults)
    assert evidence_rows > 30


HEAD = ["| Behavior | Check | Evidence |", "| --- | --- | --- |"]
GOOD = "| Kept | `tests/unit/test_a.py::test_a` | injected |"
BAD = "| Lost | `tests/unit/test_b.py::test_b` | unknown |"


def test_a_file_of_the_shape_has_no_fault() -> None:
    text = "\n".join(
        (
            "Prose, with no pipe in it but an escaped one: a \\| b.",
            "",
            "| Evidence | Meaning |",
            "|:---|---:|",
            "| `injected` | made by a test |",
            "",
            "## A heading",
            *HEAD,
            GOOD,
            "| An escaped pipe | a \\| b | observed |",
            "| Three backslashes | a \\\\\\| b | observed |",
            "| Two backslashes end a cell \\\\| check | injected |",
            "| Seen | a run on the release | observed, **to do** |",
            "",
            "- a list, after a blank line",
        )
    )
    assert table_faults(text) == ([], 5)


SHORT = "| No evidence | `tests/unit/test_b.py::test_b` |"
FAULTS: dict[str, tuple[list[str], list[int]]] = {
    # Review of #106: a row that lacked its Evidence cell was dropped before it was read.
    "no evidence cell": ([*HEAD, GOOD, SHORT], [4]),
    "a cell too many": ([*HEAD, "| A | check | injected | extra |"], [3]),
    "an untagged row": ([*HEAD, BAD], [3]),
    # Reviews of #348: each of these ended or hid the table, and the row after it was not read.
    "an indented row": ([*HEAD, " | A | check | injected |", BAD], [3, 4]),
    "a pipe with no space": ([*HEAD, "| A | check| unknown | observed |"], [3]),
    "an empty cell after": ([*HEAD, "| A | check | injected ||"], [3]),
    "an empty cell before": ([*HEAD, "|| A | check | injected |"], [3]),
    "no outer pipes": ([*HEAD, "A | check | injected", BAD], [3, 4]),
    "a row of dashes": ([*HEAD, GOOD, "| --- | --- | --- |"], [4]),
    "a heading with no blank line": ([*HEAD, GOOD, "## Next", BAD], [4, 5]),
    "a comparison": ([*HEAD, "< 100 ms | check | observed", BAD], [3, 4]),
    "an autolink": ([*HEAD, "<https://example.com> | check | injected", BAD], [3, 4]),
    "a code span": ([*HEAD, "```retry``` | check | observed", BAD], [3, 4]),
    "a fence": ([*HEAD, GOOD, "```", BAD], [4, 5]),
    "an html block": ([*HEAD, GOOD, "<details>", BAD], [4, 5]),
    "a break of one marker": ([*HEAD, GOOD, "***", BAD], [4, 5]),
    "a break of mixed markers": ([*HEAD, GOOD, "-*_", BAD], [4, 5]),
    "a list item": ([*HEAD, GOOD, "1. retry | check | unknown", BAD], [4, 5]),
    "a header again": ([*HEAD, GOOD, HEAD[0], HEAD[1], BAD], [4, 5, 6]),
    "a header twice": ([HEAD[0], *HEAD, BAD], [2, 3, 4]),
    "a header in another case": (["| behavior | check | evidence |", HEAD[1], BAD], [1]),
    "a header in bold": (["| **Behavior** | Check | Evidence |", HEAD[1], BAD], [1]),
    "a header with a column more": (["| Behavior | Check | Evidence | Notes |", "|---|---|---|---|"], [1]),
    "a quoted table": ([f"> {line}" for line in (*HEAD, BAD)], [1]),
    "a table in a list": (["- item", "", *(f"  {line}" for line in (*HEAD, BAD))], [3]),
    "a row with no table": (["Prose.", "", BAD], [3]),
    # A backslash escapes one character, so of two the second is escaped and the pipe after them is not.
    "a pipe after two backslashes": ([*HEAD, "| A | check \\\\| unknown | observed |"], [3]),
    "a last pipe after one backslash": ([*HEAD, "| A | check | injected \\|"], [3]),
    "prose with a pipe after two backslashes": (["Prose \\\\| more."], [1]),
    "a header with no delimiter": ([HEAD[0], BAD], [2]),
    "a short delimiter": ([HEAD[0], "| --- | --- |", GOOD], [2]),
    "a header alone": ([HEAD[0]], [1]),
    "a header then a blank line": ([HEAD[0], "", "Prose."], [1]),
}


@pytest.mark.parametrize(("lines", "at"), FAULTS.values(), ids=FAULTS.keys())
def test_a_line_that_is_not_of_the_shape_is_a_fault(lines: list[str], at: list[int]) -> None:
    """No line leaves the check quietly: one that is not of the shape is reported by its number, and so is
    each line after it in the same table. A table that does not begin as one of the file's is reported once,
    at its first line."""
    faults, _ = table_faults("\n".join(lines))
    assert [int(fault.split(":")[0].removeprefix("line ")) for fault in faults] == at, faults


def test_existing_tests_pass_whether_async_or_parametrized() -> None:
    text = (
        "`tests/unit/test_admin_route_sweep.py::"
        "test_every_admin_route_is_denied_to_actor_and_auditor_keys_and_needs_a_credential`, "
        "`tests/structure/test_traceability.py::test_a_cited_test_that_does_not_exist_is_reported`, "
        "`tests/unit/test_ownership.py::test_a_missing_permission_is_403_before_any_lookup[get]`"
    )
    assert missing_citations()(text) == []
