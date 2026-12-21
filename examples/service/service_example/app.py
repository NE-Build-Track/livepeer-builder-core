"""Service mode, customized (docs/design-docs/extending-the-engine.md#service-mode).

The region between the docs markers is the guide's example; scripts/check_docs.py keeps them equal.
"""

import dataclasses
from typing import Annotated

from embedded_example import ApprovedOrchestratorsOnly, SignedSsoHeaderAuthenticator
from fastapi import APIRouter, Depends, FastAPI

from livepeer_builder import ActorContext, EngineApi, EngineParts, EngineSupply
from livepeer_builder.http import actor_dependency


# docs:start service-mode
def corp_supply(sso_secret: bytes) -> EngineSupply:
    """SSO is the only credential. ``api_keys=None`` removes the key routes and accepts no ``lpk_`` key.
    ``sso_secret`` is the one the SSO proxy signs with: the deployment's own, with no default."""
    return EngineSupply(
        authenticators=(SignedSsoHeaderAuthenticator(sso_secret),),
        api_keys=None,
    )


def corp_decorations(parts: EngineParts) -> EngineParts:
    approved = ApprovedOrchestratorsOnly(parts.discovery_source, approved={"https://orch.example"})
    return dataclasses.replace(parts, discovery_source=approved)


def corp_routes(app: FastAPI, engine: EngineApi) -> None:
    """An extra endpoint: it gets the engine and the same authentication as the built-in routes."""
    router = APIRouter()
    Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]

    @router.get("/v1/corp/whoami")
    async def whoami(actor: Actor) -> dict[str, str]:
        return {"actor_id": actor.actor_id, "tenant_id": actor.tenant_id}

    app.include_router(router)


# docs:end service-mode
