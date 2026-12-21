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


EVIDENCE_HEADER = "| Behavior | Check | Evidence |"
TAGS = ("injected", "observed", "observed, **to do**")
_PIPE = re.compile(r"(?<!\\)\|")  # a pipe that is not escaped: every one ends a cell, spaces or not
_DASHES = re.compile(r":?-+:?")
# The block tags of CommonMark's HTML blocks of kinds 1 and 6. A line that opens or closes one ends a table;
# inline HTML, an autolink or a "<" in text does not (review of #348).
_HTML_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|dialog|dir|"
    "div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|"
    "legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|pre|script|search|section|"
    "style|summary|table|tbody|td|textarea|tfoot|th|thead|title|tr|track|ul"
)
_HTML_BLOCK = rf"<(/?({_HTML_TAGS})(\s|/?>|$)|!--|\?|![A-Za-z]|!\[CDATA\[)"
# The start of another block, which ends a table as a blank line does: a heading, a quote, a fence, a list
# item, a thematic break or an HTML block, after at most three spaces (review of #348).
_BLOCK = re.compile(
    rf" {{0,3}}(#{{1,6}}(\s|$)|>|```|~~~|[-*+](\s|$)|\d{{1,9}}[.)](\s|$)|([-*_]\s*){{3,}}$|{_HTML_BLOCK})",
    re.IGNORECASE,
)


def cells(row: str) -> list[str]:
    """A row's cells as Markdown reads them: its indentation and one pipe at each end dropped, then split on
    every pipe that is not escaped. An empty cell is kept (review of #348)."""
    text = row.strip()
    text = text.removeprefix("|")
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    return [cell.strip() for cell in _PIPE.split(text)]


def evidence_rows(text: str) -> list[str]:
    """Every data row of every Behavior / Check / Evidence table, whatever it holds. A table starts at its
    header, indented or not, and goes on until a blank line or the start of another block, as Markdown
    reads it: an indented row, or one with no outer pipes, is still the table's (review of #348). Only the
    line under the header is its delimiter: a row of dashes after it is a row, and is read as one."""
    header = cells(EVIDENCE_HEADER)
    rows: list[str] = []
    in_table = under_header = False
    for line in text.splitlines():
        if not line.strip() or _BLOCK.match(line):
            in_table = under_header = False
        elif cells(line) == header:
            in_table = under_header = True
        elif under_header and all(_DASHES.fullmatch(cell) for cell in cells(line)):
            under_header = False
        elif in_table:
            under_header = False
            rows.append(line)
    return rows


def untagged(rows: list[str]) -> list[str]:
    """The rows that do not have exactly a behavior, a check and an evidence tag."""
    return [row.strip()[:80] for row in rows if len(cut := cells(row)) != 3 or cut[2] not in TAGS]


def test_every_m4_row_is_tagged_injected_or_observed() -> None:
    """ISS-35: a failure a test makes and one seen on real components are different evidence. A row that does
    not say which it is reads as the stronger."""
    text = (SCRIPT.parents[1] / "docs" / "product-specs" / "m4-traceability.md").read_text()
    rows = evidence_rows(text)
    assert len(rows) > 30
    assert not untagged(rows), f"give each row a behavior, a check and one of {TAGS}: {untagged(rows)}"


def test_a_row_without_its_evidence_cell_or_with_a_cell_too_many_is_reported() -> None:
    """Review of #106: rows were picked by counting ``" | "``, so a row whose Evidence cell was left out, which
    has one, was dropped before it was read."""
    text = "\n".join(
        (
            "Some prose, and a table of another shape:",
            "| Evidence | Meaning |",
            "| --- | --- |",
            "| `injected` | not a behavior row |",
            "",
            EVIDENCE_HEADER,
            "| --- | --- | --- |",
            "| Kept | `tests/unit/test_a.py::test_a` | injected |",
            "| No evidence | `tests/unit/test_b.py::test_b` |",
            "| A cell too many | `tests/unit/test_c.py::test_c` | injected | extra |",
            "| Untagged | `tests/unit/test_d.py::test_d` | seen once |",
            "| Seen | a run on the release | observed, **to do** |",
            "",
            "| Not a row of the table above | x | y |",
        )
    )
    rows = evidence_rows(text)
    assert len(rows) == 5
    assert [row.split(" | ")[0] for row in untagged(rows)] == [
        "| No evidence",
        "| A cell too many",
        "| Untagged",
    ]


