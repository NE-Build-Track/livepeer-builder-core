"""Access contracts: the validated actor, operations, and engine-issued keys (docs/contracts/access.md)."""

from datetime import datetime
from enum import StrEnum
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field

from livepeer_builder.contracts.common import Contract


class Operation(StrEnum):
    """Every operation the AccessPolicy can be asked about. Permission strings equal these values."""

    DISCOVER = "discover"
    JOBS_RUN = "jobs.run"
    JOBS_READ = "jobs.read"
    COSTS_READ = "costs.read"
    EVENTS_READ = "events.read"
    ADMIN_KEYS = "admin.keys"
    ADMIN_ALLOCATIONS = "admin.allocations"
    ADMIN_COSTS = "admin.costs"
    ADMIN_READ = "admin.read"  # admin reads of one tenant: keys, actors, reconciliation (D46)
    # What only a clearinghouse admin does to a tenant: onboard it, list every tenant, top up its grant,
    # pause or resume it (D83, #165). A tenant admin divides its grant and never enlarges it.
    ADMIN_TENANTS = "admin.tenants"
    ACTORS_ASSERT = "actors.assert"


DEFAULT_ACTOR_PERMISSIONS: frozenset[str] = frozenset(
    {Operation.DISCOVER, Operation.JOBS_RUN, Operation.JOBS_READ, Operation.COSTS_READ}
)

# Scopes an ordinary token carries: an admin scope must be none of these, or every user is an admin (D47).
RESERVED_SCOPES = frozenset(
    {"openid", "profile", "email", "address", "phone", "offline_access"}
    | {operation.value for operation in Operation}
)


def reserved_scope(scope: str, prefix: str) -> bool:
    """A scope ordinary tokens carry, as written or once the scope prefix is removed (#50 review):
    with LPB_JWT_SCOPE_PREFIX=api:, api:jobs.run is the jobs.run every builder holds. The settings
    refuse one as an admin scope (``config.py``)."""
    return scope in RESERVED_SCOPES or (bool(prefix) and scope.removeprefix(prefix) in RESERVED_SCOPES)


# clearinghouse_admin: an admin of every tenant. tenant_admin: an admin of one tenant, its own (D83, #165).
# auditor: a read-only admin of one tenant (D46)
CredentialKind = Literal["actor", "clearinghouse_admin", "tenant_admin", "auditor", "service"]


class AuthProvenance(Contract):
    """How the actor was established. Audit only: never a secret."""

    method: str  # "api_key", "jwt", "in_process", ...
    issuer: str | None = None
    credential_id: str | None = None


class ActorContext(Contract):
    """The only identity the core sees. Built by an Authenticator, or in-process by an importing app."""

    actor_id: str = Field(min_length=1)
    tenant_id: str = Field(default="default", min_length=1)
    permissions: frozenset[str] = frozenset()
    credential_kind: CredentialKind = "actor"
    attributes: dict[str, str] = Field(default_factory=dict)  # copied onto records; never secrets
    auth: AuthProvenance | None = None
    # The name the identity provider gives this person (LPB_JWT_NAME_CLAIM, D48), for the operator's actor
    # list only: never copied onto records, never an identity (the actor is actor_id).
    display_name: str | None = None


class AuthRequest(Contract):
    """What an Authenticator sees: the whole request, so any scheme fits without core changes."""

    method: str
    path: str  # whole, as the server gives it: a prefix the app is mounted under included
    headers: dict[str, str]  # lower-cased names
    client_address: str | None = None
    # Which of the engine's endpoints the engine routed the request to. An authenticator that treats them
    # apart (the JWT one's audiences, Q2) reads this, never the path: a path only looks like a route's
    # (``/mcp%0A`` is routed to ``/mcp``), and a mount adds a prefix (#237 review).
    endpoint: Literal["rest", "mcp"] = "rest"

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class Me(Contract):
    """Who is asking (ISS-29, D72 point 4; ``GET /v1/me``): the actor a credential stands for, its tenant,
    the kind of credential and what it may do. Never the credential itself."""

    actor_id: str
    tenant_id: str
    kind: CredentialKind
    permissions: tuple[str, ...]  # sorted

    @classmethod
    def of(cls, actor: "ActorContext") -> "Me":
        return cls(
            actor_id=actor.actor_id,
            tenant_id=actor.tenant_id,
            kind=actor.credential_kind,
            permissions=tuple(sorted(actor.permissions)),
        )


class ResourceRef(Contract):
    """What an operation touches, so a policy can check ownership."""

    kind: Literal["job", "actor", "allocation", "key", "costs", "tenant"]
    tenant_id: str
    owner_actor_id: str | None = None
    id: str | None = None
    # For a key: the kind of the key being issued, rotated or revoked, so a policy can refuse a tenant
    # admin an admin key (#165). ``None`` when the operation names a tenant's keys and no one key.
    credential_kind: CredentialKind | None = None


class AccessKey(Contract):
    """An engine-issued key, as inspected. The token itself is never stored or returned again."""

    key_id: str
    kind: CredentialKind
    actor_id: str
    tenant_id: str
    permissions: tuple[str, ...]
    label: str
    created_at: datetime
    revoked_at: datetime | None


class IssuedKey(Contract):
    key: AccessKey
    token: str | None  # shown once; None when a repeat of the operation_ref replays the issue (D57)
    replayed: bool = False  # a repeat of the operation_ref: the issue is replayed, without its token (D57)


def resource_refusal(url: str, endpoint_path: str, allow_http: bool) -> str | None:
    """Why ``url`` cannot be the MCP endpoint's published resource (``LPB_MCP_RESOURCE``), or ``None``.

    It is published in the RFC 9728 document and copied into every 401's ``WWW-Authenticate``, so it is an
    absolute https URL of the endpoint itself (http only with ``LPB_JWT_ALLOW_HTTP``), with a host, no
    credential, no query or fragment (RFC 8707: a client sends the endpoint's URL without them), and no
    character a header cannot carry. The words name no value."""
    if (
        not url.isascii()
        or any(c in url for c in '"\\ ')
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in url)
    ):
        return (
            "LPB_MCP_RESOURCE must be a plain ASCII URL, with no quote, backslash, space or control character"
        )
    parts = urlsplit(url)
    try:
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        port_ok = False
    if parts.scheme not in ("http", "https") or not parts.hostname or not port_ok:
        return "LPB_MCP_RESOURCE must be an absolute URL with a host: the MCP endpoint's own"
    if parts.scheme == "http" and not allow_http:
        return "LPB_MCP_RESOURCE must be https (LPB_JWT_ALLOW_HTTP=true for local development)"
    if "@" in parts.netloc:
        return "LPB_MCP_RESOURCE may carry no user or password"
    if "?" in url or "#" in url:
        return (
            "LPB_MCP_RESOURCE may carry no query or fragment: a client asks for the endpoint's URL (RFC 8707)"
        )
    if parts.path != endpoint_path:
        return "LPB_MCP_RESOURCE must be the MCP endpoint's URL: its path is LPB_MCP_PATH"
    return None
