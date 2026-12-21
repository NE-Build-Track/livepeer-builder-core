"""Evidence collector (ISS-36, D80): one JSON record for one row of the funded matrix, from its job ids.

It reads what the engine and the payment provider say about jobs that already ran, checks that the two
agree, and writes ``<row>.json`` with the seven outcomes. It runs no job, spends nothing and sends only
GET requests. The runbook that uses it is docs/exec-plans/completed/iss-36-funded-matrix.md.

    LPB_EVIDENCE_URL=http://127.0.0.1:8080 LPB_EVIDENCE_TOKEN=lpk_... \\
    LPB_EVIDENCE_BATTERIES_URL=http://127.0.0.1:8181 LPB_EVIDENCE_BATTERIES_TOKEN=... \\
        uv run --frozen python scripts/collect_evidence.py --row C --job <id> [--job <id>]

``LPB_EVIDENCE_TOKEN`` is an **auditor** credential of the row's tenant; any other kind is refused. The
provider's usage is read from Batteries with a token that holds ``usage.read`` alone (payment
configuration 1), or from the payment clearinghouse's own routes with an auditor key issued there:
``LPB_EVIDENCE_CLEARINGHOUSE_URL`` and ``LPB_EVIDENCE_CLEARINGHOUSE_TOKEN`` (configuration 2).

Row G's engine is embedded and serves no REST. ``LPB_EVIDENCE_DATABASE`` names its SQLite file: the
collector copies it read-only, opens the copy with the installed ``livepeer_builder`` and reads that
engine's own REST app in this process. Run it in the application's environment, so it is that release.

It writes nothing and exits 1 when a cost is still pending, a job is uncertain, reconciliation is not
balanced, the engine's fees differ from the provider's rows, or a usage row matches no session of the
listed jobs. Rows from before the first listed job are an earlier pass's, and ``--earlier`` says how many.
Exit 2 is a wrong command line or a missing variable. No token is printed or written; the tenant's id and
the manifests are replaced by labels, and no runner's address is recorded.
"""

import argparse
import asyncio
import contextlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import traceback
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx

OUT = Path("docs/references/evidence/m4-matrix")
PAGE = "1000"  # the largest usage page Batteries and the clearinghouse serve
TENANT = "<tenant>"
ROLE = {1: "both", 2: "work"}  # the engine's role in each payment configuration (D84)
# An access key, a payment key, a JWT; or a bearer, a client's secret or a password that is no variable's name
_SECRET = re.compile(
    r"lp[kg]_[A-Za-z0-9]|eyJ[\w-]+\.|Bearer\s+(?![$<{])\S|Clearinghouse-Token:\s*(?![$<{])\S"
    # ``\\`` beside a quote: the record is searched again as JSON
    r"|(?i:client_secret|client_assertion|refresh_token|access_token|password)[\\\"'\s]*[=:][\\\"'\s]*"
    r"(?![$<{\\\"'\s])\S"
)


@dataclass(frozen=True)
class Row:
    """What a row of the matrix must be, so a record cannot be filed under another row."""

    what: str
    mode: str  # the job's own mode: "immediate", "async" or "session"
    interface: str  # "REST", "MCP", "facade": stated, the job's record does not say it
    integration: str  # "service" or "embedded"
    access: str  # "key", "sign-in" (the enterprise's identity provider) or "app" (the application's own)
    configuration: int


# The seven rows Mike approved on 16 December 2026 (the exec plan): this table and that one change together.
ROWS = {
    "A": Row("chat, streamed", "immediate", "REST", "service", "key", 1),
    "B": Row("image", "immediate", "REST", "service", "sign-in", 1),
    "C": Row("image, queued", "async", "REST", "service", "key", 1),
    "D": Row("persistent session", "session", "REST", "service", "key", 1),
    "E": Row("chat", "immediate", "MCP", "service", "sign-in", 1),
    "F": Row("image, queued", "async", "MCP", "service", "key", 2),
    "G": Row("chat, streamed", "immediate", "facade", "embedded", "app", 2),
}


OFFERED = ("app", "modes", "runner_count", "ready_count", "observed_at", "stale")  # kept of an offering
INVOKED = ("operation_ref", "mode", "app", "created_at", "started_at")  # of a job
SESSION = ("state", "ending", "opened_at", "closed_at", "max_duration_s", "idle_timeout_s", "keepalive_path",
           "relay")  # fmt: skip


class Stop(Exception):
    """The collector cannot go on. Its words never hold a credential or an address."""


