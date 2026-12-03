"""An access token's claims, read once ``adapters/jwt.py`` has verified the token: an id, and scopes.

Plain reads of the claims, kept apart from the verifier so that it stays within the file-size limit.
"""

from typing import Any

from livepeer_builder.errors import NotAuthenticated


def _text(claims: dict[str, Any], name: str) -> str:
    value = claims.get(name)
    if not isinstance(value, str) or not value:
        raise NotAuthenticated(f"the token has no {name} claim")
    return value


def identity(claims: dict[str, Any], name: str) -> str:
    """An actor or tenant id, which every record stores in 200 characters (``store.schema.ID``).
    A longer one is refused here, not cut: cutting could merge two people (John, #53 review)."""
    value = _text(claims, name)
    if len(value) > 200:
        raise NotAuthenticated(f"the token's {name} claim is longer than 200 characters")
    return value


def scopes(value: object) -> set[str]:
    """RFC 9068's space-separated ``scope``, or a list such as Entra's ``scp``."""
    if isinstance(value, str):
        return set(value.split())
    if isinstance(value, list):
        return {item for item in value if isinstance(item, str)}
    return set()
