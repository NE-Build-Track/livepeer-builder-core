"""Config layer: engine settings from ``LPB_*`` environment variables (docs/RELIABILITY.md#configuration)."""

import base64
import os
import re
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from livepeer_builder.contracts import Contract, Currency, Role
from livepeer_builder.contracts.access import CLEARINGHOUSE_TAKES_KEYS, resource_refusal, role_claim_refusal
from livepeer_builder.contracts.common import GrantId, without_input

ENV_PREFIX = "LPB_"
# The clearinghouse's runner list, after its address: what an enterprise's engine reads by default (D87).
CLEARINGHOUSE_RUNNER_LIST = "/v1/clearinghouse/discovery"
# What selects a payment clearinghouse: set together or not at all (D84, #168).
_CLEARINGHOUSE = ("clearinghouse_url", "clearinghouse_token", "clearinghouse_tenant_id")
# What reaches Batteries. An engine that uses a clearinghouse holds none of them: only the clearinghouse's
# own engine reaches Batteries (D85 point 1). ``signer_url`` is not among them: such an engine signs at
# the clearinghouse's published signer itself, and is told its address as any paying engine is.
_BATTERIES = ("batteries_url", "batteries_token", "batteries_grants_token")
DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///./livepeer-builder.db"
AuthMode = Literal["api_keys", "jwt"]
# JWT signatures the engine accepts: asymmetric only, so a verification key can never sign (D45).
ASYMMETRIC_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)

# What named an admin before the role claim (D77). With jwt, an engine still set with one does not start.
_REMOVED_ADMIN_SCOPES = ("LPB_JWT_ADMIN_SCOPE", "LPB_JWT_ADMIN_READ_SCOPE")
# What an engine asked to start without LPB_DISCOVERY_URL is told (#154).
DISCOVERY_URL_REQUIRED = (
    "LPB_DISCOVERY_URL is required to start the engine: it reads its runners from that address, as "
    "livepeer/node's /discovery contract (such as http://discovery:8939/discovery), and has no built-in list"
)


def _env(name: str) -> str:
    return ENV_PREFIX + name.upper()


def _runner_list_by_default(values: dict[str, Any]) -> dict[str, Any]:
    """``values`` with the clearinghouse's runner list as the discovery address, when a clearinghouse is
    named and no discovery address is (D87). An address that cannot be read is left for its validator."""
    address = values.get("clearinghouse_url")
    if values.get("discovery_url") or not isinstance(address, str) or not address.strip():
        return values
    return {**values, "discovery_url": address.strip().rstrip("/") + CLEARINGHOUSE_RUNNER_LIST}


COMMA_SEPARATED = (
    "auth",
    "jwt_algorithms",
    "jwt_token_types",
    "jwt_audience",
    "mcp_allowed_origins",
    "session_trusted_origin_suffixes",
)