@dataclass(frozen=True)
class Settings:
    """Where to read, and with what. ``repr`` shows no token."""

    engine_url: str = ""
    engine_token: str = field(default="", repr=False)
    batteries_url: str = ""
    batteries_token: str = field(default="", repr=False)
    clearinghouse_url: str = ""
    clearinghouse_token: str = field(default="", repr=False)
    database: Path | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        def read(name: str) -> str:
            return env.get(f"LPB_EVIDENCE_{name}", "").strip()

        return cls(
            read("URL").rstrip("/"), read("TOKEN"),
            read("BATTERIES_URL").rstrip("/"), read("BATTERIES_TOKEN"),
            read("CLEARINGHOUSE_URL").rstrip("/"), read("CLEARINGHOUSE_TOKEN"),
            Path(read("DATABASE")) if read("DATABASE") else None,
        )  # fmt: skip

    def missing(self, row: Row) -> str | None:
        """What ``row`` needs that is not set, in words; ``None`` when nothing is."""
        if row.integration == "embedded" and self.database is None:
            return "set LPB_EVIDENCE_DATABASE to the SQLite file of the application's embedded engine"
        if row.integration == "service" and not (self.engine_url and self.engine_token):
            return "set LPB_EVIDENCE_URL and LPB_EVIDENCE_TOKEN (an auditor credential) to name the engine"
        if row.configuration == 2 and not (self.clearinghouse_url and self.clearinghouse_token):
            return "set LPB_EVIDENCE_CLEARINGHOUSE_URL and LPB_EVIDENCE_CLEARINGHOUSE_TOKEN (an auditor key)"
        if row.configuration == 1 and not (self.batteries_url and self.batteries_token):
            return "set LPB_EVIDENCE_BATTERIES_URL and LPB_EVIDENCE_BATTERIES_TOKEN (usage.read alone)"
        return None

    @property
    def tokens(self) -> tuple[str, ...]:
        return tuple(t for t in (self.engine_token, self.batteries_token, self.clearinghouse_token) if t)


@dataclass(frozen=True)
class Run:
    """One call of the collector: the row, its jobs, and what only the person running it can say."""

    row: str
    jobs: tuple[UUID, ...]
    out: Path = OUT
    catalog: Path | None = None  # GET /v1/offerings as saved before the first job
    command: Path | None = None  # the command or tool call as run, with variable names for credentials
    funding: str | None = None  # the operation_ref of the allotment or top-up that funded the row
    stated: Mapping[str, str] = field(default_factory=dict)  # pins no service reports
    earlier: int = 0  # usage rows that earlier passes left on the row's allocations


@dataclass(frozen=True)
class Reader:
    """GET and nothing else, on one service. An error names the service, the path and the answer's code:
    never the address, a header or the answer's own words."""

    name: str
    client: httpx.AsyncClient
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)

    async def get(
        self, path: str, params: Mapping[str, str] | None = None, *, also: Iterable[int] = ()
    ) -> Any:
        """The JSON answer of a 200. A status in ``also`` is an answer too: its body, or ``None`` for 404."""
        try:
            answer = await self.client.get(path, params=params, headers=self.headers, follow_redirects=False)
        except httpx.HTTPError as error:
            raise Stop(f"{self.name} did not answer GET {path} ({type(error).__name__})") from None
        try:
            body = answer.json()
        except ValueError:
            body = None
        if answer.status_code == 404 and 404 in also:
            return None
        if answer.status_code != 200 and answer.status_code not in also:
            code = body.get("code") if isinstance(body, dict) else None
            said = f" ({code})" if isinstance(code, str) else ""
            raise Stop(f"{self.name}: GET {path} answered {answer.status_code}{said}")
        if body is None:
            raise Stop(f"{self.name}: GET {path} answered with no JSON")
        return body

    async def auditor(self, variable: str) -> str:
        """The tenant of this credential, which must only read."""
        me = await self.get("/v1/me")
        if me["kind"] != "auditor":
            raise Stop(
                f"{variable} is a {me['kind']} credential: give the collector an auditor's, which only reads"
            )
        return str(me["tenant_id"])


@dataclass(frozen=True)
class ProviderRow:
    """One usage row of the payment provider, read from Batteries or from the clearinghouse's route."""

    id: str
    status: str
    manifest: str | None
    allocation: str | None
    session: str | None
    fee_eth: Decimal | None
    fee_usd: Decimal | None
    created_at: datetime


def provider_row(item: Mapping[str, Any]) -> ProviderRow:
    """Batteries states a time as ``created_at_ms`` and the clearinghouse as ``created_at`` in ISO 8601;
    Batteries states no fee as ``null``, ``""`` or ``"[error]"``."""

    def fee(name: str) -> Decimal | None:
        value = item.get(name)
        return None if value in (None, "", "[error]") else Decimal(str(value))

    try:
        stamp = item.get("created_at")
        return ProviderRow(
            id=str(item["id"]), status=str(item["status"]), manifest=item.get("manifest_id") or None,
            allocation=item.get("allocation_id") or None, session=item.get("payment_session_id") or None,
            fee_eth=fee("computed_fee_eth"), fee_usd=fee("computed_fee_usd"),
            created_at=datetime.fromisoformat(stamp)
            if isinstance(stamp, str)
            else datetime.fromtimestamp(item["created_at_ms"] / 1000, tz=UTC),
        )  # fmt: skip
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise Stop(f"a usage row of the provider cannot be read ({type(error).__name__})") from None


