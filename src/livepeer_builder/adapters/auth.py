"""Authenticators: the engine API-key adapter and the ordered chain (docs/contracts/access.md).

JWT bearer lives in livepeer_builder.adapters.jwt. The trusted-backend service credential is defined in
the contract and not implemented yet.
"""

from collections.abc import Sequence

from livepeer_builder.contracts import ActorContext, AuthProvenance, AuthRequest
from livepeer_builder.contracts.sessions import credential_headers
from livepeer_builder.errors import NotAuthenticated
from livepeer_builder.protocols import Authenticator, KeyRepo
from livepeer_builder.utils import token_hash

API_KEY_PREFIX = "lpk_"
# The longest bearer any authenticator is shown (#113, C22). A fixed constant, not a setting: an engine key
# is 47 characters and an identity provider's access token a few kilobytes, while parsing a longer one
# only costs the engine (a deeply nested JWT segment made json.loads raise RecursionError).
MAX_BEARER_LENGTH = 16 * 1024


class ApiKeyAuthenticator:
    """``Authorization: Bearer lpk_...``. Any other credential is "not mine" (returns None)."""

    def __init__(self, store: KeyRepo, realm: str = "livepeer-builder") -> None:
        self._store = store
        self._realm = realm

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        token = bearer_token(request)
        if token is None or not token.startswith(API_KEY_PREFIX):
            return None
        key = await self._store.access_key_by_hash(token_hash(token))
        if key is None or key.revoked_at is not None:
            raise NotAuthenticated("unknown or revoked key")
        return ActorContext(
            actor_id=key.actor_id,
            tenant_id=key.tenant_id,
            permissions=frozenset(key.permissions),
            credential_kind=key.kind,
            auth=AuthProvenance(method="api_key", credential_id=key.key_id),
        )

    def challenge(self) -> str | None:
        return f'Bearer realm="{self._realm}"'


class AuthenticatorChain:
    """Runs authenticators in order. The first ActorContext wins; NotAuthenticated stops the chain.

    A bearer longer than ``MAX_BEARER_LENGTH`` is refused first, so no authenticator sees it: the API-key
    path and a deployment's own authenticators included. The cap is on the whole ``Authorization`` header
    (the credential and ``Bearer ``), whatever its scheme and however it is spelled: a supplied
    authenticator may read as a bearer what the engine's own ``bearer_token`` does not.
    """

    def __init__(self, authenticators: Sequence[Authenticator]) -> None:
        self._authenticators = tuple(authenticators)
        self._credential_headers = frozenset().union(*map(credential_headers, self._authenticators))

    @property
    def credential_headers(self) -> frozenset[str]:
        """Every header an authenticator of the chain names as its credential's, which the session proxy
        never sends to a session's app (``HeaderCredentialAuthenticator``)."""
        return self._credential_headers

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        header = request.header("authorization")
        if header is not None and len(header) > MAX_BEARER_LENGTH + len("Bearer "):
            raise NotAuthenticated("the Authorization header's credential is longer than 16 KiB")
        for authenticator in self._authenticators:
            actor = await authenticator.authenticate(request)
            if actor is not None:
                return actor
        return None

    def challenge(self) -> str | None:
        values = [value for a in self._authenticators if (value := a.challenge())]
        return ", ".join(dict.fromkeys(values)) or None  # a scheme announced twice is announced once


def bearer_token(request: AuthRequest) -> str | None:
    """The credential of an ``Authorization: Bearer ...`` header, or ``None``."""
    header = request.header("authorization")
    if header is None:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()
