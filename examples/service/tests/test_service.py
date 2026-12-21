"""The service example serves the extra route and no engine key."""

import httpx
import pytest
from embedded_example import DIRECTORY, SECRET, sign
from fastapi import FastAPI
from service_example import corp_decorations, corp_routes, corp_supply

from livepeer_builder import EngineApi, EngineSettings, EngineSupply
from livepeer_builder.http import build_app, serve


def settings() -> EngineSettings:
    return EngineSettings.model_validate(
        {
            "database_url": "sqlite+aiosqlite:///:memory:",
            "log_json": False,
            "discovery_url": "http://127.0.0.1:9/discovery",
        }
    )


def sso_headers(user: str = "alice", tenant: str = "acme") -> dict[str, str]:
    team = DIRECTORY[user]
    return {
        "x-sso-user": user,
        "x-sso-tenant": tenant,
        "x-sso-team": team,
        "x-sso-signature": sign(SECRET, user, tenant, team),
    }


async def test_the_customized_service_authenticates_and_serves_the_extra_route() -> None:
    app = await build_app(
        settings(), supply=corp_supply(SECRET), decorate=corp_decorations, extend=corp_routes
    )
    async with (
        app.router.lifespan_context(app),  # starts and stops the engine, as an ASGI server would
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client,
    ):
        whoami = await client.get("/v1/corp/whoami", headers=sso_headers())
        assert whoami.status_code == 200 and whoami.json()["actor_id"] == "alice"
        assert (await client.get("/v1/corp/whoami")).status_code == 401
        paths = (await client.get("/openapi.json")).json()["paths"]
        assert "/v1/corp/whoami" in paths
        assert not any(path.startswith("/v1/keys") for path in paths)  # api_keys=None
        refused = await client.get("/v1/corp/whoami", headers={"Authorization": "Bearer lpk_not-a-key"})
        assert refused.status_code == 401


async def test_serve_stops_the_engine_when_the_app_cannot_be_built() -> None:
    built: list[EngineApi] = []

    def broken(app: FastAPI, engine: EngineApi) -> None:
        built.append(engine)
        raise ValueError("a bug in an extension")

    with pytest.raises(ValueError, match="extension"):
        await serve(settings(), supply=EngineSupply(api_keys=None), extend=broken)
    with pytest.raises(RuntimeError, match="engine is stopped"):  # stopped before the error reached us
        await built[0].start()


def test_the_documented_supply_turns_engine_keys_off() -> None:
    assert corp_supply(SECRET).api_keys is None


def test_an_empty_sso_secret_stops_the_service() -> None:
    """The guide reads the secret from ``SSO_SHARED_SECRET``; set but empty, it is a key anyone can sign with."""
    with pytest.raises(ValueError, match="secret is empty"):
        corp_supply(b"")
