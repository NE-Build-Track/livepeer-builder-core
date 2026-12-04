"""Providers layer: the extension protocols. Integrators swap an implementation here, never core source.

Imports only ``contracts`` and ``errors``. See ARCHITECTURE.md#providers. The store's protocols are in
``persistence`` and ``conditional_writes``, and what only the clearinghouse half needs in
``clearinghouse``; every one is re-exported here, and this is where they are
imported from.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from livepeer_builder.contracts import (
    ActorContext,
    Allowance,
    AuthRequest,
    CallTimings,
    EventPage,
    GrantPage,
    GrantRecord,
    JobRequest,
    Money,
    NewAllocationKey,
    Operation,
    PaymentKey,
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
from livepeer_builder.protocols.persistence import ActorRepo as ActorRepo
from livepeer_builder.protocols.persistence import AllocationCostSnapshot as AllocationCostSnapshot
from livepeer_builder.protocols.persistence import CostRepo as CostRepo
from livepeer_builder.protocols.persistence import CostSnapshot as CostSnapshot
from livepeer_builder.protocols.persistence import EngineStore as EngineStore
from livepeer_builder.protocols.persistence import JobRepo as JobRepo
from livepeer_builder.protocols.persistence import KeyRepo as KeyRepo
from livepeer_builder.protocols.persistence import OperationRepo as OperationRepo
from livepeer_builder.protocols.persistence import SecretRepo as SecretRepo
from livepeer_builder.protocols.persistence import SessionRepo as SessionRepo
from livepeer_builder.protocols.persistence import StoreMaintenance as StoreMaintenance
from livepeer_builder.protocols.persistence import UsageSetAsideRepo as UsageSetAsideRepo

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


OnSigned = Callable[[str], Awaitable[None]]
"""Called with each signed session's ``manifest_id`` (``""`` when the challenge has none)."""


class RunnerTransport(Protocol):
    """One runner call. Raises RunnerCallError, carrying ``payment_sent`` and ``manifest_ids``.

    A paying transport awaits ``on_signed(manifest_id)`` for each session the signer signs, before the
    paid request goes out (D42): the engine stores that evidence there, so a cancel or a crash during
    the paid request keeps the charge attributed to its job. The engine's recorder also has
    ``remember(manifest_id)``, which a transport awaits before asking the signer and signs nothing if it
    raises, and ``refused(manifest_id)`` for a refusal (D54; ``adapters/runner_call.py``).

    A transport may also have ``pays: bool``, false when a credential never pays a runner (no signer). The
    engine then keeps the selection policy's order on every job; a transport without it is taken to pay.
    """

    async def call(
        self, runner: Runner, request: JobRequest, credential: str | None, on_signed: OnSigned | None = None
    ) -> RunnerReply: ...


class RunnerStream(Protocol):
    """A runner's response as it arrives (docs/contracts/engine.md#streaming).

    ``payment_sent`` and ``manifest_ids`` are known once ``open`` returned, because the signer pays the
    402 challenge before any byte flows. Iteration raises RunnerCallError when the runner fails
    mid-stream. ``aclose`` releases the connection and stops any ongoing funding.
    """

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> tuple[tuple[str, str], ...]: ...

    @property
    def content_type(self) -> str: ...

    @property
    def manifest_ids(self) -> tuple[str, ...]: ...

    @property
    def payment_sent(self) -> bool: ...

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


# How a reservation's funding ended (ISS-27, D70 point 8): the orchestrator released the session (a renewal
# answered 404), or a renewal was refused for good (any other 4xx but 408 and 429).
FundingEnd = Literal["released", "funding_stopped"]


class Reservation(Protocol):
    """One paid reservation of a persistent runner, held by the engine (ISS-27). Its addresses never
    leave the engine (D9, P2): ``control_url`` goes only to the SecretStore, for a stop after a restart."""

    session_id: str
    app_url: str
    control_url: str
    manifest_ids: tuple[str, ...]  # one per signed session, in signing order (D54)
    payment_sent: bool
    timings: CallTimings

    async def ended(self) -> FundingEnd | None:
        """Wait for the funding to end and say how: ``None`` for an unfunded runner or the engine's stop."""
        ...

    keepalive: str | None  # the keepalive path the runner declares, or None (ISS-27)

    async def kept_alive(self, path: str, in_flight: Callable[[], bool]) -> None:
        """Keep the session alive through its proxy with ``GET {app_url}{path}`` every 10 s while
        ``in_flight()`` is false, and 2 s after a probe that failed to send or that a 5xx answered, so two
        misses still leave a third inside the node's 30 s. Return once livepeer/node answers 404 ``session
        not found``, or ``proxy not found`` for a released generated proxy (adapters/session_keepalive)."""
        ...

    async def stop(self) -> None:
        """End the funding and tell the orchestrator, once. Never raises."""
        ...

    async def forward(self, request: ProxiedRequest) -> "ProxiedReply":
        """``request`` to the app at ``app_url``, no redirect followed. An app that cannot be reached is
        ``SessionAppUnavailable``; once the reservation is stopped, a reply still streaming ends."""
        ...


class ProxiedReply(Protocol):
    """A session app's answer, streamed: its status, its headers as ``from_app`` passes them, its body."""

    status_code: int
    headers: tuple[tuple[str, str], ...]

    def chunks(self) -> AsyncIterator[bytes]:
        """The body as it arrives; it ends early, without an error, when the session ends under it."""
        ...

    async def aclose(self) -> None: ...


class SessionAddresses(Protocol):
    """Where the engine keeps a session's stop address (ISS-27, P2), never on a record, for a stop after
    a restart. The default keeps it in the engine's SecretStore under the session's own name. The work
    half names this, and not the SecretStore, which holds payment keys (D84)."""

    async def keep(self, session_id: UUID, address: str) -> SecretRef: ...

    async def read(self, ref: SecretRef) -> str: ...

    async def forget(self, ref: SecretRef) -> None: ...


@runtime_checkable
class ReservationTransport(Protocol):
    """A transport that also reserves persistent runners (ISS-27), as ``StreamingRunnerTransport`` also
    streams: the engine opens no session without one. ``reserve`` is the paid call to the runner's
    reserve route (D53, D54, D52's refusals), and the payment loop it starts keeps the reservation
    funded until it is stopped or released. A paid answer the engine cannot use raises
    ``RunnerCallError`` with the payment evidence, after stopping what it reserved."""

    async def reserve(
        self,
        runner: Runner,
        credential: str | None,
        on_signed: OnSigned | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> Reservation: ...

    async def stop_reserved(self, control_url: str) -> None:
        """Tell the orchestrator to stop a session the engine holds no reservation for any more: one a
        restart found, by the stop address kept in the SecretStore. Never raises."""
        ...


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
    """Versioned events after a cursor (M3). An expired cursor raises an error mapped to 410."""

    async def after(self, actor: ActorContext, cursor: int, limit: int = 500) -> EventPage: ...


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

    async def forward(self, actor: ActorContext, session_id: UUID, request: ProxiedRequest) -> "ProxiedReply":
        """One request to an open session's app, its answer streamed back. The traffic restarts the idle
        timer, and a session that is not open is ``NotFound``."""
        ...