class EngineSettings(Contract):
    # A refused value is never echoed (a setting may be a secret): this hides it from str(error), and
    # _a_refusal_holds_no_value every other form (tests/unit/test_settings_refusals.py tries every refusal).
    model_config = ConfigDict(hide_input_in_errors=True)  # merged with Contract's frozen, extra="forbid"

    engine_id: str = Field(default="livepeer-builder", min_length=1)  # namespaces provider idempotency keys
    # The half this deployment runs (D84, #169): both, work (uses a clearinghouse) or clearinghouse (no jobs)
    role: Role = "both"

    # persistence
    database_url: str = DEFAULT_DATABASE_URL  # durable by default; there is no silent in-memory store
    auto_migrate: bool = True  # production can set False and run `lpb migrate` explicitly
    retention_jobs_days: int | None = Field(default=None, ge=1)  # None keeps completed jobs forever
    retention_usage_days: int | None = Field(default=None, ge=1)  # None keeps cached usage rows forever
    retention_events_days: int | None = Field(default=None, ge=1)  # None: as long as jobs (ISS-46)
    # a stored async result's bytes go after this many days (D69); None keeps them as long as the job
    retention_results_days: int | None = Field(default=7, ge=1)
    retention_interval_s: float = Field(default=6 * 3600, gt=0)  # how often the retention purge runs

    # network
    signer_url: str | None = None
    # livepeer/node's /discovery contract (D63), no built-in list; start() requires it, nothing else (#154)
    discovery_url: str | None = None
    discovery_interval_s: float = Field(default=15.0, gt=0)
    # How old an orchestrator-stamped rate may be before its offering is stale (D62 (3); D63: catalog policy)
    rate_max_age_s: float = Field(default=600.0, gt=0)
    max_payment_challenge_retries: int = Field(default=3, ge=0)

    # admission (checked before any payment)
    max_concurrent_jobs: int | None = Field(default=64, ge=1)
    max_concurrent_jobs_per_app: int | None = Field(default=None, ge=1)
    # sessions (ISS-27, D70): limits checked before any payment, a request's ceilings, the stop's drain
    max_sessions: int = Field(default=16, ge=1)
    max_sessions_per_actor: int = Field(default=2, ge=1)
    session_max_duration_s: int = Field(default=86_400, ge=1)
    session_max_idle_s: int = Field(default=3600, ge=1)
    session_drain_timeout_s: float = Field(default=10.0, ge=0)
    # A persistent runner whose own URL is under one of these DNS zones may name app/control addresses on
    # another host of it (#366), over https when the runner itself is. A suffix is matched at label
    # boundaries, so any depth of subdomains of a listed zone is allowed while evilivepeer.vip and
    # livepeer.vip.evil.example are not. Empty: the exact origins of the runner and its orchestrator only.
    session_trusted_origin_suffixes: tuple[str, ...] = ()

    # async jobs (D69, ISS-26; docs/contracts/engine.md#async-jobs)
    async_workers: int = Field(default=4, ge=1)  # queued jobs dispatched at once, inside the limits above
    async_max_queued: int = Field(default=1000, ge=1)  # a submit beyond this is refused, before it is stored
    async_queue_ttl_s: float = Field(default=3600.0, gt=0)  # a job still queued after this fails, unpaid
    async_result_max_bytes: int = Field(default=16 * 1024 * 1024, ge=1)  # a larger reply is not stored
    async_poll_s: float = Field(default=1.0, gt=0)  # how often the worker looks at the queue unprompted
    async_drain_timeout_s: float = Field(default=30.0, ge=0)  # engine stop waits this long for running jobs

    # paid failover (D55): how many paid attempts a job may fail over from; 1 turns paid failover off
    max_paid_attempts: int = Field(default=2, ge=1, le=10)

    # streaming (docs/contracts/engine.md#streaming)
    stream_finalize_timeout_s: float = Field(default=10.0, gt=0)  # the most a stream's closing writes take
    stream_drain_timeout_s: float = Field(default=30.0, ge=0)  # engine stop waits this long for open streams
    stream_settle_s: float = Field(default=1.0, ge=0)  # after a disconnect, time for the runner to end
    stream_open_grace_s: float = Field(default=5.0, gt=0)  # how far past its deadline an open may run

    # payments: one allocation and key per actor, the only mode (D82); no setting holds a payment key
    default_currency: Currency = "USD"
    batteries_url: str | None = None  # management API and usage feed
    batteries_token: SecretStr | None = None  # allocations and usage; not grant administration
    batteries_grants_token: SecretStr | None = None  # grants.read and grants.create for the admin desk
    batteries_timeout_s: float = Field(default=30.0, gt=0)  # each Batteries HTTP request
    secret_key: SecretStr | None = None  # Fernet key for the encrypted-database SecretStore
    cost_sync_interval_s: float = Field(default=3600.0, gt=0)  # the longest without a read of usage (D88)
    cost_pending_alert_s: float = Field(default=3600.0, gt=0)  # how long an ended job's cost may stay pending
    # A payment clearinghouse (D84, #168): address, tenant admin key, tenant id (D83); all or none, never with
    # Batteries; allotment, allowance and usage go there, signing to signer_url with each actor's own key.
    clearinghouse_url: str | None = None
    clearinghouse_token: SecretStr | None = None  # the tenant admin key; sent as a bearer, never logged
    clearinghouse_tenant_id: GrantId | None = None
    # each request to the clearinghouse. Six of them fit in the default stale window, as the rule below asks
    clearinghouse_timeout_s: float = Field(default=20.0, gt=0)
    # an admin command still started after this long is resumed by a repeat (D57, Q3: 4x batteries_timeout_s)
    operation_stale_s: float = Field(default=120.0, gt=0)

    # access (docs/contracts/access.md#jwt-bearer, D45)
    auth: tuple[AuthMode, ...] = ("api_keys",)  # LPB_AUTH=api_keys | jwt | jwt,api_keys
    jwt_issuer: str | None = None  # matched exactly against iss; its discovery document gives the JWKS
    jwt_jwks_url: str | None = None  # overrides discovery
    jwt_audience: tuple[str, ...] = ()  # one must be in aud: this engine's (a list, D73 point 2)
    jwt_algorithms: tuple[str, ...] = ("RS256", "ES256")
    jwt_actor_claim: str = Field(default="sub", min_length=1)
    # With jwt, exactly one, no default (#163 review): the claim naming a token's tenant, or every token's one
    jwt_tenant_claim: str | None = Field(default=None, min_length=1)
    jwt_tenant_id: str | None = Field(default=None, min_length=1, max_length=200)
    jwt_scope_claim: str = Field(default="scope", min_length=1)
    jwt_scope_prefix: str = ""  # stripped before scopes are matched to operations
    # The claim that says clearinghouse_admin, tenant_admin or auditor (D77); None: no token is an admin
    jwt_role_claim: str | None = Field(default=None, min_length=1)
    jwt_leeway_s: float = Field(default=30.0, ge=0)
    # RFC 9068 access tokens only; add "jwt" for a provider that cannot send at+jwt (weaker, D47)
    jwt_token_types: tuple[str, ...] = ("at+jwt", "application/at+jwt")
    jwt_max_lifetime_s: float = Field(default=3600.0, gt=0)  # exp - iat; longer tokens are refused (D47)
    # The person's display name, for the operator's actor list (D48); empty turns it off
    jwt_name_claim: str | None = "preferred_username"
    jwt_allow_http: bool = False  # dev only: an http issuer or key URL, such as a local Keycloak (D47)

    # operations
    log_json: bool = True
    http_host: str = "127.0.0.1"
    http_port: int = Field(default=8080, ge=1, le=65535)
    # The private listener (D84, #167): unset, one serves all; set, it alone serves the clearinghouse admin's
    http_private_host: str = "127.0.0.1"
    http_private_port: int | None = Field(default=None, ge=1, le=65535)
    # A /v1/ body over this is refused with 413 before it is read (D59); fits an 8 MiB raw_body as base64
    http_max_request_bytes: int = Field(default=16 * 1024 * 1024, ge=1024)
    mcp: bool = False  # MCP beside the work routes (ISS-30, docs/contracts/mcp.md; the [mcp] extra)
    mcp_path: str = Field(default="/mcp", pattern=r"^/[A-Za-z0-9/_-]*[A-Za-z0-9_-]$")
    mcp_allowed_origins: tuple[str, ...] = ()  # a request with another Origin is 403 (DNS rebinding)
    mcp_max_result_bytes: int = Field(default=1024 * 1024, ge=0)  # larger results: ResultRef and a note
    mcp_resource: str | None = None  # the MCP endpoint's URL: its RFC 9728 metadata and JWT audience (Q2)

    @field_validator(*COMMA_SEPARATED, mode="before")
    @classmethod
    def _comma_separated(cls, value: Any) -> Any:
        return (
            tuple(part.strip() for part in value.split(",") if part.strip())
            if isinstance(value, str)
            else value
        )

    @field_validator("signer_url")
    @classmethod
    def _signer_url_holds_no_secret(cls, value: str | None) -> str | None:
        """Error text and logs quote the signer URL (D58), so it may carry no userinfo, query or fragment;
        the signer's credential is the actor's payment key, sent as a header."""
        if value is None:
            return None
        # A base URL never needs @, ? or #, wherever they sit: a scheme-relative //user:pw@host puts the
        # userinfo in the path, where urlsplit does not look, and the SDK's error would quote it (#78).
        if any(mark in value for mark in "@?#"):
            raise ValueError("signer_url must not carry userinfo, a query or a fragment")
        parts = urlsplit(value if "://" in value else f"https://{value}")  # the SDK's reading of host:port
        if not parts.hostname:
            raise ValueError("signer_url needs a host, as http(s)://host[:port] or host:port")
        return value

    @model_validator(mode="before")
    @classmethod
    def _clearinghouse_runner_list_is_the_default(cls, values: Any) -> Any:
        return _runner_list_by_default(values) if isinstance(values, dict) else values

    @field_validator("clearinghouse_url")
    @classmethod
    def _clearinghouse_url_is_an_origin(cls, value: str | None) -> str | None:
        """A scheme, a host and an optional port, and nothing after them: the engine calls the
        clearinghouse's routes (``/v1/clearinghouse/...``) at the root of this address, and builds its
        default discovery address from it. Error text and logs quote the address, so it carries no
        userinfo either: the tenant admin key is a header. A trailing slash alone names no path and is
        taken off. The value is not echoed."""
        if value is None:
            return None
        value = value.strip()
        try:
            parts = urlsplit(value)
            valid = (
                parts.scheme in ("http", "https")
                and bool(parts.hostname)
                and parts.path in ("", "/")
                and not any(mark in value for mark in "@?#")
                and not any(char.isspace() for char in value)
            )
        except ValueError:  # an unclosed IPv6 literal, for example
            valid = False
        if not valid:
            raise ValueError(
                "LPB_CLEARINGHOUSE_URL must be http:// or https://, a host and an optional port, with no "
                "path, query, fragment or userinfo, such as https://clearinghouse.example: the "
                "clearinghouse's routes are called at its root"
            )
        return f"{parts.scheme}://{parts.netloc}"

    @field_validator("discovery_url")
    @classmethod
    def _http_discovery_url(cls, value: str | None) -> str | None:
        if value is None:  # unset: only an engine that starts needs it (require_discovery_url)
            return None
        # Checked here, not on the first poll: a scheme-less host:port would fail every refresh, quietly.
        value = value.strip()  # urlsplit ignores padding; httpx refuses a newline and sends a space as %20
        # A failed refresh's error quotes this URL in the log (/readyz shows only a code, #113 C7);
        # httpx also sends a URL's userinfo as Basic auth. So, like signer_url (D58), it carries no userinfo,
        # query or fragment, and this error does not echo it.
        if any(mark in value for mark in "@?#"):
            raise ValueError("LPB_DISCOVERY_URL must not carry userinfo, a query or a fragment")
        try:
            parts = urlsplit(value)
            valid = (
                parts.scheme in ("http", "https")
                and bool(parts.hostname)
                and not any(char.isspace() for char in value)
            )
        except ValueError:  # an unclosed IPv6 literal, for example
            valid = False
        if not valid:
            raise ValueError(
                "LPB_DISCOVERY_URL must be an http:// or https:// URL with a host and no whitespace, such "
                "as http://discovery:8939/discovery"
            )
        return value

    @field_validator("session_trusted_origin_suffixes")
    @classmethod
    def _each_origin_suffix_is_a_zone(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Each suffix is a DNS zone the engine trusts a session's addresses under (#366): labels of
        letters, digits and hyphens, ending in a two-letter TLD, and no scheme, port, path or userinfo.
        A refusal keeps its own words and echoes no value (a setting may be a secret)."""
        zone = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}$")
        for suffix in value:
            if zone.fullmatch(suffix.strip().lower().removesuffix(".")) is None:
                raise ValueError(
                    "LPB_SESSION_TRUSTED_ORIGIN_SUFFIXES holds DNS zones only, such as livepeer.vip: "
                    "letters, digits and hyphens, ending in a two-letter TLD, with no scheme, port, "
                    "path, userinfo or wildcard"
                )
        return tuple(suffix.strip().lower().removesuffix(".") for suffix in value)

    @field_validator("auth")
    @classmethod
    def _one_of_each(cls, value: tuple[AuthMode, ...]) -> tuple[AuthMode, ...]:
        if not value:
            raise ValueError("auth needs at least one mode: api_keys, jwt, or jwt,api_keys")
        if len(set(value)) != len(value):
            raise ValueError("auth names a mode twice")
        return value

    @field_validator("jwt_algorithms")
    @classmethod
    def _asymmetric(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or set(value) - ASYMMETRIC_ALGORITHMS:
            raise ValueError(
                "jwt_algorithms takes asymmetric algorithms only, at least one of: "
                + ", ".join(sorted(ASYMMETRIC_ALGORITHMS, key=str.lower))
            )
        return value

    @field_validator("jwt_token_types")
    @classmethod
    def _token_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("jwt_token_types needs at least one token type, such as at+jwt")
        return tuple(kind.lower() for kind in value)

    @model_validator(mode="after")
    def _stale_outlasts_batteries_calls(self) -> "EngineSettings":
        # A resume is a lease, not a lock (D57): it must not start while the presumed-dead run may still have
        # a Batteries call in flight. The ledger cancels any run at half the stale window; the longest
        # ordinary command makes two calls (create grant then read it back; rotate: create, then revoke),
        # each under one deadline of the timeout (adapters/batteries.py), so they fit in that half. Grant
        # creation has no provider idempotency key, so an overlap there would create a second funded grant.
        # A process paused longer than that (a frozen VM) is the lease's limit: only a provider idempotency
        # key would close it.
        if self.operation_stale_s < 4 * self.batteries_timeout_s:
            raise ValueError("LPB_OPERATION_STALE_S must be at least four times LPB_BATTERIES_TIMEOUT_S")
        return self

    @model_validator(mode="after")
    def _a_clearinghouse_is_whole_and_alone(self) -> "EngineSettings":
        """A half setting, or a clearinghouse beside a Batteries setting, is refused before the engine
        starts (#168), and so is a stale window shorter than six timeouts of a clearinghouse call. Only
        names are said: three of these settings are secrets. ``LPB_SIGNER_URL`` is no part of this rule:
        it is the clearinghouse's signer, set or unset as on any engine."""
        named = [name for name in _CLEARINGHOUSE if getattr(self, name) is not None]
        if not named:
            return self
        if len(named) < len(_CLEARINGHOUSE):
            missing = ", ".join(_env(name) for name in _CLEARINGHOUSE if name not in named)
            raise ValueError(
                f"{', '.join(map(_env, _CLEARINGHOUSE))} are set together or not at all; missing: {missing}"
            )
        mixed = [_env(name) for name in _BATTERIES if getattr(self, name) is not None]
        if mixed:
            raise ValueError(
                f"{', '.join(mixed)} cannot be set with LPB_CLEARINGHOUSE_URL: only the clearinghouse's "
                "own engine reaches Batteries, and an engine that uses a payment clearinghouse holds no "
                "address or credential of it"
            )
        # As for Batteries, just above: the ledger cancels a run at half the stale window, and the longest
        # command must fit in that half. Through the remote adapters that is three calls, each under one
        # deadline of the timeout: a rotation that another rotation overtook in the engine reads the
        # allocation, sends the rotation, and reads which key the allocation takes (OneKeyPerAllocation).
        # Every other command on the ledger makes one or two, and none writes after its second call: a read
        # that is cut short leaves nothing in flight, and the resume asks again. 3 calls in the half, so 6
        # timeouts in the whole window, where Batteries' two calls make four. A status command is not on
        # the ledger: the read-back after its second call (#158) is cut short by nothing.
        if self.operation_stale_s < 6 * self.clearinghouse_timeout_s:
            raise ValueError(
                "LPB_OPERATION_STALE_S must be at least six times LPB_CLEARINGHOUSE_TIMEOUT_S: a command "
                "is cancelled at half the stale window, and the longest one makes three calls to the "
                "clearinghouse"
            )
        return self

    @model_validator(mode="after")
    def _the_settings_agree_with_the_role(self) -> "EngineSettings":
        """The role is the one switch (D84, #169). ``work`` names a payment clearinghouse; ``both`` and
        ``clearinghouse`` reach Batteries themselves and name none; and ``clearinghouse`` has the private
        listener, where alone its admin's routes are served. Only names are said. ``LPB_SIGNER_URL`` is
        no part of this rule either: every role may name a signer."""
        named = [_env(name) for name in _CLEARINGHOUSE if getattr(self, name) is not None]
        if self.uses_clearinghouse:
            if not named:
                raise ValueError(self._work_needs_a_clearinghouse())
            return self
        if named:
            why = (
                "an engine pays through a payment clearinghouse in its work role only"
                if self.runs_jobs
                else "a payment clearinghouse is not a tenant of another one"
            )
            raise ValueError(
                f"{', '.join(named)} cannot be set unless LPB_ROLE=work: {why}. Set LPB_ROLE=work to use "
                "a payment clearinghouse, or remove them"
            )
        if not self.runs_jobs and self.http_private_port is None:
            raise ValueError(
                "LPB_ROLE=clearinghouse needs LPB_HTTP_PRIVATE_PORT: what only a clearinghouse admin does "
                "(onboarding, grant top-ups, tenant status, the wallet) is served on the private "
                "listener and nowhere else"
            )
        if not self.runs_jobs and "jwt" in self.auth:
            raise ValueError(CLEARINGHOUSE_TAKES_KEYS)
        return self

    def _work_needs_a_clearinghouse(self) -> str:
        held = [_env(name) for name in _BATTERIES if getattr(self, name) is not None]
        beside = f", and cannot hold {', '.join(held)}" if held else ""
        return (
            f"LPB_ROLE=work needs {', '.join(map(_env, _CLEARINGHOUSE))}: an engine in its work role pays "
            f"through a payment clearinghouse{beside}"
        )

    @property
    def uses_clearinghouse(self) -> bool:
        """Whether allotment, the allowance and usage reach a payment clearinghouse, and not Batteries:
        the ``work`` role alone. The engine signs at ``signer_url`` either way."""
        return self.role == "work"

    @property
    def runs_jobs(self) -> bool:
        """Whether the engine runs jobs: every role but ``clearinghouse``, a payment clearinghouse's,
        which does payments only (D82)."""
        return self.role != "clearinghouse"

    @property
    def clearinghouse_runner_list_token(self) -> str | None:
        """The tenant admin key, when the discovery address is the clearinghouse's runner list, which
        needs it (D87); otherwise ``None``. The address must be that route exactly, scheme, host, port
        and path: the key is sent to no other."""
        if self.clearinghouse_url is None or self.clearinghouse_token is None:
            return None
        if self.discovery_url != self.clearinghouse_url + CLEARINGHOUSE_RUNNER_LIST:
            return None
        return self.clearinghouse_token.get_secret_value()

    @model_validator(mode="after")
    def _two_listeners_have_two_addresses(self) -> "EngineSettings":
        if (self.http_private_host, self.http_private_port) == (self.http_host, self.http_port):
            raise ValueError(
                "LPB_HTTP_PRIVATE_PORT is the public listener's port (LPB_HTTP_PORT) on the same host: the "
                "private listener needs an address of its own"
            )
        return self

    @model_validator(mode="after")
    def _jwt_is_configured(self) -> "EngineSettings":
        missing = next((name for name in ("jwt_issuer", "jwt_audience") if not getattr(self, name)), None)
        if "jwt" in self.auth and missing:
            raise ValueError(f"LPB_{missing.upper()} is required when LPB_AUTH includes jwt")
        why = self.mcp_resource and resource_refusal(self.mcp_resource, self.mcp_path, self.jwt_allow_http)
        others = (self.jwt_scope_claim, self.jwt_actor_claim, self.jwt_tenant_claim, self.jwt_name_claim)
        why = why or role_claim_refusal(self.jwt_role_claim, others)  # an admin's claim is its own (#296)
        if why:  # the resource is published in RFC 9728's document and in every 401 (Cursor, #237)
            raise ValueError(why)
        if self.mcp_resource is not None and self.mcp_resource in self.jwt_audience:  # D73 point 2, one each
            raise ValueError("LPB_MCP_RESOURCE is in LPB_JWT_AUDIENCE: REST would take a token meant for MCP")
        plain = [n for n in ("jwt_issuer", "jwt_jwks_url") if (u := getattr(self, n)) and u[:8] != "https://"]
        if plain and not self.jwt_allow_http:
            raise ValueError(
                f"LPB_{plain[0].upper()} must be https (LPB_JWT_ALLOW_HTTP=true for local development)"
            )
        return self

    @model_validator(mode="after")
    def _jwt_names_one_tenant_source(self) -> "EngineSettings":
        """No default: it would put the users of different organisations in one tenant (#163 review)."""
        if "jwt" not in self.auth:
            return self
        named = (self.jwt_tenant_claim is not None) + (self.jwt_tenant_id is not None)
        if named != 1:
            raise ValueError(
                "LPB_AUTH includes jwt, so exactly one of LPB_JWT_TENANT_CLAIM and LPB_JWT_TENANT_ID must be "
                "set: the claim that names each token's tenant, or the one tenant every token is in; "
                + ("both are set" if named else "neither is set")
            )
        return self

    # The last model validator: one defined after it would run outside it and its refusal show every setting
    @model_validator(mode="wrap")
    @classmethod
    def _a_refusal_holds_no_value(
        cls, values: Any, handler: ModelWrapValidatorHandler["EngineSettings"]
    ) -> "EngineSettings":
        """A refusal names each setting, with its type and its words, and holds no value given (#162
        review). ``hide_input_in_errors`` hides values from ``str(error)`` only: ``errors()`` and
        ``json()`` keep them, and a whole-settings rule's or a missing setting's is every setting given,
        credentials too. A rule's exception is kept as its words: its traceback holds the settings. The
        words are the rule's own, so a rule that quoted what it refused would put the value back."""
        try:
            return handler(values)
        except ValidationError as refused:
            title, details = refused.title, refused.errors(include_url=False)
        # Raised here, outside the except block, so the refusal does not chain the error that holds them.
        raise ValidationError.from_exception_data(title, [without_input(detail) for detail in details])

    def require_discovery_url(self) -> str:
        """The discovery address, for an engine about to start: ``BuilderEngine.start()`` asks before
        anything polls, and ``serve`` before it opens anything (D63). Reading settings does not ask
        (#154). The refusal is not pydantic's: it holds no setting."""
        if self.discovery_url is None:
            raise ValueError(DISCOVERY_URL_REQUIRED)
        return self.discovery_url

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "EngineSettings":
        """Build settings from ``LPB_<FIELD>`` variables; unset variables keep their defaults, and an
        empty variable is unset. With ``jwt``, a removed admin scope variable is refused by name."""
        source = os.environ if env is None else env
        values: dict[str, Any] = {}
        for name in cls.model_fields:
            raw = source.get(ENV_PREFIX + name.upper())
            if raw is not None and raw != "":
                values[name] = raw
        settings = cls.model_validate(_runner_list_by_default(values))
        removed = [name for name in _REMOVED_ADMIN_SCOPES if source.get(name)]
        if removed and "jwt" in settings.auth:
            raise ValueError(
                f"{', '.join(removed)} no longer exists: no scope makes a token an admin's. Set "
                "LPB_JWT_ROLE_CLAIM to the claim that names the role (clearinghouse_admin, tenant_admin or "
                "auditor), have the identity provider issue it, and remove the old variable"
            )
        return settings

    @classmethod
    def database_url_from_env(cls, env: Mapping[str, str] | None = None) -> str:
        """``LPB_DATABASE_URL`` alone, read as ``from_env`` reads it: for the commands that open only the
        store (``lpb migrate``, ``revision``, ``backup``, ``restore``), which need no other setting
        (#112, C23)."""
        source = os.environ if env is None else env
        return source.get(ENV_PREFIX + "DATABASE_URL") or DEFAULT_DATABASE_URL


def generate_secret_key() -> str:
    """A new ``LPB_SECRET_KEY``: 32 random bytes, URL-safe base64 (the Fernet key format)."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode()
