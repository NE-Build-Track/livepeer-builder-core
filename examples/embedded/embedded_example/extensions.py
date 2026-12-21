"""Runnable enterprise extension examples (docs/design-docs/extending-the-engine.md).

Each class replaces one simple default with an enterprise-grade version through a protocol, with no
core patches. Copy these as a starting point; they are examples, not shipped implementations.
"""

import dataclasses
import hashlib
import hmac
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from livepeer_builder import (
    ActorContext,
    AuthProvenance,
    AuthRequest,
    DefaultPolicy,
    EngineParts,
    EngineSupply,
    JobRequest,
    NotAuthenticated,
    NotFound,
    Operation,
    ResourceRef,
    Runner,
    SecretRef,
)
from livepeer_builder.protocols import AccessPolicy, DiscoverySource

# -- 1. Authenticator: trust the enterprise SSO gateway, verified by HMAC ----------------------------

SECRET = b"shared-with-the-sso-proxy"  # the tests' secret: published here, so never a deployment's
DIRECTORY = {"alice": "red", "bob": "red", "carol": "blue"}


class SignedSsoHeaderAuthenticator:
    """The enterprise SSO proxy signs (user, tenant, team). Unsigned headers are never trusted."""

    # The credential, named so the session proxy never sends it on to a runner's app
    # (HeaderCredentialAuthenticator): the signature has no expiry, so whoever holds it signs in as the user.
    credential_headers = frozenset({"x-sso-user", "x-sso-tenant", "x-sso-team", "x-sso-signature"})

    def __init__(
        self,
        shared_secret: bytes,
    ) -> None:
        if not shared_secret:  # HMAC takes an empty key, and anyone could sign with it
            raise ValueError("the SSO proxy's secret is empty")
        self._secret = shared_secret

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        user = request.header("x-sso-user")
        if user is None:
            return None  # not our credential: let the next authenticator try
        tenant = request.header("x-sso-tenant") or ""
        team = request.header("x-sso-team") or ""
        expected = sign(self._secret, user, tenant, team)
        if not hmac.compare_digest(expected, request.header("x-sso-signature") or ""):
            raise NotAuthenticated("bad SSO signature")  # ours, but invalid: stop the chain (401)
        return ActorContext(
            actor_id=user,
            tenant_id=tenant,
            permissions=frozenset(
                {Operation.DISCOVER, Operation.JOBS_RUN, Operation.JOBS_READ, Operation.COSTS_READ}
            ),
            attributes={"team": team},
            auth=AuthProvenance(method="sso", issuer="corp-sso"),
        )

    def challenge(self) -> str | None:
        return 'SSO realm="corp"'


def sign(secret: bytes, user: str, tenant: str, team: str) -> str:
    """HMAC-SHA256 of the three fields, each as a netstring (``<length in bytes>:<UTF-8 bytes>,``). With a
    plain delimiter, a field holding it signed as another split of the same text: ``("a|b", "c")`` and
    ``("a", "b|c")`` had one signature."""
    signed = b"".join(b"%d:%s," % (len(data), data) for data in (f.encode() for f in (user, tenant, team)))
    return hmac.new(secret, signed, hashlib.sha256).hexdigest()


# -- 2. AccessPolicy: team-based reads, delegating everything else to the default -----------------


class TeamReadPolicy:
    """Teammates can read each other's jobs and costs. Writes and admin keep the default rules. Two actors
    are teammates only when the directory lists both in one team: an actor it does not list (every API-key
    actor) is nobody's teammate, and reads under the default rules."""

    READS = frozenset({Operation.JOBS_READ, Operation.COSTS_READ})

    def __init__(
        self,
        directory: Mapping[str, str],
        fallback: AccessPolicy | None = None,
    ) -> None:
        self._team_of = dict(directory)  # actor_id -> team, from the enterprise directory
        self._fallback = fallback or DefaultPolicy()

    def check(self, actor: ActorContext, operation: Operation, resource: ResourceRef | None = None) -> None:
        owner = resource.owner_actor_id if resource else None
        team = self._team_of.get(actor.actor_id)
        same_team = owner is not None and team is not None and self._team_of.get(owner) == team
        teammate_read = operation in self.READS and resource is not None and same_team
        if teammate_read and operation in actor.permissions and resource.tenant_id == actor.tenant_id:
            return
        self._fallback.check(actor, operation, resource)


