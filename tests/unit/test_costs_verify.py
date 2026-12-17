"""ISS-35: ``lpb costs verify``, run in-process against a provider on the loopback. Exit 0 when the costs
rebuild, 1 when something differs, 2 when the check could not be made, so that a script never reads a
provider that is away as a difference. What it compares is in ``tests/store/test_replay.py``.
"""

import asyncio
import json
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import delete, update

from livepeer_builder import cli
from livepeer_builder.contracts import SyncCheckpoint
from livepeer_builder.store import SqlStore
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock
from tests.store.books import Books, Ledger
from tests.unit.test_payments_check import SECRETS, Answer, Recorder, clearinghouse, self_hosted
from tests.unit.test_payments_check import server as server  # a fixture
from tests.unit.test_usage_set_aside import item

BATTERIES_ITEM = item("u1", manifest_id="m1", payment_session_id="s1", allocation_id="alloc")


async def synced(books: Books) -> None:
    """A delivered job and its charge, and a row that was set aside, as a sync of the provider stored them."""
    await books.job("s1")
    books.ledger.charge("u1", "m1", "s1", "0.5", books.clock.now(), usd="0.25")
    await books.sync()


def seed(database: Path, steps: Callable[[Books], Coroutine[Any, Any, None]] = synced) -> None:
    async def work() -> None:
        store = await SqlStore.connect(f"sqlite+aiosqlite:///{database}")
        try:
            await steps(Books(store, FixedClock(), Ledger()))
        finally:
            await store.close()

    asyncio.run(work())


def verify(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], dict[str, Any]]:
    code = cli.main(["costs", "verify"])
    said = capsys.readouterr()
    assert not any(secret in said.out + said.err for secret in SECRETS)
    return code, json.loads(said.out or "{}"), json.loads(said.err or "{}")


