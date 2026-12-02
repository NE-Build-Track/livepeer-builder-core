"""What the record of a command that mints a payment key notes of the key and its secrets, and what is
read back from it (docs/contracts/payments.md).

Split from ``payment_keys.py``, where ``PaymentKeys`` stores a key, points the actor at it and retires
the one it replaces: this module holds no store and writes nothing. It has the names of the notes, a
stored secret with its custody (``HeldSecret``), the readers of those notes, and the two errors such a
command raises with a text of its own: a rotation that another one overtook, and a secret reference no
database keeps.
"""

from dataclasses import dataclass
from typing import Any

from livepeer_builder.contracts import CREDENTIAL_CUSTODIES, CredentialCustody, OperationRecord, SecretRef
from livepeer_builder.errors import InvalidRequest, SecretReferenceNotKept
from livepeer_builder.services.ledger import RunningOperation

BEGAN_ON = "allocation_id"  # in a rotation's record: the allocation the actor held when it began
PREVIOUS_CUSTODY = "previous_credential_custody"  # in a rotation's record: who held the key it began from
NEW_CUSTODY = "new_secret_custody"  # in a record: who holds the secret ``new_secret_ref`` names
LOST_TO = "lost_to_api_key_id"  # in a rotation's record: the key another rotation gave the actor first
# In a rotation's record, noted before it points the actor at its key over another rotation's ended one:
# that key's secret and who holds it, so a resume drops it (``PaymentKeys.overtaken_rotation``).
SUPERSEDED = "superseded_secret_ref"
SUPERSEDED_CUSTODY = "superseded_credential_custody"
# In a record, noted in the write that notes a new ``new_secret_ref`` over another key's: the copy that
# write replaced and who holds it, so the run, or a resume, drops it (``PaymentKeys.stored``).
REPLACED = "replaced_secret_ref"
REPLACED_CUSTODY = "replaced_secret_custody"
# In a record, from the moment it begins: who the command that began it keeps the key with, which is the
# kind of command it is. ``secret_store``: ``allot`` or ``rotate_payment_key``. ``work_engine``: their
# delivering twins.
BEGUN_FOR = "begun_for"
_DELIVERING = {"allot": "allot_for_delivery", "rotate_payment_key": "rotate_for_delivery"}
KEEPS = {"secret_store": "stores the key in the engine's secret store", "work_engine": "hands the key over"}


@dataclass(frozen=True)
class HeldSecret:
    """A stored secret's reference and who holds it: the two travel together."""

    ref: SecretRef
    custody: CredentialCustody


def recorded_secret(run: RunningOperation) -> HeldSecret:
    """The secret a run recorded storing, with the custody recorded beside it."""
    return HeldSecret(SecretRef(ref=run.context["new_secret_ref"]), custody_of(run.context, NEW_CUSTODY))


def replacing(run: RunningOperation) -> dict[str, str]:
    """What a record notes of the copy a new one replaces: the secret it named until now, and its
    custody. Nothing for a record that named none."""
    if "new_secret_ref" not in run.context:
        return {}
    return {REPLACED: run.context["new_secret_ref"], REPLACED_CUSTODY: custody_of(run.context, NEW_CUSTODY)}


def noted_secrets(run: RunningOperation, *, ended: bool = False) -> list[HeldSecret]:
    """Every secret a record notes for the keys its command stored, each reference once: the copy a
    new one replaced, then its key's. A reference noted as both is its key's. With ``ended``, also the
    secrets a rotation's record notes for the keys it took the actor from: the ended one it wrote
    over (``superseded_secret_ref``), and the one it began from (``previous_secret_ref``)."""
    names = [(REPLACED, REPLACED_CUSTODY), ("new_secret_ref", NEW_CUSTODY)]
    if ended:
        names += [(SUPERSEDED, SUPERSEDED_CUSTODY), ("previous_secret_ref", PREVIOUS_CUSTODY)]
    noted = {
        run.context[name]: HeldSecret(SecretRef(ref=run.context[name]), custody_of(run.context, custody))
        for name, custody in names
        if name in run.context
    }
    return list(noted.values())


def custody_of(context: dict[str, Any], name: str) -> CredentialCustody:
    """A custody recorded in a ledger context. A record written before custody was recorded names none:
    every secret then was the configured store's."""
    value = context.get(name, "secret_store")
    for custody in CREDENTIAL_CUSTODIES:
        if value == custody:
            return custody
    raise ValueError(f"the operation record names an unknown credential custody {value!r}")


def command_of(held: OperationRecord, custody: CredentialCustody) -> str:
    """The name of the command of one kind that runs under ``held``'s ledger command."""
    return _DELIVERING.get(held.command, held.command) if custody == "work_engine" else held.command


def lost_rotation(actor_id: str, held: str) -> InvalidRequest:
    """The refusal of a rotation that another rotation of the same actor overtook (#115, C4)."""
    return InvalidRequest(
        f"another key rotation of actor {actor_id!r} finished after this one began: the actor holds key "
        f"{held!r} and this rotation's key is revoked. Rotate again under a new reference to replace it"
    )


def reference_no_database_keeps(command: str, handed_once: bool) -> SecretReferenceNotKept:
    """What a supplied ``SecretStore`` whose ``put`` returned a reference with a NUL or a lone surrogate
    comes to: HTTP 500, as when a supplied store raises an error of its own, and to the ledger an
    unknown outcome, never a refusal, since the provider has minted the key. An error of its own kind
    (Mike, 1 December 2026; it was a plain ``ValueError``), so that the REST service answers its text,
    which is the caller's only account of what to do next. The reference is not quoted, and no id is.

    The copy is deleted, so what comes next depends on the provider. Batteries replays the key to the
    repeat of the call that minted it: the same reference finishes once the store returns text. A
    payment clearinghouse handed the key over once (``handed_once``) and answers that repeat without
    it, so the key is lost and is replaced as a key that never arrived is (D87 point 1): by a revoke
    there and a new allotment, or, when ``command`` is a rotation, by another rotation."""
    failed = (
        "the secret store returned a reference the engine's records cannot keep: it has a NUL or a lone "
        "surrogate, and no such text is stored on every database. The copy stored under it was deleted "
        "again and nothing is noted"
    )
    if not handed_once:
        return SecretReferenceNotKept(
            f"{failed}. The payment provider has minted the key and replays it to a repeat: repeat this "
            "request, under the same operation_ref, once the store returns a reference that is text"
        )
    lost = (
        f"{failed}. The clearinghouse handed that key over once and keeps none, so the key is lost and "
        "no repeat of this operation_ref can finish. Once the store returns a reference that is text, "
    )
    if command == "rotate_payment_key":
        return SecretReferenceNotKept(
            f"{lost}rotate the payment key again, under a new operation_ref: the key this engine holds "
            "is ended at the clearinghouse"
        )
    return SecretReferenceNotKept(
        f"{lost}revoke the allocation at the clearinghouse, which returns what it has not spent to the "
        "grant, then allot again here under a new operation_ref"
    )