@dataclass
class Provider:
    """The payment provider's usage: every row of one allocation, whatever the engine matched."""

    reader: Reader
    path: str
    filters: bool  # Batteries filters by allocation; the clearinghouse's route serves the whole tenant
    # On the pages last read. The clearinghouse serves the whole tenant's rows whatever the allocation, so
    # every read counts the same ones: they are not added up.
    set_aside: int = 0

    async def rows(self, allocation_id: str) -> list[ProviderRow]:
        asked = {"limit": PAGE} | ({"allocation_id": allocation_id} if self.filters else {})
        rows: list[ProviderRow] = []
        cursor, seen, self.set_aside = "", {""}, 0
        while True:
            page = await self.reader.get(self.path, asked | ({"cursor": cursor} if cursor else {}))
            rows += [provider_row(item) for item in page["items"]]
            self.set_aside += len(page.get("set_aside") or ())
            cursor = page.get("next_cursor") or ""
            if not cursor:
                return [row for row in rows if row.allocation == allocation_id]
            if cursor in seen:
                raise Stop(f"{self.reader.name}: the usage cursor did not advance")
            seen.add(cursor)


@dataclass
class Collected:
    """What was read for one row, what is wrong with it, and what it does not show."""

    failures: list[str] = field(default_factory=list)
    limits: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)  # a manifest -> its label in this record

    def manifest(self, manifest: str | None) -> str | None:
        """A label, not a hash: manifests are 32 bits (tech debt T13), so a hash could be undone."""
        if manifest is None:
            return None
        return self.labels.setdefault(manifest, f"<manifest-{len(self.labels) + 1}>")


# -- the checks, each on answers already read ------------------------------------------------------------


def check_job(
    found: Collected, row: Row, tenant: str, job: Mapping[str, Any], cost: Mapping[str, Any]
) -> None:
    name = f"job {job['id']}"
    if job["tenant_id"] != tenant:
        found.failures.append(f"{name}: it belongs to another tenant than the credential")
    if job["mode"] != row.mode:
        found.failures.append(f"{name}: its mode is {job['mode']}, and the row's jobs are {row.mode}")
    if job["state"] in ("queued", "running"):
        found.failures.append(f"{name}: it has not ended ({job['state']}): collect once it has")
        return
    if job["state"] == "uncertain":
        found.failures.append(f"{name}: it is uncertain: stop and find out why before any other paid row")
    sessions = [(a["number"], s) for a in job["attempts"] for s in a["sessions"]]
    may_have_paid = any(s["payment_state"] != "unpaid" for _, s in sessions) or any(
        a["payment_sent"] for a in job["attempts"]
    )
    if cost["status"] == "pending" or (cost["status"] == "none" and may_have_paid):
        waiting = [
            f"attempt {number}, {found.manifest(s['manifest_id'])} ({s['match']}, {s['payment_state']})"
            for number, s in sessions
            if s["payment_state"] != "unpaid"
        ]
        found.failures.append(
            f"{name}: its cost is still {cost['status']}, waiting for the usage of "
            f"{'; '.join(waiting) or 'its payment'}. It is read again 5 and 30 minutes after its end; or "
            "have an admin call POST /v1/costs/sync, then collect again"
        )


def total(rows: Iterable[ProviderRow]) -> dict[str, Any]:
    """The applied rows' fees, as the engine adds them: one row with no USD price leaves no USD total."""
    applied = [row for row in rows if row.status == "applied"]
    usd = [row.fee_usd for row in applied]
    return {
        "fee_eth": sum((row.fee_eth or Decimal(0) for row in applied), Decimal(0)),
        "fee_usd": None if None in usd else sum((fee for fee in usd if fee is not None), Decimal(0)),
        "rows": len(applied),
    }


def engine_fees(fees: Mapping[str, Any]) -> dict[str, Any]:
    usd = fees["fee_usd"]
    return {
        "fee_eth": Decimal(str(fees["fee_eth"])),
        "fee_usd": None if usd is None else Decimal(str(usd)),
        "rows": int(fees["row_count"]),
    }


def amount(fee: Decimal | None) -> str | None:
    """A fee as text with every digit and no exponent: a session's is a few billionths of a dollar."""
    return None if fee is None else format(fee, "f")


def plain(fees: Mapping[str, Any]) -> dict[str, Any]:
    return {key: amount(value) if isinstance(value, Decimal) else value for key, value in fees.items()}


def dollars(fee: Decimal | None) -> str:
    return "no USD price" if fee is None else f"${fee:f}"


