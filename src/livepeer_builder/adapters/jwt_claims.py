"""An access token's claims, read once ``adapters/jwt.py`` has verified the token: an id, its scopes and
its role.

Plain reads of the claims, kept apart from the verifier so that it stays within the file-size limit.
"""

from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from livepeer_builder.contracts import CredentialKind
from livepeer_builder.contracts.common import StoredText
from livepeer_builder.errors import NotAuthenticated

_STORED_TEXT = TypeAdapter(StoredText)
# The kinds a role claim may name, by the names the engine gives them (D83).
_ROLE: TypeAdapter[CredentialKind] = TypeAdapter(Literal["clearinghouse_admin", "tenant_admin", "auditor"])


def _text(claims: dict[str, Any], name: str) -> str:
    value = claims.get(name)
    if not isinstance(value, str) or not value:
        raise NotAuthenticated(f"the token has no {name} claim")
    return value


def _read[T](adapter: TypeAdapter[T], value: object) -> T | None:
    """``value`` as ``adapter`` reads it, or None when it refuses it. Pydantic's error holds the value it
    refused, so it ends here. A refusal raised while that error was being handled would carry it along, as
    its cause or its context, and a traceback of the refusal would print the value (review of #106)."""
    try:
        return adapter.validate_python(value)
    except ValidationError:
        return None


def identity(claims: dict[str, Any], name: str) -> str:
    """An actor or tenant id, which every record keeps as ``StoredText``: at most 200 characters and no
    NUL. Any other is refused here, before anything is written, and never cut: cutting could merge two
    people (John, #53 review). The value is not repeated."""
    value = _read(_STORED_TEXT, _text(claims, name))
    if value is None:
        raise NotAuthenticated(
            f"the token's {name} claim is no id a record can keep: at most 200 characters, and no NUL"
        )
    return value


def scopes(value: object) -> set[str]:
    """RFC 9068's space-separated ``scope``, or a list such as Entra's ``scp``."""
    if isinstance(value, str):
        return set(value.split())
    if isinstance(value, list):
        return {item for item in value if isinstance(item, str)}
    return set()


def role(claims: dict[str, Any], name: str) -> CredentialKind:
    """The kind of credential the role claim names; with no such claim, an ordinary actor's (D77 point 4).

    Any other value refuses the token: an unknown word, another case, an empty text, a null, or a list,
    even of one role. The provider said something about this person's role, and to read it as "no role"
    would hide a mistake in its configuration. The value is not repeated."""
    if name not in claims:
        return "actor"
    kind = _read(_ROLE, claims[name])
    if kind is None:
        raise NotAuthenticated(
            f"the token's {name} claim is no role this engine knows: one text, clearinghouse_admin, "
            "tenant_admin or auditor, or no such claim for an ordinary actor"
        )
    return kind