@pytest.fixture
def batteries(
    server: tuple[str, Recorder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Recorder]:
    url, recorder = server
    database = tmp_path / "engine.db"
    self_hosted(monkeypatch, url, recorder, LPB_DATABASE_URL=f"sqlite+aiosqlite:///{database}")
    recorder.answers["/v1/usage"] = (200, {"items": [BATTERIES_ITEM], "next_cursor": ""})
    return database, recorder


def test_costs_that_rebuild_exit_0_and_the_provider_is_only_read(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    database, recorder = batteries
    seed(database)
    before = database.read_bytes()
    code, report, _ = verify(capsys)
    assert (code, report["ok"], report["differences"]) == (0, True, [])
    assert (report["jobs"], report["usage_rows"], report["rows_not_synced"]) == (1, 1, 0)
    assert recorder.methods == {"GET"}
    assert {target.split("?")[0] for target in recorder.targets} == {"/v1/usage"}
    assert database.read_bytes() == before


def test_a_difference_is_printed_and_exits_1(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    database, recorder = batteries
    seed(database)
    other = BATTERIES_ITEM | {"computed_fee_eth": "0.75"}
    recorder.answers["/v1/usage"] = (200, {"items": [other], "next_cursor": ""})
    code, report, _ = verify(capsys)
    assert (code, report["ok"]) == (1, False)
    assert {(found["kind"], found["stored"]["fees"]["fee_eth"], found["rebuilt"]["fees"]["fee_eth"])
            for found in report["differences"] if found["kind"] == "job_cost"} == {("job_cost", "0.5", "0.75")}  # fmt: skip


def rows_of(*row_ids: str) -> list[dict[str, Any]]:
    return [
        item(row_id, manifest_id="m1", payment_session_id="s1", allocation_id="alloc") for row_id in row_ids
    ]


async def synced_on_two_pages(books: Books) -> None:
    """Three rows on two pages of two: the cursor stays at the second page, which the next sync reads again."""
    await books.job("s1")
    for row_id in ("u1", "u2", "u3"):
        books.ledger.charge(row_id, "m1", "s1", "0.5", books.clock.now(), usd="0.25", allocation="alloc")
    await books.sync()


async def purged_by_an_earlier_release(books: Books) -> None:
    """That release deleted the job and its rows and kept no record of either."""
    await synced_on_two_pages(books)
    async with books.store.engine.begin() as conn:
        for table in (t.payment_sessions, t.cost_projections, t.attempts, t.jobs, t.usage_rows):
            await conn.execute(delete(table))


def paged(recorder: Recorder, items: list[dict[str, Any]], *, cursors: str = "c") -> None:
    """Batteries pages ``items`` two at a time, as ``Ledger`` does: ``c2`` starts at the third. With other
    ``cursors`` it hands out cursors of another form, and refuses the ones it handed out before."""

    def answer(method: str, target: str, headers: dict[str, str]) -> Answer:
        recorder.seen.append((method, target, headers))
        cursor = parse_qs(urlsplit(target).query).get("cursor", [f"{cursors}0"])[0]
        if not cursor.startswith(cursors):
            return 400, {"error": "invalid cursor"}
        start = int(cursor[len(cursors) :])
        following = f"{cursors}{start + 2}" if start + 2 < len(items) else ""
        return 200, {"items": items[start : start + 2], "next_cursor": following}

    recorder.answer = answer  # type: ignore[method-assign]


def test_rows_the_cursor_passed_and_the_engine_no_longer_holds_exit_1(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing newer was synced since, and no sync reads the first page again: a difference."""
    database, recorder = batteries
    seed(database, purged_by_an_earlier_release)
    paged(recorder, rows_of("u1", "u2", "u3"))
    code, report, _ = verify(capsys)
    assert (code, report["ok"], report["rows_not_synced"]) == (1, False, 1)
    [found] = report["differences"]
    assert (found["kind"], found["stored"]["fee_eth"], found["rebuilt"]["fee_eth"]) == (
        "allocation",
        "0.5",
        "1.5",
    )
    assert recorder.methods == {"GET"}


def test_an_engine_behind_its_provider_exits_0(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    database, recorder = batteries
    seed(database, synced_on_two_pages)
    paged(recorder, rows_of("u1", "u2", "u3", "u4", "u5"))
    code, report, _ = verify(capsys)
    assert (code, report["ok"], report["rows_not_synced"], report["usage_rows"]) == (0, True, 2, 5)
    assert recorder.methods == {"GET"}


def test_a_cursor_the_provider_refuses_is_read_from_the_start_and_exits_0(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    """The engine's next sync would start over and take up every row it lacks, so those are no difference."""
    database, recorder = batteries
    seed(database, purged_by_an_earlier_release)
    before = database.read_bytes()
    paged(recorder, rows_of("u1", "u2", "u3"), cursors="v2-")
    code, report, _ = verify(capsys)
    assert (code, report["ok"], report["rows_not_synced"]) == (0, True, 3)
    assert any("cursor=c2" in target for target in recorder.targets)  # asked, and refused
    assert recorder.methods == {"GET"}
    assert database.read_bytes() == before


def test_a_set_aside_row_is_named_with_its_content_and_exits_0(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    database, recorder = batteries
    seed(database)
    odd = item("odd", status="mystery")
    recorder.answers["/v1/usage"] = (200, {"items": [BATTERIES_ITEM, odd], "next_cursor": ""})
    code, report, _ = verify(capsys)
    assert code == 0
    [named] = report["set_aside"]
    assert (named["id"], named["reason"], json.loads(named["content"])) == ("odd", "unknown_status", odd)


def test_an_engine_that_uses_a_clearinghouse_verifies_against_its_usage_route(
    server: tuple[str, Recorder],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url, recorder = server
    database = tmp_path / "engine.db"
    clearinghouse(monkeypatch, url, recorder, LPB_DATABASE_URL=f"sqlite+aiosqlite:///{database}")
    served = Ledger()
    row = served.charge("u1", "m1", "s1", "0.5", FixedClock().now(), usd="0.25")
    page = {"items": [row.model_dump(mode="json")], "set_aside": [], "next_cursor": ""}
    recorder.answers["/v1/clearinghouse/usage"] = (200, page)
    seed(database)
    code, report, _ = verify(capsys)
    assert (code, report["ok"], report["usage_rows"]) == (0, True, 1)
    assert recorder.methods == {"GET"}


def test_a_check_that_could_not_be_made_exits_2(
    batteries: tuple[Path, Recorder], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database, recorder = batteries
    code, _, error = verify(capsys)  # no database
    assert (code, error["type"]) == (2, "InvalidRequest") and not database.exists()
    seed(database)
    recorder.answers["/v1/usage"] = (503, {"error": "away"})  # the provider is away
    code, report, error = verify(capsys)
    assert (code, report) == (2, {}) and error["type"].startswith("Provider")
    monkeypatch.delenv("LPB_BATTERIES_URL")
    monkeypatch.delenv("LPB_BATTERIES_TOKEN")
    monkeypatch.delenv("LPB_BATTERIES_GRANTS_TOKEN")
    code, _, error = verify(capsys)  # no ledger to verify against
    assert (code, error["type"]) == (2, "ProviderUnavailable")
    monkeypatch.setenv("LPB_ROLE", "nothing of the kind")
    code, _, error = verify(capsys)
    assert (code, error["type"]) == (2, "InvalidSettings")


def test_a_clearinghouse_keeps_no_cost_to_verify(
    batteries: tuple[Path, Recorder], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LPB_ROLE", "clearinghouse")
    monkeypatch.setenv("LPB_HTTP_PRIVATE_PORT", "8790")
    code, _, error = verify(capsys)
    assert code == 2 and "runs no job" in error["error"]


def test_a_database_that_fails_part_way_exits_2_and_not_as_a_difference(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    async def damaged(books: Books) -> None:
        await synced(books)
        await books.store.apply_usage((), SyncCheckpoint(resume_cursor=None))
        async with books.store.engine.begin() as conn:
            await conn.execute(update(t.cost_projections).values(attempts=[{"not": "an attempt"}]))

    database, _ = batteries
    seed(database, damaged)
    code, report, error = verify(capsys)
    assert (code, report, error["type"]) == (2, {}, "ValidationError")
