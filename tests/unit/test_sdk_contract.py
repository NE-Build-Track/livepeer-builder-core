"""The SDK pieces the engine still calls, and the ones it copied (D53).

The SDK ships no type information, so mypy cannot hold it to the adapters. These tests check that the SDK
functions the engine calls accept what it passes, and fail when the pinned SDK's own ``call_runner`` path
changes: adapters/runner_call.py and adapters/runner_price.py are the engine's copy of it, so every pin bump
reviews that copy.
"""

import hashlib
import inspect
from collections.abc import Callable
from typing import Any

import pytest
from livepeer_gateway import http, live_runner
from livepeer_gateway.remote_signer import (
    GetPaymentResponse,
    LivePaymentChallenge,
    LivePaymentSession,
    get_signer_info,
)

from livepeer_builder.adapters import runner_call, runner_price

COPIED_AT = "v1.1.0"
# The first 16 hex digits of each function's source sha256 at COPIED_AT. When one fails: read the SDK
# diff, carry what matters into adapters/runner_call.py or adapters/runner_price.py (_runner_payment_type,
# _pad_runner_price), then update the digest and COPIED_AT.
#
# 2017a80 -> v1.1.0 (11 December): call_runner gained the streamed-upload payment probe (#90, not
# used: the engine sends a buffered body), validate_url (#97, the engine pins runner origins itself
# in PaidRequest.__init__) and O2R reader refresh (#96, engine does not use the O2R path).
# http._open_request gained refuse_redirects and reader-writer cleanup; the engine's copy of the
# request path already refuses redirects. Nothing here changes what the engine's copy does.
COPIED = {
    "live_runner.call_runner": "7be05682e3d73ea4",
    "live_runner._parse_runner_payment_challenge": "379451580ba148b3",
    "live_runner._runner_payment_type": "19d390438f197d34",
    "live_runner._pad_runner_price": "6d9b23d21957da77",
    "live_runner._start_funding": "109226506dcb7277",
    "live_runner._stop_funding": "f518f7d17f4b7b83",
    "live_runner._is_json_content_type": "5e8dad829aed9d1f",
    "http._open_request": "1c30e83a33d5df4b",
    "http._request_parts": "9b572a482cc870b0",
}
_MODULES = {"live_runner": live_runner, "http": http}


def _accepts(function: Callable[..., Any], *keywords: str, positional: int = 0) -> bool:
    parameters = list(inspect.signature(function).parameters.values())
    names = {p.name for p in parameters if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)}
    takes_positional = [p for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return set(keywords) <= names and len(takes_positional) >= positional


@pytest.mark.parametrize("name", sorted(COPIED))
def test_the_copied_sdk_call_path_is_unchanged(name: str) -> None:
    module, function = name.split(".")
    source = inspect.getsource(getattr(_MODULES[module], function))
    digest = hashlib.sha256(source.encode()).hexdigest()[:16]
    assert digest == COPIED[name], (
        f"livepeer_gateway {name} changed since {COPIED_AT}: review the diff, update "
        "adapters/runner_call.py (or adapters/runner_price.py, for _runner_payment_type and _pad_runner_price) "
        "to match, then update its digest in this test"
    )


@pytest.mark.parametrize("module", [runner_call, runner_price], ids=lambda module: module.__name__)
def test_the_copy_keeps_the_sdk_s_mit_notice(module: Any) -> None:
    """MIT asks every copy of a substantial portion to carry the copyright and permission notice."""
    source = inspect.getsource(module)
    assert "Copyright (c) 2026 Livepeer Foundation" in source
    assert "The above copyright notice and this permission notice shall be included in all" in source


def test_the_copied_protocol_constants_match() -> None:
    # The engine pays only units livepeer/node's signer takes a ceiling in (checkMaxPrice): not the SDK's
    # "hour", which no orchestrator advertises (T23). Every other entry, and any the SDK adds, must match.
    signer_refuses = {"hour"}
    paid = {u: t for u, t in live_runner._RUNNER_PAYMENT_TYPES_BY_UNIT.items() if u not in signer_refuses}
    assert paid == runner_price.PAYMENT_TYPES_BY_UNIT
    assert runner_call.PAYER_ADDRESS_HEADER == live_runner._LIVE_RUNNER_PAYER_ADDRESS_HEADER


def test_the_signer_client_accepts_what_the_call_path_passes() -> None:
    assert _accepts(
        LivePaymentSession, "signer_headers", "type", "challenge", "app", "max_price", positional=1
    )
    assert _accepts(get_signer_info, positional=2)
    assert _accepts(LivePaymentChallenge, "payment_params", "manifest_id", "payment_url")
    assert {"payment", "seg_creds"} <= set(inspect.signature(GetPaymentResponse).parameters)
    for method in ("get_payment", "run_payments"):
        assert inspect.iscoroutinefunction(getattr(LivePaymentSession, method))
    assert isinstance(inspect.getattr_static(LivePaymentSession, "manifest_id"), property)
