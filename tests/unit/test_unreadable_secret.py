"""A9: a stored payment key the engine cannot read is the operator's fault, not the caller's.

The built-in store decrypts with ``LPB_SECRET_KEY``. When that key is not the one the secret was stored
under, or is not set, every job of the actor fails. That was a 400 ``invalid_request``, which tells the
caller to change a request that has nothing wrong with it. It is a 500 ``internal`` now, with no words
of its own, and the engine logs it for the operator.
"""

import logging

import httpx
import pytest

from livepeer_builder import EngineSupply, generate_secret_key
from livepeer_builder.adapters.secrets import EncryptedDbSecretStore, RoutingSecretStore
from livepeer_builder.contracts import ActorContext
from livepeer_builder.http import create_app
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import FixedClock
from tests.conftest import EngineFactory, allot


async def test_a_job_whose_stored_key_another_secret_key_wrote_is_a_logged_500(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    store: SqlStore,
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An engine without ``LPB_SECRET_KEY`` does not start with a payment provider, so over REST the key
    can only be the wrong one. The store's own test covers the read without a key."""
    stored = RoutingSecretStore(EncryptedDbSecretStore(store, generate_secret_key(), clock))
    await allot(await make_engine(supply=EngineSupply(secret_store=stored)), alice)
    other = RoutingSecretStore(EncryptedDbSecretStore(store, generate_secret_key(), clock))
    engine = await make_engine(supply=EngineSupply(secret_store=other))
    token = (await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="k")).token
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        with caplog.at_level(logging.ERROR):
            response = await client.post(
                "/v1/jobs", json={"app": "example/echo"}, headers={"Authorization": f"Bearer {token}"}
            )
    assert (response.status_code, response.json()["code"]) == (500, "internal"), response.text
    assert "LPB_SECRET_KEY" not in response.text
    [logged] = [r for r in caplog.records if getattr(r, "event", None) == "http.engine_error"]
    assert "LPB_SECRET_KEY" in logged.error  # type: ignore[attr-defined]