@pytest.mark.parametrize(
    ("rows", "reported"),
    [
        (
            [
                " | Indented | `tests/a.py::test_a` | injected |",
                "| After it | `tests/b.py::test_b` | seen once |",
            ],
            ["After it"],
        ),
        (["| Unpadded | check| unknown | observed |"], ["Unpadded"]),
        (["| Empty cell after | check | injected ||"], ["Empty cell after"]),
        (["|| Empty cell before | check | injected |"], [""]),
        (["| Escaped pipe | a \\| b | injected |"], []),
        (["Continues the table | check | injected"], []),
        (["| Kept | check | injected |", "| --- | --- | --- |"], ["---"]),
        (["| Kept | check | injected |", "| --- | --- |"], ["---"]),
        (["< 100 ms | timing check | observed", "| Retry | check | unknown |"], ["Retry"]),
        (["<https://example.com> | check | injected", "| Missing | check |"], ["Missing"]),
        (["<em>Inline</em> HTML | check | injected", "| Untagged | check | later |"], ["Untagged"]),
    ],
    ids=[
        "an indented row",
        "a pipe with no space",
        "an empty cell after",
        "an empty cell before",
        "an escaped pipe",
        "no outer pipes",
        "a row of dashes",
        "a short row of dashes",
        "a comparison",
        "an autolink",
        "inline html",
    ],
)
def test_a_row_is_read_as_markdown_reads_it(rows: list[str], reported: list[str]) -> None:
    """Review of #348. Markdown lets a row be indented, and splits a row on every pipe that is not escaped,
    whatever spaces are around it, keeping an empty cell. The table goes on until a blank line."""
    text = "\n".join(
        ("  " + EVIDENCE_HEADER, "|:---|---|---:|", *rows, "", "| Not this table's | x | y | z |")
    )
    found = evidence_rows(text)
    assert len(found) == len(rows)
    assert [cells(row)[0] for row in untagged(found)] == reported


@pytest.mark.parametrize(
    "block",
    [
        "## Next section",
        "# Next",
        "> A quote",
        "```text",
        "~~~",
        "- An item",
        "* An item",
        "1. An item",
        "2) An item",
        "***",
        "<details>",
        "</div>",
        "<pre class=x>",
        "<!-- a note -->",
        "<?xml",
        "<!DOCTYPE html>",
        "<![CDATA[",
    ],
)
def test_a_block_that_starts_on_the_next_line_ends_the_table(block: str) -> None:
    """Review of #348: Markdown ends a table at the start of another block as well as at a blank line, so
    what follows it is not read as an untagged row, nor a table of another shape after it as evidence."""
    text = "\n".join(
        (EVIDENCE_HEADER, "| --- | --- | --- |", "| Kept | check | injected |", block, "| Other | table |")
    )
    assert evidence_rows(text) == ["| Kept | check | injected |"]


def test_existing_tests_pass_whether_async_or_parametrized() -> None:
    text = (
        "`tests/unit/test_admin_route_sweep.py::"
        "test_every_admin_route_is_denied_to_actor_and_auditor_keys_and_needs_a_credential`, "
        "`tests/structure/test_traceability.py::test_a_cited_test_that_does_not_exist_is_reported`, "
        "`tests/unit/test_ownership.py::test_a_missing_permission_is_403_before_any_lookup[get]`"
    )
    assert missing_citations()(text) == []
