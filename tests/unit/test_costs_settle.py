"""ISS-49: ``lpb costs open`` and ``lpb costs settle``, run in-process against a provider on the loopback. What
they decide is in ``tests/store/test_payment_answers.py``."""

import asyncio
import contextlib
import json
import sqlite3
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from livepeer_builder import cli
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import FixedClock
from tests.store.books import Books, Ledger
from tests.unit.test_payments_check import SECRETS, Recorder, clearinghouse, self_hosted
from tests.unit.test_payments_check import server as server  # a fixture
from tests.unit.test_usage_set_aside import item

FOUND = item("u1", manifest_id="m", payment_session_id="found", allocation_id="alloc")


async def three_payments(books: Books) -> None:
    """One the signer did not name, whose cost is uncertain, and two that wait for a charge."""
    await books.job("unnamed", named=None, match="unmatched")
    books.clock.advance(1)
    await books.job("aside", answered=2)
    books.ledger.charge("u0", "m", "aside", "1", books.clock.now())
    books.clock.advance(1)
    await books.job("missing")
    await books.sync()


def seeded(database: Path, steps: Callable[[Books], Coroutine[Any, Any, None]] = three_payments) -> None:
    async def work() -> None:
        store = await SqlStore.connect(f"sqlite+aiosqlite:///{database}")
        try:
            await steps(Books(store, FixedClock(), Ledger()))
        finally:
            await store.close()

    asyncio.run(work())


def unnamed_job(database: Path) -> str:
    with contextlib.closing(sqlite3.connect(database)) as conn:
        query = "SELECT job_id FROM lpb_payment_sessions WHERE payment_session_id IS NULL"
        [(job,)] = conn.execute(query).fetchall()
    return str(job)


def lpb(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, Any, Any]:
    code = cli.main(["costs", *args])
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
    recorder.answers["/v1/usage"] = (200, {"items": [FOUND], "next_cursor": ""})
    seeded(database)
    return database, recorder


WHO = ("--by", "mike", "--reason", "found in the usage list")


def test_open_lists_the_payments_and_reads_only_the_database(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    database, recorder = batteries
    before = database.read_bytes()
    code, report, _ = lpb(capsys, "open")
    assert code == 0 and report["revision"] == "0100"
    assert [(p["open_for"], p["manifest_id"], p["charges"]) for p in report["payments"]] == [
        ("charge", "m", 1),
        ("charge", "m", 0),
    ]
    assert recorder.seen == [] and database.read_bytes() == before


def test_settle_gives_a_payment_its_id_after_reading_usage(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    database, recorder = batteries
    job = unnamed_job(database)
    code, done, _ = lpb(capsys, "settle", "--job", job, "--payment-session", "found", *WHO)
    assert code == 0 and done["usage_rows_read"] == 1
    [answer] = done["answers"]
    assert (answer["answer"], answer["payment_session_id"], answer["answered_by"]) == (
        "payment_session", "found", "mike",
    )  # fmt: skip
    assert recorder.methods == {"GET"}
    code, done, error = lpb(capsys, "settle", "--job", job, "--payment-session", "found", *WHO)
    assert (code, done) == (2, {}) and "has its payment session already: found" in error["error"]


def test_settle_writes_off_one_payment_or_an_allocation_s_in_a_time_range(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str]
) -> None:
    _, report, _ = lpb(capsys, "open")
    aside = report["payments"][0]["job_id"]
    code, done, _ = lpb(capsys, "settle", "--job", aside, "--write-off", *WHO)
    assert code == 0 and [a["answer"] for a in done["answers"]] == ["written_off"]
    ranged = ("--allocation", "alloc", "--from", "2026-01-01", "--to", "2027-01-01T00:00:00+00:00")
    code, done, _ = lpb(capsys, "settle", *ranged, "--write-off", *WHO)
    assert code == 0 and len(done["answers"]) == 1  # the other one: that one waits for nothing now
    assert lpb(capsys, "open")[1]["payments"] == []


@pytest.mark.parametrize(
    ("args", "says"),
    [
        (("--job", "JOB", "--payment-session", "no-such"), "holds no charge"),
        (("--job", "JOB"), "say one of --payment-session and --write-off"),
        (("--job", "JOB", "--payment-session", "found", "--write-off"), "say one of"),
        (("--write-off",), "name one payment by its job, or an allocation"),
        (("--allocation", "alloc", "--write-off"), "within a time range that is given"),
        (("--job", "00000000-0000-0000-0000-000000000000", "--write-off"), "has no payment"),
    ],
)
def test_what_settle_refuses_exits_2_and_writes_nothing(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str], args: tuple[str, ...], says: str
) -> None:
    job = unnamed_job(batteries[0])
    code, done, error = lpb(capsys, "settle", *(job if arg == "JOB" else arg for arg in args), *WHO)
    assert (code, done) == (2, {}) and says in error["error"]
    assert [p["open_for"] for p in lpb(capsys, "open")[1]["payments"]] == ["charge", "charge"]


