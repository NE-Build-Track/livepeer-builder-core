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
from livepeer_gateway import http, live_runner, selection
from livepeer_gateway.remote_signer import (
    GetPaymentResponse,
    LivePaymentChallenge,
    LivePaymentSession,
    get_signer_info,
)

from livepeer_builder.adapters import reservation, runner_call, runner_price

COPIED_AT = "v1.1.0"
# The first 16 hex digits of each function's source sha256 at COPIED_AT. When one fails: read the SDK
# diff, carry what matters into adapters/runner_call.py or adapters/runner_price.py (_runner_payment_type,
# _pad_runner_price), then update the digest and COPIED_AT.
#
# 7dc2a07 -> v1.1.0 (11 December; #96, #97 and the release): call_runner and stop_runner_session gained
# an optional validate_url (#97) that refuses redirects; the engine pins runner origins itself in
# PaidRequest.__init__, and its own runner call and session stop already send allow_redirects=False.
# http._open_request gained refuse_redirects for that path. #96 refreshes the O2R reader, which the
# engine does not use. Nothing here changes what the engine's copies do.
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
    # adapters/reservation.py reads a reserve answer and stops a session as these two do (ISS-27)
    "selection.reserve_session": "5ef5282fa64ea840",
    "live_runner.stop_runner_session": "43f7214cccc74ac0",
}
_MODULES = {"live_runner": live_runner, "http": http, "selection": selection}


# How a renewal reaches the signer. The engine counts signings in its own ``get_payment``
# (adapters/signer_state.py), so a funding loop that signs some other way would pay without being counted.
COUNTED = {
    "run_payments": "b435d9d0796de7cc",
    "send_payment": "0691fa003fc1089d",
    "_send_payment": "ff051edd6b3105ff",
    "get_payment": "6342871b114cb48c",
    "_payment_request": "fc3327824f1ce8af",
}


@pytest.mark.parametrize("name", sorted(COUNTED))
def test_every_signing_still_goes_through_get_payment_and_keeps_the_state(name: str) -> None:
    source = inspect.getsource(getattr(LivePaymentSession, name))
    assert hashlib.sha256(source.encode()).hexdigest()[:16] == COUNTED[name], (
        f"LivePaymentSession.{name} changed since {COPIED_AT}: check that each renewal still calls "
        "self.get_payment when no validate_url is given, and that the signer's answer is kept in _state, "
        "then update its digest. CountedPaymentSession (adapters/signer_state.py) relies on both"
    )


def test_the_engine_gives_the_sdk_no_validate_url() -> None:
    """With one, the funding loop signs past ``get_payment``, and no renewal would be counted."""
    assert "validate_url=" not in inspect.getsource(runner_call)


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
        "adapters/runner_call.py (or adapters/runner_price.py, for _runner_payment_type and _pad_runner_price; "
        "adapters/reservation.py, for reserve_session and stop_runner_session) "
        "to match, then update its digest in this test"
    )


@pytest.mark.parametrize(
    "module", [runner_call, runner_price, reservation], ids=lambda module: module.__name__
)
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
