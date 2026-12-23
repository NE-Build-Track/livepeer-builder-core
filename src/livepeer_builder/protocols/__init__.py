"""Providers layer: the extension protocols. Integrators swap an implementation here, never core source.

Imports only ``contracts`` and ``errors``. See ARCHITECTURE.md#providers. The store's protocols are in
``persistence``, ``conditional_writes`` and ``event_log``, and what only the clearinghouse half needs in
``clearinghouse``; every one is re-exported here, and this is where they are
imported from.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from livepeer_builder.contracts import (
    ActorContext,
    Allowance,
    AuthRequest,
    EventPage,
    GrantPage,
    GrantRecord,
    JobRequest,
    Money,
    NewAllocationKey,
    Operation,
    PaymentKey,
    PaymentReport,
    ProxiedRequest,
    ResourceRef,
    Runner,
    RunnerReply,
    SecretRef,
    Session,
    SessionRequest,
    TenantGrant,
    UsagePage,
)
from livepeer_builder.protocols.clearinghouse import DiscoveryDocumentSource as DiscoveryDocumentSource
from livepeer_builder.protocols.clearinghouse import EscrowSource as EscrowSource
from livepeer_builder.protocols.clearinghouse import SignerProbe as SignerProbe
from livepeer_builder.protocols.clearinghouse import TenantUsageSource as TenantUsageSource
from livepeer_builder.protocols.conditional_writes import ActorCommandRepo as ActorCommandRepo
from livepeer_builder.protocols.conditional_writes import UsageOnceRepo as UsageOnceRepo
from livepeer_builder.protocols.event_log import EventRepo as EventRepo
from livepeer_builder.protocols.event_log import LoggedEvents as LoggedEvents
from livepeer_builder.protocols.persistence import ActorByAllocation as ActorByAllocation
from livepeer_builder.protocols.persistence import ActorRepo as ActorRepo
from livepeer_builder.protocols.persistence import AllocationCostSnapshot as AllocationCostSnapshot
from livepeer_builder.protocols.persistence import CostRepo as CostRepo
from livepeer_builder.protocols.persistence import CostSnapshot as CostSnapshot
from livepeer_builder.protocols.persistence import EngineStore as EngineStore
from livepeer_builder.protocols.persistence import JobRepo as JobRepo
from livepeer_builder.protocols.persistence import KeyRepo as KeyRepo
from livepeer_builder.protocols.persistence import OperationRepo as OperationRepo
from livepeer_builder.protocols.persistence import PendingCostReads as PendingCostReads
from livepeer_builder.protocols.persistence import PendingCostSnapshot as PendingCostSnapshot
from livepeer_builder.protocols.persistence import PurgedFeesSnapshot as PurgedFeesSnapshot
from livepeer_builder.protocols.persistence import SecretRepo as SecretRepo
from livepeer_builder.protocols.persistence import SessionRepo as SessionRepo
from livepeer_builder.protocols.persistence import StoreMaintenance as StoreMaintenance
from livepeer_builder.protocols.persistence import UsageSetAsideRepo as UsageSetAsideRepo
from livepeer_builder.protocols.sessions import AppSocket as AppSocket
from livepeer_builder.protocols.sessions import FundingEnd as FundingEnd
from livepeer_builder.protocols.sessions import ProxiedReply as ProxiedReply
from livepeer_builder.protocols.sessions import Reservation as Reservation
from livepeer_builder.protocols.sessions import ReservationTransport as ReservationTransport
from livepeer_builder.protocols.sessions import SessionAddresses as SessionAddresses
from livepeer_builder.protocols.sessions import SessionReply as SessionReply
from livepeer_builder.protocols.sessions import SessionSocket as SessionSocket

# -- time -------------------------------------------------------------------------------------------


class Clock(Protocol):
    def now(self) -> datetime: ...  # timezone-aware UTC


# -- access (docs/contracts/access.md) --------------------------------------------------------------


@runtime_checkable
class Authenticator(Protocol):
    """Turns a request into a validated actor.

    Return ``None`` for "not my credential" (the chain tries the next authenticator). Return an
    ActorContext for a valid credential. Raise NotAuthenticated for "my credential, but invalid":
    the chain stops with 401 and never falls through.
    """

    async def authenticate(self, request: AuthRequest) -> ActorContext | None: ...

    def challenge(self) -> str | None: ...  # a WWW-Authenticate value, or None


@runtime_checkable
class HeaderCredentialAuthenticator(Authenticator, Protocol):
    """An authenticator that reads its credential from headers of its own, such as a signed SSO proxy's,
    and names them. Optional: the session proxy sends none of them to a session's app, which runs on a
    runner the engine does not control (P2, review of #106). ``Authorization``, ``Cookie`` and the API-key
    headers never reach the app, so an authenticator that reads only those need not be one. One that leaves
    it out has its headers sent on, and a wrapper around one must pass its inner one's names on."""

    @property
    def credential_headers(self) -> frozenset[str]: ...  # header names, in any case


class AccessPolicy(Protocol):
    """Raises AccessDenied when ``actor`` may not perform ``operation`` on ``resource``."""

    def check(
        self, actor: ActorContext, operation: Operation, resource: ResourceRef | None = None
    ) -> None: ...


class SecretStore(Protocol):
    """Holds secrets (payment keys). Records, events and logs only ever hold the SecretRef."""

    async def put(self, name: str, secret: str) -> SecretRef:
        """Store ``secret`` and return its reference, which no earlier ``put`` of this store returned:
        for the same ``name`` too, and whether or not the earlier secret was deleted since (#158).
        ``name`` says whose secret it is (``lpg/<tenant>/<actor>``), for people and for the store; it is
        not the reference.

        The engine deletes a secret by its reference, and a record may name a reference long after its
        secret was stored. A store that returns one reference for a name (one path for an actor) is
        not supported: each ``put`` writes over the secret the actor's row names before the row moves,
        and a command that then deletes its own copy deletes the live key's secret
        (docs/contracts/payments.md#allotment)."""
        ...

    async def get(self, ref: SecretRef) -> str: ...

    async def delete(self, ref: SecretRef) -> None:
        """Delete the secret ``ref`` names. Deleting a reference that is not there succeeds: a command
        that deleted a secret and then failed deletes it again on its repeat. The engine also reads
        ``NotFound`` from here as a secret that is gone; any other error is the command's answer."""


@runtime_checkable
class WritableSecretStore(SecretStore, Protocol):
    """A store that can say whether ``put`` would work now. Optional: allotment and key rotation ask it
    before the provider is called, and a ``False`` refuses the command with nothing sent (#112, C2). A
    store that leaves it out is not asked."""

    async def writable(self) -> bool: ...


# -- discovery and execution ------------------------------------------------------------------------


class DiscoverySource(Protocol):
    async def fetch(self) -> tuple[Runner, ...]: ...


class SelectionPolicy(Protocol):
    def order(self, candidates: Sequence[Runner], request: JobRequest) -> Sequence[Runner]: ...


OnSigned = Callable[[PaymentReport], Awaitable[None]]
"""Called with each payment session the signer signed, once its first payment is signed."""


class RunnerTransport(Protocol):
    """One runner call. Raises RunnerCallError, carrying ``payment_sent`` and ``payments``.

    A paying transport awaits ``on_signed(payment)`` for each session the signer signs, before the
    paid request goes out (D42): the engine stores that evidence there, so a cancel or a crash during
    the paid request keeps the charge attributed to its job. The engine's recorder also has
    ``remember(payment)``, which a transport awaits before asking the signer and signs nothing if it
    raises, ``refused(payment)`` for a refusal (D54; ``adapters/runner_call.py``), and ``ended(payments)``,
    not a coroutine, which it calls once nothing more will be signed, however the call ended.

    Each ``PaymentReport`` names the session by the payment provider's own id, which is how its charges are
    found, and its place in the call. ``payments``, on the reply or the error, has the final count of every
    session's signings (ISS-49). A transport that leaves the id out is paid and its jobs' cost is
    ``uncertain``: the engine cannot tell which charges are theirs.

    A transport may also have ``pays: bool``, false when a credential never pays a runner (no signer). The
    engine then keeps the selection policy's order on every job; a transport without it is taken to pay.
    """

    async def call(
        self, runner: Runner, request: JobRequest, credential: str | None, on_signed: OnSigned | None = None
    ) -> RunnerReply: ...


class RunnerStream(Protocol):
    """A runner's response as it arrives (docs/contracts/engine.md#streaming).

    ``payment_sent`` is known once ``open`` returned, because the signer pays the 402 challenge before any
    byte flows. ``payments`` goes on counting renewals, and is final once ``aclose`` returned. Iteration
    raises RunnerCallError when the runner fails mid-stream. ``aclose`` releases the connection and stops
    any ongoing funding.
    """

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> tuple[tuple[str, str], ...]: ...

    @property
    def content_type(self) -> str: ...

    @property
    def payments(self) -> tuple[PaymentReport, ...]: ...

    @property
    def payment_sent(self) -> bool: ...

    @property
    def released(self) -> bool:
        """The orchestrator released the session that paid for the stream while it ran: a metered
        stream's renewal answered 404 (T17). The work may not have run to its end, whatever the runner
        then sent. It stays ``True`` after ``aclose`` once the payment loop returned ``True``, and the
        engine reads it then, after closing the stream, so a release that lands as the runner ends the
        body is kept; a loop still waiting for its next renewal at the close leaves it ``False``."""
        ...

    def __aiter__(self) -> AsyncIterator[bytes]: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class StreamingRunnerTransport(RunnerTransport, Protocol):
    """A transport that can also hand the response back unbuffered. ``jobs.streaming`` exists only with one.

    ``open`` returns once the runner answered with its status and headers. It must give up after
    ``request.first_byte_timeout_s``. A deadline during signer identity, before the runner is asked, is
    ``payment`` / ``signer_unavailable`` (nothing was signed, D58 (4)). One that fires before any
    connection exists is ``RunnerCallError("not_connected", ...)`` (D71 Q2). One after a connection
    exists is ``RunnerCallError("timeout", ...)`` with the payment evidence so far. The engine stops an
    ``open`` that runs well past that and treats it as paid (D35).
    """

    async def open(
        self, runner: Runner, request: JobRequest, credential: str | None, on_signed: OnSigned | None = None
    ) -> RunnerStream: ...


@runtime_checkable
class BoundedRunnerTransport(RunnerTransport, Protocol):
    """A transport that can also read a reply without holding all of it. Optional, as ``open`` is: the
    async worker uses it when the transport has it, and calls ``call`` when it has not (ISS-26).

    ``call_bounded`` is ``call`` for a reply nobody waits for: the same request, payment, ``on_signed``
    and errors. It reads the reply in pieces, and its ``RunnerReply`` has the ``size_bytes`` and
    ``sha256`` of all of it. ``content`` is the whole reply when that is at most ``max_bytes``, and empty
    when it is longer: the transport then never held more than ``max_bytes`` of it. ``data`` is ``None``.
    """

    async def call_bounded(
        self,
        runner: Runner,
        request: JobRequest,
        credential: str | None,
        on_signed: OnSigned | None = None,
        *,
        max_bytes: int,
    ) -> RunnerReply: ...


# -- payments (docs/contracts/payments.md) ----------------------------------------------------------


class CredentialResolver(Protocol):
    """The signer credential for this actor, resolved at call time. Raises NotProvisioned."""

    async def credential(self, actor: ActorContext) -> PaymentKey: ...


class AllocationManager(Protocol):
    """The provider's management API (Batteries). Every write that moves money takes an idempotency key."""

    async def create_key_for_grant(
        self, grant_id: str, name: str, amount: Money, idempotency_key: str
    ) -> NewAllocationKey: ...

    async def create_key(self, allocation_id: str, name: str, idempotency_key: str) -> NewAllocationKey: ...

    async def top_up_allocation(self, allocation_id: str, amount: Money, idempotency_key: str) -> None: ...

    async def top_up_grant(self, grant_id: str, amount: Money, idempotency_key: str) -> None: ...

    async def set_allocation_status(self, allocation_id: str, status: str) -> None: ...

    async def revoke_allocation(self, allocation_id: str) -> None: ...

    async def revoke_key(self, api_key_id: str) -> None: ...

    async def read_allocation(self, allocation_id: str) -> Allowance: ...

    async def list_grants(self) -> list[GrantRecord]: ...

    async def grant_page(self, cursor: str | None) -> GrantPage:
        """One page of grants, oldest first, from ``cursor`` (``None`` for the first): a resumed grant create
        records the cursor after each page, so the next resume goes on from there (D57). The engine reads
        each grant's tag, and checks the id of the one grant it takes. So a grant whose id it could not
        keep (a lone surrogate, #158) is returned on its page as it is: an error for it fails the search
        at that page, on every resume."""
        ...

    async def create_grant(
        self, name: str, amount: Money, metadata: Mapping[str, str] | None = None
    ) -> GrantRecord:
        """Create a grant carrying ``metadata``, which ``list_grants`` returns (the engine's tag, D57)."""
        ...

    async def read_grant(self, grant_id: str) -> TenantGrant: ...  # its balances, as TenantGrant says

    async def grant_balances(self) -> list[TenantGrant]: ...  # every grant, oldest first

    async def set_grant_status(self, grant_id: str, status: str) -> None: ...  # active or paused


@runtime_checkable
class AllocationsByActor(Protocol):
    """Optional for an allocation manager: the manager for one actor's allocation (#168).

    ``AllocationManager`` names an allocation by its id, as Batteries does. A payment clearinghouse's
    routes name the tenant and the actor instead, and take no allocation id. A manager that needs the
    actor has this: the engine, which knows the actor of every allocation command, calls ``for_actor``
    and sends that command to the manager it returns. The members that name a grant are called on the
    manager itself. ``ClearinghouseAllocations`` has it; ``BatteriesClient`` does not, and is called as
    before. Without it nothing changes for a supplied manager.

    ``operation_ref`` is the admin's reference of an allotment, and ``None`` for every other command.
    An allotment's idempotency key is derived from the actor and names no reference, so a manager whose
    provider keeps a ledger of its own by reference (a clearinghouse) is told the admin's."""

    def for_actor(
        self, tenant_id: str, actor_id: str, operation_ref: str | None = None
    ) -> AllocationManager: ...


@runtime_checkable
class OneKeyPerAllocation(Protocol):
    """Optional for an allocation manager: its provider keeps one key for an allocation, and hands a key
    over once (#168; Mike, 23 November 2026).

    Batteries keeps every key of an allocation live until it is revoked, and replays a key to the repeat
    of the call that minted it. The engine's rotation is written for that: it mints, revokes the old key,
    and a rotation that another one overtook revokes its own. A payment clearinghouse does neither. Its
    rotation ends the key before it in the same command, so of two rotations it ran one after the other
    only the later one's key is live, whichever the engine wrote first; and it answers the repeat of a
    finished command without the key. A manager for such a provider has this, and the rotation then
    follows the provider (``PaymentKeys``):

    - no key is revoked by its id: the provider ended it;
    - a rotation that another overtook in the engine asks ``holds_key`` about its own key. While the
      allocation takes it, the engine keeps it, over the ended key the actor holds; otherwise it is
      ended, and only its secret is dropped;
    - a rotation resumed after it stored its key reads the key back from where it is held, and does not
      ask for it again.

    ``ClearinghouseAllocations`` has it, on the manager ``for_actor`` returns; ``BatteriesClient`` does
    not, and nothing changes for it or for a supplied manager without it."""

    async def holds_key(self, allocation_id: str, api_key_id: str) -> bool:
        """Whether ``allocation_id`` is live at the provider and takes ``api_key_id`` now."""
        ...


@runtime_checkable
class ReadyBeforeCommands(Protocol):
    """Optional for an allocation manager: what it must learn of its provider before any command (#165).

    A command runs on the operation ledger inside half of ``LPB_OPERATION_STALE_S``, and that budget is
    sized for the calls the command itself makes at the provider. A manager that must first learn
    something that is the same for every command has this. ``PaymentsService`` awaits
    ``ready_for_commands`` before it begins a command's record: the call spends none of the command's
    budget, and an error it raises refuses the command with no record begun and its reference free. It
    is awaited before every command, so it answers from what it has learned once it has learned it.

    ``ClearinghouseAllocations`` has it: whose tenant admin key the engine holds, which it reads from
    the clearinghouse once in a process. ``BatteriesClient`` does not, and nothing is awaited for it or
    for a supplied manager without it. A manager is never relied on to have been asked: one whose
    command arrives unready must still be safe by itself."""

    async def ready_for_commands(self) -> None: ...


class UsageSource(Protocol):
    """Pages the provider's usage rows (Batteries ``GET /v1/usage``). Raises CursorMismatch."""

    async def page(self, cursor: str | None, limit: int = 1000) -> UsagePage: ...


class AllowanceReader(Protocol):
    """Finds the allocation that pays for an actor and reads its allowance."""

    async def allocation_for(self, tenant_id: str, actor_id: str) -> str | None: ...

    async def read_allowance(self, allocation_id: str) -> Allowance: ...


# -- reserved contracts (defined in M2, implemented later) -------------------------------------------


class EventFeed(Protocol):
    """Versioned events after a cursor (ISS-46, docs/contracts/events.md). ``epoch`` is the last page's. A
    cursor the feed cannot continue from raises ``CursorExpired`` (410)."""

    async def after(
        self, actor: ActorContext, cursor: int, limit: int = 500, epoch: str | None = None
    ) -> EventPage: ...


class SessionManager(Protocol):
    """Persistent runner sessions, proxied by the engine (M4, ISS-27). ``jobs.run`` opens, closes and uses
    a session, and ``jobs.read`` reads one (D70 point 3); another actor's is ``NotFound``."""

    async def open(self, actor: ActorContext, request: SessionRequest) -> Session: ...

    async def close(self, actor: ActorContext, session_id: UUID) -> Session: ...

    async def get(self, actor: ActorContext, session_id: UUID) -> Session: ...

    async def list_sessions(
        self, actor: ActorContext, *, limit: int = 50, cursor: str | None = None
    ) -> Sequence[Session]:
        """Newest first; ``cursor`` continues after a page's last session (ISS-29)."""
        ...

    async def forward(self, actor: ActorContext, session_id: UUID, request: ProxiedRequest) -> "SessionReply":
        """One request to an open session's app, its answer streamed back. The traffic restarts the idle
        timer, and a session that is not open, or that ends before its app answers, is ``NotFound``, as it
        is to anybody but its own actor."""
        ...

    async def connect(
        self, actor: ActorContext, session_id: UUID, request: ProxiedRequest
    ) -> "SessionSocket":
        """A WebSocket to an open session's app, at ``request``'s path and query with its headers (its
        method and body are not used). No idle ending while it is open; it closes when the session ends.
        For the session's own actor only, as ``forward`` is."""
        ...