def test_settle_refuses_settings_it_cannot_read_and_a_database_another_release_made(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    database, _ = batteries
    job = lpb(capsys, "open")[1]["payments"][0]["job_id"]
    with contextlib.closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE lpb_alembic_version SET version_num = '0027'")
    for command in (("open",), ("settle", "--job", job, "--write-off", *WHO)):
        code, _, error = lpb(capsys, *command)
        assert code == 2 and "revision 0027, which this package (at 0100) does not know" in error["error"]
    monkeypatch.setenv("LPB_COST_SYNC_INTERVAL_S", "never")
    code, _, error = lpb(capsys, "settle", "--job", job, "--write-off", *WHO)
    assert (code, error["type"]) == (2, "InvalidSettings")


def test_open_exits_2_when_the_database_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LPB_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'none' / 'engine.db'}")
    code, _, error = lpb(capsys, "open")
    assert code == 2 and error["type"]


def test_an_engine_that_uses_a_clearinghouse_settles_against_its_usage_route(
    server: tuple[str, Recorder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    url, recorder = server
    database = tmp_path / "engine.db"
    clearinghouse(monkeypatch, url, recorder, LPB_DATABASE_URL=f"sqlite+aiosqlite:///{database}")
    row = Ledger().charge("u1", "m", "found", "0.5", FixedClock().now(), usd="0.25", allocation="alloc")
    page = {"items": [row.model_dump(mode="json")], "set_aside": [], "next_cursor": ""}
    recorder.answers["/v1/clearinghouse/usage"] = (200, page)
    seeded(database)
    job = unnamed_job(database)
    code, done, _ = lpb(capsys, "settle", "--job", job, "--payment-session", "found", *WHO)
    assert code == 0 and done["usage_rows_read"] == 1
    assert "/v1/clearinghouse/usage" in {target.split("?")[0] for target in recorder.targets}
    assert recorder.methods == {"GET"}


def test_settle_refuses_settings_that_name_no_provider_to_read(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Found in review of #318: with no provider in the operator's environment nothing was read, and a
    payment whose charge was at the provider by then was written off as missing."""
    _, recorder = batteries
    job = lpb(capsys, "open")[1]["payments"][1]["job_id"]  # it waits for a charge
    for name in ("LPB_BATTERIES_URL", "LPB_BATTERIES_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    asked = len(recorder.targets)
    code, done, error = lpb(capsys, "settle", "--job", job, "--write-off", *WHO)
    assert (code, done) == (2, {}) and "no payment provider to read usage from" in error["error"]
    assert len(recorder.targets) == asked
    assert [p["open_for"] for p in lpb(capsys, "open")[1]["payments"]] == ["charge", "charge"]


@pytest.mark.parametrize("one", [("--seq", "1"), ("--attempt", "2")])
def test_an_allocation_s_write_off_refuses_what_names_one_payment(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str], one: tuple[str, str]
) -> None:
    """Review of #318. ``--seq 1`` beside ``--allocation`` was taken and then ignored: every open payment the
    allocation made in the range was written off, and not the one that was named."""
    whole = ("--allocation", "alloc", "--from", "2000-01-01", "--to", "2100-01-01", "--write-off")
    code, done, error = lpb(capsys, "settle", *whole, *one, *WHO)
    assert (code, done) == (2, {}) and "names one payment of a job" in error["error"]
    assert [p["open_for"] for p in lpb(capsys, "open")[1]["payments"]] == ["charge", "charge"]


@pytest.mark.parametrize(
    "bound",
    [("--from", "2100-01-01"), ("--to", "2000-01-01"), ("--from", "2100-01-01", "--to", "2101-01-01")],
)
def test_a_job_s_payment_refuses_a_time_range(
    batteries: tuple[Path, Recorder], capsys: pytest.CaptureFixture[str], bound: tuple[str, ...]
) -> None:
    """Review of #318. A range beside ``--job`` was taken and ignored: a payment of a job that ended outside
    it was written off all the same. Every selector that is given is used, or the command is refused."""
    job = lpb(capsys, "open")[1]["payments"][1]["job_id"]
    for answer in (("--write-off",), ("--payment-session", "found")):
        code, done, error = lpb(capsys, "settle", "--job", job, *bound, *answer, *WHO)
        assert (code, done) == (2, {}) and "a time range goes with an allocation" in error["error"]
    assert [p["open_for"] for p in lpb(capsys, "open")[1]["payments"]] == ["charge", "charge"]