def check_usage(
    found: Collected, jobs: Sequence[Mapping[str, Any]], costs: Sequence[Mapping[str, Any]],
    provided: Mapping[str, Sequence[ProviderRow]],
) -> tuple[list[ProviderRow], list[ProviderRow]]:  # fmt: skip
    """Every provider row from the first listed job on belongs to a session of a listed job, and each
    attempt's rows add up to what the engine says it cost. Returns the matched rows, and the older rows the
    allocations hold: an earlier pass's, which the cap counts too."""
    matched: dict[str, ProviderRow] = {}
    for job, cost in zip(jobs, costs, strict=True):
        by_number = {item["attempt_number"]: engine_fees(item["fees"]) for item in cost["attempts"]}
        for attempt in job["attempts"]:
            allocation = attempt["allocation_id"]
            keys = {(s["payment_session_id"], s["manifest_id"]) for s in attempt["sessions"]}
            mine = [r for r in provided.get(allocation, ()) if r.session and (r.session, r.manifest) in keys]
            matched |= {row.id: row for row in mine}
            theirs, ours = total(mine), by_number.get(attempt["number"], total(()))
            if cost["status"] != "pending" and theirs != ours:
                found.failures.append(
                    f"job {job['id']}, attempt {attempt['number']}: the engine counts {ours['rows']} rows, "
                    f"{dollars(ours['fee_usd'])}; the provider lists {theirs['rows']}, "
                    f"{dollars(theirs['fee_usd'])}. Sync the costs and collect again"
                )
    first = min(datetime.fromisoformat(job["created_at"]) for job in jobs)
    manifests = {s["manifest_id"] for job in jobs for a in job["attempts"] for s in a["sessions"]}
    earlier: list[ProviderRow] = []
    for row in (row for rows in provided.values() for row in rows if row.id not in matched):
        if row.created_at < first and row.manifest not in manifests:
            earlier.append(row)
            continue
        found.failures.append(
            f"usage row {row.id} ({dollars(row.fee_usd)}, {row.created_at:%Y-%m-%d %H:%M:%S} UTC) has no "
            "matching session in the listed jobs: a paid job of this allocation is missing from --job, or "
            "the charge is nobody's"
        )
    return sorted(matched.values(), key=lambda row: (row.created_at, row.id)), earlier


def check_reconciliation(found: Collected, answer: Mapping[str, Any]) -> dict[str, Any]:
    by_class = {name: engine_fees(fees) for name, fees in answer["by_class"].items()}
    unattributed = engine_fees(answer["unattributed"])
    # What retention removed (ISS-35): none from an engine before it, or from a store that cannot say.
    purged = None if answer.get("purged") is None else engine_fees(answer["purged"])
    spent = answer["provider_spent"]
    name = f"allocation {answer['allocation_id']}"
    if answer["balanced"] is None:
        found.failures.append(
            f"{name}: its reconciliation could not be checked: the provider did not say what is spent, or a "
            "charge has no USD price"
        )
    elif not answer["balanced"]:
        usd = [fees["fee_usd"] for fees in (*by_class.values(), unattributed, *([purged] if purged else []))]
        counted = None if None in usd else sum((fee for fee in usd if fee is not None), Decimal(0))
        found.failures.append(
            f"{name}: its reconciliation is not balanced: the provider says {spent['amount']} "
            f"{spent['currency']} is spent, the engine accounts for {dollars(counted)}. Sync the costs and "
            "collect again; if it stays, stop"
        )
    if unattributed["rows"]:
        found.failures.append(
            f"{name}: {unattributed['rows']} usage rows ({dollars(unattributed['fee_usd'])}) have no "
            "matching session in the engine's records"
        )
    return {
        "allocation_id": answer["allocation_id"],
        "balanced": answer["balanced"],
        "provider_spent": spent,
        "by_class": {key: plain(fees) for key, fees in by_class.items()},
        "unattributed": plain(unattributed),
        "purged": None if purged is None else plain(purged),
        "costs_pending_too_long": answer.get("pending_too_long_count"),
    }


# -- the outcomes ------------------------------------------------------------------------------------------


