"""Clearinghouse Batteries: management API (AllocationManager) and usage feed (UsageSource).

With ``batteries_records.py``, which reads one grant, allocation or new key, ``batteries_usage_rows.py``,
which reads one usage item, and ``batteries_escrow.py``, which reads the escrow report, the only modules
that know the Batteries wire format. Baseline: livepeer/clearinghouse-batteries ``3ce0471``, v0.0.3
and three commits (docs/references/upstream-baseline.md). Every route needs the least-privilege
management credential in ``Livepeer-Clearinghouse-Token``. It may ``grants.fund`` any grant the engine
names. It has no ``grants.*``: creating, reading and pausing a grant use the grants credential
(``LPB_BATTERIES_GRANTS_TOKEN``). Batteries' ``grant_id`` is the engine's ``tenant_id`` (D83).
"""

import asyncio
import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from livepeer_builder.adapters.batteries_escrow import read_escrow_report
from livepeer_builder.adapters.batteries_records import (
    NOTHING_HELD,
    Held,
    allowance_from_body,
    amount_of,
    grant_from_item,
    new_key,
    required,
    tenant_grant,
)
from livepeer_builder.adapters.batteries_usage_rows import (
    KeyNamedTwice,
    loads_naming_each_key_once,
    page_past_the_decoder,
    read_usage_item,
)
from livepeer_builder.contracts import (
    Allowance,
    EscrowAccount,
    GrantPage,
    GrantRecord,
    Money,
    NewAllocationKey,
    SetAsideUsage,
    TenantGrant,
    UsagePage,
    UsageRow,
)
from livepeer_builder.contracts.common import names_a_grant
from livepeer_builder.contracts.costs import storable_text
from livepeer_builder.errors import (
    CursorMismatch,
    ProviderError,
    ProviderOutcomeUnknown,
    ProviderUnavailable,
)
from livepeer_builder.utils import BODY_LIMIT, CursorTrail

TOKEN_HEADER = "Livepeer-Clearinghouse-Token"  # noqa: S105 - a header name
# A connection that was never made. Anything else on a write may be a request that already left.
_NOTHING_SENT = (httpx.ConnectError, httpx.PoolTimeout, httpx.UnsupportedProtocol)
_GRANTS = "/v1/grants"
_GRANT_ID_NOT_KEPT = (  # the words of ``services.grants.stored_id``, for such a grant of any provider's
    "the payment provider answered with a grant id the engine cannot store: more than 200 "
    "characters, or with a NUL or a lone surrogate"
)
_GRANT_ID_NOT_NAMED = (  # the words of ``services.grants.tenant_id_of``, for a grant no route can name
    "the payment provider answered with a grant id that no route of the engine can name a "
    "grant by: a tenant's id is its grant's id, and in a path it is one segment, with no slash, "
    "backslash, question mark, hash, percent sign or control character, not a dot or two dots, "
    "not empty, and with no white space around it"
)


def batteries_http_client(base_url: str, token: str, *, timeout_s: float) -> httpx.AsyncClient:
    """The HTTP client the Batteries adapters build when none is passed in (they own and close it)."""
    return httpx.AsyncClient(base_url=base_url.rstrip("/"), headers={TOKEN_HEADER: token}, timeout=timeout_s)


