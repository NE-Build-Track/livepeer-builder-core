"""Wire the optional delivery service to the worker's durable records and scoped funding port."""

from typing import TYPE_CHECKING

from livepeer_builder.config import EngineSettings
from livepeer_builder.protocols.delivery import DeliveryRepo
from livepeer_builder.services.allocation_funding import AllocationFunding
from livepeer_builder.services.delivery import DeliveryCredits

if TYPE_CHECKING:
    from livepeer_builder.runtime.assembly import EngineParts


def delivery_for(settings: EngineSettings, parts: "EngineParts") -> DeliveryCredits | None:
    if not settings.runs_jobs or not settings.delivery_credit_back:
        return None
    if not isinstance(parts.store, DeliveryRepo) or parts.allocation_manager is None:
        raise ValueError("delivery credit-back needs a durable delivery store and an allocation manager")
    return DeliveryCredits(
        parts.store,
        AllocationFunding(parts.store, parts.allocation_manager),
        parts.clock,
        parts.policy,
        settings.delivery_timeout_s,
        application_confirmation=settings.delivery_confirmation == "application",
    )
