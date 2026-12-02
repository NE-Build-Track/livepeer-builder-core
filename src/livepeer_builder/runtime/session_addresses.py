"""Where the engine keeps a session's stop address (ISS-27, P2): its SecretStore, under the session's name.

The session service names the narrow ``SessionAddresses`` port and never the SecretStore, which holds
payment keys and stays behind the payment ports (D84); the runtime wires one to the other, as Mike's slice
3 does (``StoredSessionAddresses``).
"""

from uuid import UUID

from livepeer_builder.contracts import SecretRef
from livepeer_builder.protocols import SecretStore


def control_secret_name(session_id: UUID) -> str:
    return f"lps/{session_id}"  # what the stop secret is, for people and the store: not its reference


class StoredSessionAddresses:
    """``SessionAddresses`` in a SecretStore. Each call raises what the store raises: the session service
    decides what a failure means (an open that cannot keep its address is stopped and fails)."""

    def __init__(self, secrets: SecretStore) -> None:
        self._secrets = secrets

    async def keep(self, session_id: UUID, address: str) -> SecretRef:
        return await self._secrets.put(control_secret_name(session_id), address)

    async def read(self, ref: SecretRef) -> str:
        return await self._secrets.get(ref)

    async def forget(self, ref: SecretRef) -> None:
        await self._secrets.delete(ref)