async def credential(
    found: Collected, engine: Reader, row: Row, jobs: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Outcome 1. A job's record names its actor and not the credential that sent it, so a key is the one
    the actor held then, and a sign-in is shown by the actor holding none. Each job is asked about at its own
    time: an actor can be given a key, or lose it, between two jobs of a row."""
    actor = jobs[0]["actor_id"]
    if row.access == "app":
        return {"kind": "the application's own sign-in", "actor_id": actor}
    tenant = {"tenant_id": jobs[0]["tenant_id"]}
    listed = await engine.get("/v1/keys", tenant, also=(404,)) or []  # 404: keys off
    held: dict[str, list[str]] = {}
    for job in jobs:
        at = datetime.fromisoformat(job["created_at"])
        held[job["id"]] = [
            key["key_id"]
            for key in listed
            if key["actor_id"] == actor
            and datetime.fromisoformat(key["created_at"]) <= at
            and (key["revoked_at"] is None or datetime.fromisoformat(key["revoked_at"]) > at)
        ]
    if row.access == "key":
        for job_id, keys in held.items():
            if not keys:
                found.failures.append(
                    f"actor {actor} held no engine key when job {job_id} was sent: the row needs one"
                )
            if len(keys) > 1:
                found.limits.append(
                    f"actor {actor} held {len(keys)} keys at job {job_id}: no record says which it used"
                )
        every = list(dict.fromkeys(key for keys in held.values() for key in keys))
        return {"kind": "engine actor key", "actor_id": actor, "key_ids": every}
    for job_id, keys in held.items():
        if keys:
            found.failures.append(
                f"actor {actor} holds an engine key at job {job_id}, so nothing shows that it signed in: run "
                "the row as an actor with no key"
            )
    resource = await engine.get("/.well-known/oauth-protected-resource/mcp", also=(404,)) or {}
    issuers = resource.get("authorization_servers") or [None]
    if issuers[0] is None:
        found.limits.append("the engine reports no issuer (it serves no protected-resource document)")
    return {"kind": "access token of the identity provider", "issuer": issuers[0], "subject": actor}


async def offered(engine: Reader, run: Run, apps: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    """Each app's offerings: from the catalog saved before the job when it is given, else as they are now."""
    saved: Any = []
    if run.catalog is not None:
        try:
            saved = json.loads(run.catalog.read_text())
        except (OSError, ValueError) as error:
            raise Stop(f"the catalog {run.catalog} cannot be read ({type(error).__name__})") from None
        if not isinstance(saved, list):
            raise Stop(f"the catalog {run.catalog} is not the list GET /v1/offerings answers")
    found = {app: [item for item in saved if item.get("app") == app] for app in apps}
    for app in (app for app in apps if not found[app]):
        found[app] = await engine.get("/v1/offerings", {"app": app})
    return found


def discovered(
    found: Collected, jobs: Sequence[Mapping[str, Any]], offerings: Mapping[str, list[dict[str, Any]]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Outcomes 2 and 3, one entry per app and unit: what was offered, and the rate known before the job."""
    discover, rates = [], []
    for app, items in offerings.items():
        mine = [job for job in jobs if job["app"] == app]
        first = min(datetime.fromisoformat(job["created_at"]) for job in mine)
        hosts = {orchestrator(a) or "unknown" for job in mine for a in job["attempts"]}
        if not items:
            found.failures.append(
                f"no offering for {app}: save GET /v1/offerings before the job and name it with --catalog"
            )
        for item in items:
            observed = datetime.fromisoformat(item["observed_at"])
            discover.append({key: item[key] for key in OFFERED} | {"orchestrators": sorted(hosts)})
            if item["rate_status"] != "available":
                continue  # an app's runners with no rate are one more group, beside those it can pay
            if item["stale"]:
                found.limits.append(f"the catalog's rate of {app} was stale when it was read")
            if observed > first:
                found.limits.append(
                    f"the rate of {app} was read after the job: save the catalog before it (--catalog)"
                )
            rates.append(
                {
                    "app": app, "low": item["rate_low"], "high": item["rate_high"],
                    "known_before_the_job": observed <= first, "age_s": (first - observed).total_seconds(),
                }
            )  # fmt: skip
        if items and not any(item["rate_status"] == "available" for item in items):
            found.failures.append(f"{app} is offered with no rate the engine can pay")
    return discover, rates


def orchestrator(attempt: Mapping[str, Any]) -> str | None:
    """Who was paid, as a host and never a path, which may name a session. A runner is reached through its
    orchestrator, so its own host stands for one that discovery did not name."""
    url = attempt["orchestrator_url"] or attempt["runner_url"]
    return urlsplit(url).hostname if url else None


async def results(engine: Reader, jobs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Outcome 5. The runner's and the engine's failure texts are left out: they can quote an address."""
    listed = []
    for job in jobs:
        failure, result = job["failure"], job["result"]
        entry: dict[str, Any] = {
            "job": job["id"], "state": job["state"], "completed_at": job["completed_at"],
            "result": result and {k: result[k] for k in ("storage", "content_type", "size_bytes", "sha256")},
            "failure": failure and {
                "kind": failure["kind"], "reason": failure["reason"], "category": job["category"],
                "recovery": job["recovery"], "status_code": failure["status_code"],
                "payment_sent": failure["payment_sent"],
            },
        }  # fmt: skip
        if job["mode"] == "session":
            session = await engine.get(f"/v1/sessions/{job['id']}")
            entry["session"] = {key: session[key] for key in SESSION}
        listed.append(entry)
    return listed


def attempts(found: Collected, jobs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "job": job["id"], "attempt": attempt["number"], "outcome": attempt["outcome"],
            "orchestrator": orchestrator(attempt), "allocation_id": attempt["allocation_id"],
            "payment_sent": attempt["payment_sent"],
            "sessions": [
                {
                    "manifest": found.manifest(session["manifest_id"]),
                    "payment_session_id": session["payment_session_id"],
                    "payment_state": session["payment_state"], "match": session["match"],
                }
                for session in attempt["sessions"]
            ],
        }
        for job in jobs
        for attempt in job["attempts"]
    ]  # fmt: skip


def charged(
    found: Collected, rows: Sequence[ProviderRow], costs: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Outcome 7: the provider's rows, and what the engine makes of them."""
    return {
        "usage_rows": [
            {
                "id": row.id, "status": row.status, "allocation_id": row.allocation,
                "payment_session_id": row.session, "manifest": found.manifest(row.manifest),
                "fee_eth": amount(row.fee_eth), "fee_usd": amount(row.fee_usd),
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ],
        "jobs": [
            {
                "job": cost["job_id"], "status": cost["status"],
                "fees": plain(engine_fees(cost["fees"])), "billable": plain(engine_fees(cost["billable"])),
                "attempts": [
                    {"attempt": a["attempt_number"], "class": a["cost_class"]} | plain(engine_fees(a["fees"]))
                    for a in cost["attempts"]
                ],
            }
            for cost in costs
        ],
    }  # fmt: skip


async def pins(
    found: Collected, engine: Reader, house: Reader | None, run: Run, apps: Sequence[str]
) -> dict[str, Any]:
    """What each service says it is. What only a person can say is kept apart, under ``stated``."""
    row = ROWS[run.row]
    health = await engine.get("/readyz", also=(503,))
    if health["role"] != ROLE[row.configuration]:
        found.failures.append(
            f"the engine's role is {health['role']}, and payment configuration {row.configuration} runs "
            f"{ROLE[row.configuration]}"
        )
    if health.get("cost_sync_set_aside"):
        found.limits.append(
            f"the engine has set aside {health['cost_sync_set_aside']} usage rows it cannot read"
        )
    reported: dict[str, Any] = {"engine": {"role": health["role"], "version": health["version"]}}
    if house is not None:
        theirs = await house.get("/readyz", also=(503,))
        reported["clearinghouse"] = {"role": theirs["role"], "version": theirs["version"]}
    if row.integration == "embedded":
        from importlib.metadata import version

        reported["sdk"] = version("livepeer-gateway")
    reported["runners"] = [
        {"app": app, "orchestrator": urlsplit(item["url"]).hostname, "version": item["version"]}
        for app in apps
        for item in await engine.get("/v1/runners", {"app": app})
        if item["version"]
    ]
    wanted = ["node", "batteries", "discovery"] + ([] if "sdk" in reported else ["sdk"])
    wanted += ["mcp_client"] if row.interface == "MCP" else []
    wanted += ["application"] if row.integration == "embedded" else []
    absent = [name for name in wanted if name not in run.stated]
    if absent:
        found.limits.append(f"no service reports, and nobody stated, the pins: {', '.join(absent)}")
    return {"reported": reported, "stated": dict(run.stated)}


async def collect(
    run: Run, settings: Settings, engine: Reader, provider: Provider, house: Reader | None
) -> tuple[dict[str, Any], Collected]:
    """Read everything once, then judge it. A read that fails stops; a check that fails is listed."""
    row, found = ROWS[run.row], Collected()
    tenant = await engine.auditor("LPB_EVIDENCE_TOKEN")
    if house is not None and await house.auditor("LPB_EVIDENCE_CLEARINGHOUSE_TOKEN") != tenant:
        raise Stop("LPB_EVIDENCE_CLEARINGHOUSE_TOKEN is another tenant's than the engine's credential")
    jobs = [await engine.get(f"/v1/jobs/{job}") for job in run.jobs]
    jobs.sort(key=lambda job: datetime.fromisoformat(job["created_at"]))  # however --job listed them
    costs = [await engine.get(f"/v1/jobs/{job['id']}/cost") for job in jobs]
    for job, cost in zip(jobs, costs, strict=True):
        check_job(found, row, tenant, job, cost)
    if len({job["actor_id"] for job in jobs}) > 1:
        found.failures.append("the listed jobs are more than one actor's: a row is one actor's journey")
    apps = list(dict.fromkeys(job["app"] for job in jobs))
    stated = await pins(found, engine, house, run, apps)
    who = await credential(found, engine, row, jobs)
    discover, rates = discovered(found, jobs, await offered(engine, run, apps))
    paid = [
        a["allocation_id"] for j in jobs for a in j["attempts"] if a["payment_sent"] and a["allocation_id"]
    ]
    if not any(a["cost_class"] == "delivered" for cost in costs for a in cost["attempts"]):
        found.failures.append("no job of the row was delivered and paid for, so it shows no funded journey")
    provided = {allocation: await provider.rows(allocation) for allocation in dict.fromkeys(paid)}
    rows, earlier = check_usage(found, jobs, costs, provided)
    if len(earlier) != run.earlier:  # a paid job just before the row's first would pass for an older one
        found.failures.append(
            f"the allocation has {len(earlier)} usage rows ({dollars(total(earlier)['fee_usd'])}) from "
            f"before the first listed job, and --earlier says {run.earlier}. Name a job of this row that is "
            "missing with --job, or say how many rows an earlier pass left"
        )
    if provider.set_aside:
        found.limits.append(f"the clearinghouse set aside {provider.set_aside} usage rows it cannot read")
    owner = {"tenant_id": tenant, "actor_id": jobs[0]["actor_id"]}
    reconciled = [
        check_reconciliation(
            found, await engine.get("/v1/costs/reconciliation", owner | {"allocation_id": allocation})
        )
        for allocation in provided
    ]
    allowance = await engine.get("/v1/allowance", {"actor_id": jobs[0]["actor_id"]})
    if run.funding is None:
        found.limits.append("the funding step's operation_ref was not stated (--funding)")
    if run.command is None:
        found.limits.append("the command that ran the row is not in the record (--command)")
    record = {
        "row": run.row,
        "matrix": {
            "what": row.what, "mode": row.mode, "interface": row.interface, "integration": row.integration,
            "access": row.access, "payment_configuration": row.configuration,
        },
        "collected_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "tenant": TENANT,
        "pins": stated,
        "command": None if run.command is None else read_command(run.command, settings.tokens),
        "outcomes": {
            "1_credential": who,
            "2_discover": discover,
            "3_rate": rates,
            "4_invoke": [{"job": job["id"]} | {key: job[key] for key in INVOKED} for job in jobs],
            "5_result": await results(engine, jobs),
            "6_pay": {
                "funding_ref": run.funding,
                "allowance": {name: money(allowance[name]) for name in ("granted", "spent", "available")}
                | {"status": allowance["status"]},
                "attempts": attempts(found, jobs),
            },
            "7_usage_and_charge": charged(found, rows, costs)
            | {"earlier_rows_on_the_allocation": plain(total(earlier)), "reconciliation": reconciled},
        },
        "spent_usd": amount(total(rows)["fee_usd"]),
        "limitations": found.limits,
    }  # fmt: skip
    return redacted(record, tenant), found


def money(amount: Mapping[str, Any] | None) -> str | None:
    return None if amount is None else str(amount["amount"])


def read_command(path: Path, tokens: Sequence[str]) -> str:
    try:
        text = path.read_text()
    except (OSError, ValueError) as error:
        raise Stop(f"the command file {path} cannot be read ({type(error).__name__})") from None
    if holds_a_secret(text, tokens):
        raise Stop(f"the command file {path} holds a credential: put a variable's name in its place")
    return text


def holds_a_secret(text: str, tokens: Sequence[str]) -> bool:
    return _SECRET.search(text) is not None or any(token in text for token in tokens)


def redacted(value: Any, tenant: str) -> Any:
    """The tenant's id out of every text of the record: no field holds it, but an ``operation_ref`` or the
    command may. An id too short to be a grant's is a word of its own and is left."""
    if isinstance(value, str):
        return value.replace(tenant, TENANT) if len(tenant) >= 8 else value
    if isinstance(value, dict):
        return {key: redacted(item, tenant) for key, item in value.items()}
    return [redacted(item, tenant) for item in value] if isinstance(value, list) else value


# -- row G: an engine that serves no REST -----------------------------------------------------------------


class _Auditor:
    """The one caller of the copy's REST app: a read-only actor of the application's tenant, made here
    because an embedded engine's callers are in its own process and it may have no keys at all."""

    def __init__(self, tenant: str) -> None:
        self._tenant = tenant

    async def authenticate(self, request: Any) -> Any:
        from livepeer_builder.contracts import ActorContext

        del request
        return ActorContext(actor_id="evidence-collector", tenant_id=self._tenant, credential_kind="auditor")

    def challenge(self) -> str | None:
        return None


@contextlib.asynccontextmanager
async def embedded_engine(
    database: Path, house: Reader, settings: Settings
) -> AsyncIterator[httpx.AsyncClient]:
    """The REST app of an engine built over a **copy** of the application's database, in this process.

    The engine is never started, so it recovers no job, syncs no cost, polls no runner and has no signer
    address. It is given the collector's own read-only clearinghouse key and none of the application's
    settings or secrets. The file itself is opened read-only, once, for SQLite's online backup, so the
    application keeps running."""
    from livepeer_builder import BuilderEngine, EngineSettings, EngineSupply, generate_secret_key
    from livepeer_builder.http import create_app
    from livepeer_builder.store.migrate import schema_mismatch

    tenant = await house.auditor("LPB_EVIDENCE_CLEARINGHOUSE_TOKEN")
    with tempfile.TemporaryDirectory(prefix="lpb-evidence-") as folder:
        copy = Path(folder) / "engine.db"
        try:
            with (
                contextlib.closing(
                    sqlite3.connect(f"file:{quote(str(database))}?mode=ro", uri=True)
                ) as source,
                contextlib.closing(sqlite3.connect(copy)) as target,
            ):
                source.backup(target)
        except sqlite3.Error as error:
            raise Stop(f"the database {database} cannot be read ({type(error).__name__})") from None
        engine = await BuilderEngine.create(
            EngineSettings.model_validate(
                {
                    "role": "work", "database_url": f"sqlite+aiosqlite:///{copy}", "auto_migrate": False,
                    "secret_key": generate_secret_key(), "clearinghouse_url": settings.clearinghouse_url,
                    "clearinghouse_token": settings.clearinghouse_token, "clearinghouse_tenant_id": tenant,
                }
            ),
            supply=EngineSupply(authenticators=(_Auditor(tenant),), api_keys=None),
        )  # fmt: skip
        try:
            mismatch = schema_mismatch(await revision(engine), "of the application")
            if mismatch is not None:
                raise Stop(
                    f"{mismatch.split(':')[0]}: run the collector in the application's own environment"
                )
            app = create_app(engine, manage_lifecycle=False)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://engine"
            ) as client:
                yield client
        finally:
            await engine.stop()


async def revision(engine: Any) -> str | None:
    found: str | None = await engine.schema_revision()
    return found


# -- the command -------------------------------------------------------------------------------------------


async def run(
    asked: Run, settings: Settings, *, engine: httpx.AsyncClient | None = None,
    provider: httpx.AsyncClient | None = None,
) -> int:  # fmt: skip
    """Collect and write one record; 1, and nothing written, when a check fails. The clients are the
    settings' own unless a test gives them."""
    path = asked.out / f"{asked.row}.json"
    try:
        if path.exists():
            raise Stop(
                f"{path} already exists: a record is evidence, so move it away or choose another --out"
            )
        async with contextlib.AsyncExitStack() as stack:
            record, found = await _collected(asked, settings, stack, engine, provider)
    except Stop as stopped:
        return report(asked, [str(stopped)])
    text = json.dumps(record, indent=2) + "\n"
    if holds_a_secret(text, settings.tokens):  # the last line of defence: nothing above puts one there
        found.failures.append("the record would hold a credential: it is not written")
    if found.failures:
        return report(asked, found.failures)
    asked.out.mkdir(parents=True, exist_ok=True)
    with path.open("x") as file:
        file.write(text)
    spent = record["spent_usd"]
    sys.stdout.write(
        f"row {asked.row}: wrote {path}; spent {'(no USD price)' if spent is None else '$' + spent}\n"
    )
    for limit in found.limits:
        sys.stdout.write(f"  limitation: {limit}\n")
    return 0


async def _collected(
    asked: Run, settings: Settings, stack: contextlib.AsyncExitStack[bool | None],
    engine: httpx.AsyncClient | None, provider: httpx.AsyncClient | None,
) -> tuple[dict[str, Any], Collected]:  # fmt: skip
    async def client(given: httpx.AsyncClient | None, url: str) -> httpx.AsyncClient:
        if given is not None:
            return given
        return await stack.enter_async_context(httpx.AsyncClient(base_url=url, timeout=30.0))

    row, house = ROWS[asked.row], None
    if row.configuration == 2:
        house = Reader(
            "the clearinghouse",
            await client(provider, settings.clearinghouse_url),
            {"Authorization": f"Bearer {settings.clearinghouse_token}"},
        )
        usage = Provider(house, "/v1/clearinghouse/usage", filters=False)
    else:
        batteries = await client(provider, settings.batteries_url)
        token = {"Livepeer-Clearinghouse-Token": settings.batteries_token}
        usage = Provider(Reader("Batteries", batteries, token), "/v1/usage", filters=True)
    if row.integration == "embedded" and house is not None and settings.database is not None:
        try:
            served = await stack.enter_async_context(embedded_engine(settings.database, house, settings))
        except ValueError as error:  # the settings of the copy's engine
            raise Stop(f"the embedded engine's copy cannot be opened ({type(error).__name__})") from None
        reader = Reader("the embedded engine", served)
    else:
        bearer = {"Authorization": f"Bearer {settings.engine_token}"}
        reader = Reader("the engine", await client(engine, settings.engine_url), bearer)
    try:
        return await collect(asked, settings, reader, usage, house)
    except (KeyError, TypeError, ValueError, ArithmeticError) as error:  # its words can quote the answer
        where = traceback.extract_tb(error.__traceback__)[-1].name
        raise Stop(f"an answer is not what the contract says ({type(error).__name__} in {where})") from None


def report(asked: Run, failures: Sequence[str]) -> int:
    for failure in failures:
        sys.stdout.write(f"FAIL  {failure}\n")
    sys.stdout.write(f"row {asked.row}: not collected, nothing was written\n")
    return 1


def _pin(text: str) -> tuple[str, str]:
    name, _, value = text.partition("=")
    if not name or not value:
        raise argparse.ArgumentTypeError("a pin is NAME=VALUE, such as node=7fafb26")
    if name in ("engine", "clearinghouse", "runners"):
        raise argparse.ArgumentTypeError(f"the {name} reports its own version: it cannot be typed")
    return name, value


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    parser.add_argument("--row", required=True, choices=list(ROWS))
    parser.add_argument(
        "--job", required=True, action="append", type=UUID, help="a job of the row; repeat it"
    )
    parser.add_argument("--out", type=Path, default=OUT, help=f"where <row>.json is written (default {OUT})")
    parser.add_argument("--catalog", type=Path, help="GET /v1/offerings, saved before the first job")
    parser.add_argument("--command", type=Path, help="the command as run, credentials as variable names")
    parser.add_argument("--funding", help="the operation_ref of the allotment or top-up that paid")
    parser.add_argument(
        "--earlier", type=int, default=0, help="usage rows earlier passes left on the allocation (default 0)"
    )
    parser.add_argument("--pin", action="append", type=_pin, default=[], help="NAME=VALUE no service reports")
    args = parser.parse_args(argv)
    settings = Settings.from_env(os.environ if env is None else env)
    missing = settings.missing(ROWS[args.row])
    if missing is not None:
        sys.stdout.write(f"row {args.row}: {missing}\n")
        return 2
    asked = Run(
        args.row, tuple(dict.fromkeys(args.job)), args.out, args.catalog, args.command, args.funding,
        dict(args.pin), args.earlier,
    )  # fmt: skip
    return asyncio.run(run(asked, settings))


if __name__ == "__main__":
    raise SystemExit(main())
