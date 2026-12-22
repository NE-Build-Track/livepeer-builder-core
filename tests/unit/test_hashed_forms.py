"""What the engine hashes into a stored record or a provider's idempotency key is a format, not a name.

Three hashes outlive the release that wrote them:

- ``lpb_operations.fingerprint``: a repeat of an admin command is answered from its record only when the
  fingerprint of the repeat equals the stored one (D57). One that differs is a conflict, so the repeat of
  a command whose answer was lost would be refused instead of replayed.
- the idempotency key of each provider write: Batteries replays a write it has seen under the same key
  and applies one it has not, so a command resumed under another key moves the money twice.
- ``lpb_jobs.request_fingerprint``, which decides the same for a job's ``operation_ref``.

So a rename of a command, a field or a credential kind must not change any of them. The digests below are
the ones v0.4.3 writes, the release a database starts at (migration 0100), from running these commands.
To fix a failure here, put the hashed text back as it was; never update a digest to make this pass.

The keys sent to the provider are older than v0.4.3 and did not change with it: the provider's own records
hold them.
"""

from decimal import Decimal

from livepeer_builder import BuilderEngine
from livepeer_builder.contracts import (
    ActorContext,
    AllotRequest,
    CredentialKind,
    JobRequest,
    Money,
    TopUpRequest,
)
from livepeer_builder.services.grants import GRANT_TAG
from livepeer_builder.services.request_identity import request_fingerprint
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import FakeAllocationManager
from tests.conftest import EngineFactory

USD_5 = Money(amount=Decimal("5"), currency="USD")
WHY = "a digest written before this release no longer matches: see this module's docstring"

FINGERPRINTS = {
    "provision": "db110ac05be34fde4150f51302025e5d7bc2111ba39381be26401432ecaae140",
    "fund": "7329518ec4e983cec4d5ac7dffef40fd9369636c3c2a9adb307c305ebc45c456",
    "fund-grant": "b6c55457c374ea0017fdf41e48e9101b87c73825711550796cd4d111ce83d73a",
    "create-grant": "e465ceace9bfa7dc9ffa16b3086b592496e712af7103f51911fb35585e3c4300",
    "set-tenant-status": "5bd1c7d9a48e805fdde487d8bcf83da8f544422f970be3222002a52a97fdd858",
    "rotate-payment-key": "594f65bf1ed523cd102674a15187e57d97e20f2af03615717195b92d3ec46537",
    "issue-admin-key": "bde4d5060e69b93181225be3f5b604bfdbbd22f35324dc978907174817784d66",
    "issue-auditor-key": "6c5c12cecd867b2f8cefb957b3c31006a23cd2b9bfe44259fa83430abb8c425c",
    "issue-actor-key": "a614628b20d4d2793f0bae83a7b50e333a8a614ec8bfab1e62b3784a56183aa6",
    "issue-tenant-admin-key": "82e026736db4bbf4baab52c2bf72945bf6a7a778ec8c920e752cb7d350b78e3b",
}
# In the order the commands run: the allocation and its key, the allocation's money, the grant's money, the
# rotation's key, and the tag that finds a created grant again (Batteries takes no key on that call).
SENT_TO_THE_PROVIDER = [
    "kb-bvoOJubMv8opZcjgrQm49UDovkkpD3ieekczrY-w",
    "9t5UMwz545mkGq7vhproaAeAtGGjlDktQthvXUfX9Uo",
    "vVr1U2dYls0QCrgA8mxcTgdcwM1oGYQUgvPS72IOZyo",
    "plNGaYio7xHz7x5rFjYYB100YDPsHF0kjNCRHFip8RY",
    "EyXAIYuvDTcB32ErJvP-ptxlKiw8WkPbCEY48APwkI4",
]


async def run_every_command(engine: BuilderEngine, admin: ActorContext) -> None:
    """Each repeat-safe admin command once, under the reference its digest is keyed by. The rotation of an
    access key is left out: its request is a random key id and a label, and holds no name.

    Onboarding runs first: it creates ``grant_1``, the tenant the grant's top-up below names."""
    payments, keys, desk = engine.payments, engine.keys, engine.payments.tenants
    assert keys is not None and desk is not None
    onboarded = await desk.onboard(admin, "Team", USD_5, operation_ref="create-grant")
    assert onboarded.tenant_id == "grant_1"
    request = AllotRequest(
        tenant_id="default",
        actor_id="alice",
        amount=USD_5,
        label="Alice",
        operation_ref="provision",
    )
    await payments.allot(admin, request)
    await payments.top_up(admin, "default", "alice", TopUpRequest(amount=USD_5, operation_ref="fund"))
    await payments.top_up_grant(admin, "grant_1", TopUpRequest(amount=USD_5, operation_ref="fund-grant"))
    await payments.rotate_payment_key(admin, "default", "alice", "rotate-payment-key")
    await desk.set_status(admin, "grant_1", "paused", operation_ref="set-tenant-status")
    kinds: dict[str, CredentialKind] = {
        "admin": "clearinghouse_admin",
        "auditor": "auditor",
        "actor": "actor",
        "tenant-admin": "tenant_admin",
    }
    for name, kind in kinds.items():
        await keys.issue(admin, kind=kind, actor_id="alice", label="L", operation_ref=f"issue-{name}-key")


async def stored_fingerprints(store: SqlStore, references: dict[str, str]) -> dict[str, str]:
    return {
        ref: record.fingerprint
        for ref in references
        if (record := await store.get_operation("default", "operator", ref)) is not None
    }


async def test_every_admin_command_keeps_its_fingerprint(
    make_engine: EngineFactory, admin: ActorContext, store: SqlStore
) -> None:
    await run_every_command(await make_engine(engine_id="engine-1"), admin)
    assert await stored_fingerprints(store, FINGERPRINTS) == FINGERPRINTS, WHY


async def test_every_provider_write_keeps_its_idempotency_key(
    make_engine: EngineFactory, admin: ActorContext, manager: FakeAllocationManager
) -> None:
    engine = await make_engine(engine_id="engine-1")
    await run_every_command(engine, admin)
    tagged = next(grant for grant in manager.grants if grant.id == "grant_1")
    sent = [*manager.replays, tagged.metadata[GRANT_TAG]]
    assert sent == SENT_TO_THE_PROVIDER, WHY


def test_a_job_request_keeps_its_fingerprint() -> None:
    request = JobRequest(app="livepeer-example/hello", path="/run", payload={"prompt": "hi"})
    stored = "e29b846bd1314a69ae0ffc978347354fb5570560f1e47298245d1e418c12b111"
    assert request_fingerprint(request) == stored, WHY