# -- 3. SecretStore: an enterprise vault with an access audit (never logs the secret) ---------------


@dataclass
class AuditedVaultSecretStore:
    """Stands in for HashiCorp Vault or a cloud secret manager.

    Every ``put`` returns a reference no earlier ``put`` returned, for the same name too: the engine
    deletes a secret by its reference, so with one path for an actor a command that deletes its own
    copy would delete the live key (docs/contracts/payments.md#allotment). With a real vault, the
    reference names a new path or one version of the secret, never the actor's path alone."""

    vault: dict[str, str] = field(default_factory=dict)
    audit: list[tuple[str, str]] = field(default_factory=list)

    async def put(self, name: str, secret: str) -> SecretRef:
        ref = f"vault:{name}/{secrets.token_hex(8)}"
        self.vault[ref] = secret
        self.audit.append(("put", name))
        return SecretRef(ref=ref)

    async def get(self, ref: SecretRef) -> str:
        self.audit.append(("get", ref.ref))
        if ref.ref not in self.vault:
            raise NotFound("unknown secret reference")
        return self.vault[ref.ref]

    async def delete(self, ref: SecretRef) -> None:
        self.audit.append(("delete", ref.ref))
        self.vault.pop(ref.ref, None)


# -- 4. SelectionPolicy: price-aware routing ---------------------------------------------------------


class CheapestReadyFirst:
    """Cheapest advertised rate first, then most free capacity. Unpriced runners go last."""

    def order(self, candidates: Sequence[Runner], request: JobRequest) -> Sequence[Runner]:
        del request
        return sorted(candidates, key=_price_then_capacity)


def _price_then_capacity(runner: Runner) -> tuple[Decimal, int]:
    info = runner.price_info
    price = info.price if info is not None and info.price is not None else Decimal("Infinity")
    free = runner.capacity_available if runner.capacity_available is not None else 1
    return price, -free


# -- 5. DiscoverySource: only approved orchestrators (allow-list) ------------------------------------


class ApprovedOrchestratorsOnly:
    """Wraps any discovery source and drops runners on orchestrators the enterprise has not approved."""

    def __init__(
        self,
        inner: DiscoverySource,
        approved: set[str],
    ) -> None:
        self._inner = inner
        self._approved = approved

    async def fetch(self) -> tuple[Runner, ...]:
        return tuple(
            runner for runner in await self._inner.fetch() if runner.orchestrator_url in self._approved
        )


# -- wiring ------------------------------------------------------------------------------------------


# docs:start wiring
def enterprise_supply(sso_secret: bytes) -> EngineSupply:
    """Replace: parts that substitute a default outright, or that other parts depend on. ``sso_secret`` is
    the one the SSO proxy signs with: the deployment's own, with no default."""
    return EngineSupply(
        authenticators=(SignedSsoHeaderAuthenticator(sso_secret),),  # tried before the engine's API keys
        secret_store=AuditedVaultSecretStore(),  # payment keys never touch the engine database
        selection=CheapestReadyFirst(),
    )


def enterprise_decorations(parts: EngineParts) -> EngineParts:
    """Decorate: wrap the configured defaults where they are used."""
    return dataclasses.replace(
        parts,
        policy=TeamReadPolicy(DIRECTORY, fallback=parts.policy),
        discovery_source=ApprovedOrchestratorsOnly(parts.discovery_source, approved={"https://orch.example"}),
    )


# docs:end wiring