class BatteriesClient:
    """AllocationManager over the Batteries management HTTP API."""

    def __init__(
        self, base_url: str, token: str, client: httpx.AsyncClient | None = None, *, timeout_s: float = 30.0
    ) -> None:
        self._client = client or batteries_http_client(base_url, token, timeout_s=timeout_s)
        self._owns_client = client is None
        self._timeout_s = timeout_s

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def create_key_for_grant(
        self, grant_id: str, name: str, amount: Money, idempotency_key: str
    ) -> NewAllocationKey:
        """Atomic: creates a funded allocation and its key in one call (needs allocations.create/fund)."""
        body = await self._request(
            "POST",
            "/v1/api-keys",
            json={"grant_id": grant_id, "name": name, **_amount_fields(amount)},
            idempotency_key=idempotency_key,
        )
        return new_key(body)

    async def create_key(self, allocation_id: str, name: str, idempotency_key: str) -> NewAllocationKey:
        body = await self._request(
            "POST",
            "/v1/api-keys",
            json={"allocation_id": allocation_id, "name": name},
            idempotency_key=idempotency_key,
        )
        return new_key(body)

    async def top_up_allocation(self, allocation_id: str, amount: Money, idempotency_key: str) -> None:
        await self._request(
            "POST",
            f"/v1/allocations/{segment(allocation_id)}/fund",
            json=_amount_fields(amount),
            idempotency_key=idempotency_key,
        )

    async def top_up_grant(self, grant_id: str, amount: Money, idempotency_key: str) -> None:
        await self._request(
            "POST",
            f"/v1/grants/{segment(grant_id)}/fund",
            json=_amount_fields(amount),
            idempotency_key=idempotency_key,
        )

    async def set_allocation_status(self, allocation_id: str, status: str) -> None:
        await self._request(
            "PATCH", f"/v1/allocations/{segment(allocation_id)}/status", json={"status": status}
        )

    async def revoke_allocation(self, allocation_id: str) -> None:
        await self._request("POST", f"/v1/allocations/{segment(allocation_id)}/revoke")  # repeat-safe

    async def revoke_key(self, api_key_id: str) -> None:
        await self._request("POST", f"/v1/api-keys/{segment(api_key_id)}/revoke")

    async def read_allocation(self, allocation_id: str) -> Allowance:
        return allowance_from_body(await self._request("GET", f"/v1/allocations/{segment(allocation_id)}"))

    async def list_grants(self) -> list[GrantRecord]:
        return [grant_from_item(item) for item in await self._pages(_GRANTS, {})]

    async def grant_page(self, cursor: str | None) -> GrantPage:
        """One page, oldest first: a resumed grant create looks for its tag page by page (D57). A grant
        whose id has a lone surrogate is on the page as the provider named it (#158): the search goes on
        past it, and the id of the grant it takes is checked there."""
        params = {"limit": "1000"} | ({"cursor": cursor} if cursor else {})  # Batteries' largest page
        items, following = list_page(await self._request("GET", _GRANTS, params=params))
        grants = tuple(grant_from_item(item, on_a_page=True) for item in items)
        return GrantPage(grants=grants, next_cursor=following or None)

    async def create_grant(
        self, name: str, amount: Money, metadata: Mapping[str, str] | None = None
    ) -> GrantRecord:
        body = {"name": name, "status": "active", "sponsor": name, **_amount_fields(amount)}
        if metadata:  # Batteries takes string fields only: the object travels as JSON text
            body["metadata"] = json.dumps(dict(metadata), sort_keys=True)
        grant_id = required(await self._request("POST", _GRANTS, json=body), "id")
        # The grant exists by now, so what follows is an unknown outcome, never a refusal that frees the
        # reference. A grant whose id the engine cannot keep is no tenant, read back or not, and is not
        # read back (#158): the read would name it in a path, and the provider's error for that read,
        # which the error below carries to the caller, can repeat it.
        if not storable_text(grant_id):
            raise ProviderError(200, _GRANT_ID_NOT_KEPT)
        if not names_a_grant(grant_id):  # no tenant either: no route names it, so it is not quoted
            raise ProviderError(200, _GRANT_ID_NOT_NAMED)
        # Batteries answers the create with the id only; the record is the grant as it stored it.
        try:
            return grant_from_item(await self._request("GET", f"/v1/grants/{segment(grant_id)}"))
        except (ProviderError, ProviderUnavailable) as exc:
            # The grant exists. A lost read is not "nothing was sent": a new reference would create another.
            raise ProviderOutcomeUnknown(f"grant {grant_id} created but not read back: {exc}") from exc

    async def read_grant(self, grant_id: str) -> TenantGrant:
        """The grant, with what is left of it to allot (``tenant_grant``): two reads, the grant first."""
        grant = await self._request("GET", f"/v1/grants/{segment(grant_id)}")
        return tenant_grant(grant, (await self._allotted(grant_id)).get(grant_id, NOTHING_HELD))

    async def grant_balances(self) -> list[TenantGrant]:
        """Every grant with its unallocated balance, oldest first."""
        grants = await self._pages(_GRANTS, {})
        allotted = await self._allotted(None)
        return [tenant_grant(grant, allotted.get(required(grant, "id"), NOTHING_HELD)) for grant in grants]

    async def set_grant_status(self, grant_id: str, status: str) -> None:
        await self._request("PATCH", f"/v1/grants/{segment(grant_id)}/status", json={"status": status})

    async def escrow_accounts(self) -> tuple[EscrowAccount, ...]:
        """The wallet's deposit and reserve (``EscrowSource``, #167): Batteries' escrow report, which
        needs ``escrow.read``. A credential without it (403) is told so: the grants credential had no
        use for that permission before. A token Batteries does not know (401) is not: no permission
        mends it, and its failure passes through as it is."""
        try:
            response = await self._send("GET", "/v1/escrow/report")
        except ProviderError as exc:
            if exc.status_code != 403:
                raise
            needed = f"{exc.message}: the grants credential needs the permission escrow.read"
            raise ProviderError(exc.status_code, needed) from exc
        return read_escrow_report(json_value(response))

    async def _allotted(self, grant_id: str | None) -> dict[str, Held]:
        """What the allocations of each grant hold, what they have spent and what they still hold
        unspent, by grant; of one grant when it is named. One read of the allocations gives all three
        (#166, #167). The third is summed allocation by allocation and is never below zero for one: an
        allocation that spent more than it holds takes nothing off another's."""
        held: dict[str, Held] = {}
        for item in await self._pages("/v1/allocations", {"grant_id": grant_id} if grant_id else {}):
            grant = required(item, "grant_id")
            allocated, spent = amount_of(item, "allocated"), amount_of(item, "spent")
            allotted, used, unspent = held.get(grant, NOTHING_HELD)
            unspent += max(allocated - spent, Decimal(0))
            held[grant] = (allotted + allocated, used + spent, unspent)
        return held

    async def _pages(self, path: str, filters: dict[str, str]) -> list[dict[str, Any]]:
        """Every item of a list. A page that names a cursor the list was already at (the one it was asked
        with, or an earlier one: A, B, A) is an answer the engine cannot read: the list would never end."""
        items: list[dict[str, Any]] = []
        cursor, trail = "", CursorTrail(None)
        while True:
            params = {**filters, "limit": "1000"} | ({"cursor": cursor} if cursor else {})
            page, following = list_page(await self._request("GET", path, params=params))
            items += page
            if following and trail.repeats(following):
                raise ProviderError(200, "Batteries answered a list whose cursor did not advance")
            if not following:
                return items
            cursor = following

    async def _request(
        self,
        method: str,
        path: str,
        json: dict[str, str] | None = None,
        idempotency_key: str | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return json_object(await self._send(method, path, json, idempotency_key, params))

    async def _send(
        self,
        method: str,
        path: str,
        json: dict[str, str] | None = None,
        idempotency_key: str | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """The call's answer once it is no error status; what it holds is the caller's to read."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        try:
            # One deadline for the whole call: httpx times each phase separately, and the operation ledger's
            # stale window is counted in whole calls (D57).
            async with (
                asyncio.timeout(self._timeout_s),
                self._client.stream(method, path, json=json, headers=headers, params=params) as response,
            ):
                try:
                    await response.aread()
                except httpx.DecodingError as exc:  # no TransportError: it answered, as in the usage feed
                    raise ProviderError(response.status_code, f"the body did not decode: {exc}") from exc
        except TimeoutError as exc:
            # A write may already have left. A read timed out before anything was applied.
            lost = method not in ("GET", "HEAD")
            outcome = ProviderOutcomeUnknown if lost else ProviderUnavailable
            raise outcome(f"Batteries call timed out after {self._timeout_s:g} s") from exc
        except httpx.TransportError as exc:
            # Connect and pool failures never left. A dropped write (read, write, protocol) may have.
            sent = method not in ("GET", "HEAD") and not isinstance(exc, _NOTHING_SENT)
            outcome = ProviderOutcomeUnknown if sent else ProviderUnavailable
            raise outcome(f"Batteries unreachable: {exc}") from exc
        if response.status_code >= 400:
            raise ProviderError(response.status_code, error_message(response))
        return response


class BatteriesUsageSource:
    """UsageSource, and TenantUsageSource, over ``GET /v1/usage``. The cursor is opaque and bound to its
    filters."""

    def __init__(
        self,
        base_url: str,
        token: str,
        filters: dict[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> None:
        self._filters = dict(filters or {})
        self._client = client or batteries_http_client(base_url, token, timeout_s=timeout_s)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def page(self, cursor: str | None, limit: int = 1000) -> UsagePage:
        return await self._page(self._filters, cursor, limit)

    async def tenant_page(self, tenant_id: str, cursor: str | None, limit: int = 1000) -> UsagePage:
        """One tenant's rows (``TenantUsageSource``, #166): Batteries' own ``grant_id`` filter, with the
        tenant's id as the grant's (D83). Batteries keeps a row when the payment session it was charged
        to belongs to an allocation of that grant; a row with no session is in the unfiltered list only."""
        return await self._page({"grant_id": tenant_id}, cursor, limit)

    async def _page(self, filters: dict[str, str], cursor: str | None, limit: int) -> UsagePage:
        params = {**filters, "limit": str(limit)}
        if cursor:
            params["cursor"] = cursor
        try:
            async with self._client.stream("GET", "/v1/usage", params=params) as response:
                try:
                    await response.aread()
                except httpx.DecodingError as exc:  # it answered: the status says what that was (#113, C7)
                    raise ProviderError(response.status_code, f"the body did not decode: {exc}") from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailable(f"Batteries unreachable: {exc}") from exc
        message = error_message(response) if response.status_code >= 400 else ""
        # decided from all of the provider's words: the cut is for what a caller and the log see (#189 review)
        if response.status_code == 400 and "cursor" in _error_text(response):
            raise CursorMismatch(message)
        if response.status_code >= 400:
            raise ProviderError(response.status_code, message)
        unread: list[SetAsideUsage] = []
        try:
            body = json_object(response)  # which refuses a redirect (#113, C7)
        except ProviderError:
            salvaged = page_past_the_decoder(response.content) if response.is_success else None
            if salvaged is None:
                raise
            body, unread = salvaged  # without the items the decoder's own limits refuse (#158)
        items, next_cursor = list_page(body)
        read = [*unread, *(read_usage_item(item) for item in items)]
        return UsagePage(
            items=tuple(row for row in read if isinstance(row, UsageRow)),
            set_aside=tuple(row for row in read if isinstance(row, SetAsideUsage)),
            next_cursor=next_cursor,
        )


def json_object(response: httpx.Response) -> dict[str, Any]:
    """The one reader of every Batteries answer that is not an error status (#114, C21): a JSON object,
    or a ``ProviderError`` with the answer's own status. That is HTTP 502 to a caller and an unknown outcome
    to the operation ledger, never a refusal, so a reference stays held. The body is not quoted.

    Only a 2xx is an answer. A redirect is none, whatever its body: the engine follows no redirect, and a
    3xx that held a JSON object read as the call's result (Go's ``ServeMux`` answers a 301 for a path it
    would clean)."""
    body = json_value(response)
    if not isinstance(body, dict):
        raise ProviderError(response.status_code, "Batteries answered with a body that is not a JSON object")
    return body


def json_value(response: httpx.Response) -> object:
    """A 2xx answer's JSON, whatever it is, or ``None`` when the body is none: for the one report that
    is an array (``adapters/batteries_escrow.py``). A redirect is refused here, as ``json_object`` says."""
    if not response.is_success:
        raise ProviderError(response.status_code, "Batteries answered with a redirect, which is not followed")
    try:
        return loads_naming_each_key_once(response.content)
    except KeyNamedTwice:  # the decoder would keep the last, and drop what the first held (#189 review)
        raise ProviderError(
            response.status_code, "Batteries answered with a JSON object that names a key twice"
        ) from None
    except (ValueError, RecursionError):  # not JSON, not UTF-8, or nested past the decoder's depth
        return None


def list_page(body: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """A list answer's items and its cursor, ``""`` on the last page (#114, C21). ``items`` is a list of
    objects and ``next_cursor`` a string or absent; anything else is a ``ProviderError``. A malformed page
    never reads as an empty one, which would end a listing early, and one malformed item fails the page."""
    items, next_cursor = body.get("items"), body.get("next_cursor", "")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ProviderError(200, "Batteries answered a list whose items are not a list of objects")
    if not isinstance(next_cursor, str):
        raise ProviderError(200, "Batteries answered a list whose next_cursor is not a string")
    return items, next_cursor


def segment(value: str) -> str:
    """An id as one path segment, whatever its source (#113, C10): every reserved character is
    percent-encoded, and so are the ids ``.`` and ``..`` (``%2E``, ``%2E%2E``), which httpx would remove
    as a dot segment. ``...`` is no dot segment and goes out as written."""
    return "%2E" * len(value) if value in (".", "..") else quote(value, safe="")


def error_message(response: httpx.Response) -> str:
    """The provider's own words for an error status: its ``error`` text, else the body as text. At most
    ``BODY_LIMIT`` characters of either, as of a runner's or a signer's error body: the text is in the
    answer a caller reads and in the log."""
    return _error_text(response)[:BODY_LIMIT]


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except (ValueError, RecursionError):  # as in json_object; a number past the digit limit is one too
        body = None
    return (
        str(body["error"]) if isinstance(body, dict) and isinstance(body.get("error"), str) else response.text
    )


def _amount_fields(amount: Money) -> dict[str, str]:
    return {f"amount_{amount.currency.lower()}": format(amount.amount, "f")}
