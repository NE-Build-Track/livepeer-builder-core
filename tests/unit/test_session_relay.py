"""How a session's relayed WebSocket carries its start and end, in each ``LPB_SESSION_RELAY`` mode."""

import json
from typing import get_args
from uuid import uuid4

import pytest

from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import SessionEnding
from livepeer_builder.http.session_relay import CLOSE_CODES, RelayEnd, SessionRelayPlan

JOB, SESSION = uuid4(), uuid4()
ENDS: set[RelayEnd] = {*get_args(SessionEnding), "socket_closed"}


def _plan(mode: str) -> SessionRelayPlan:
    return SessionRelayPlan(mode=mode, job_id=JOB, session_id=SESSION)  # type: ignore[arg-type]


def test_the_default_is_the_accepted_engine_frames() -> None:
    assert EngineSettings().session_relay == "frames"


def test_verbatim_is_a_setting() -> None:
    assert EngineSettings.from_env({"LPB_SESSION_RELAY": "verbatim"}).session_relay == "verbatim"
    with pytest.raises(ValueError, match="session_relay"):
        EngineSettings.from_env({"LPB_SESSION_RELAY": "inject"})


def test_frames_mode_sends_start_and_end_frames_and_no_headers() -> None:
    plan = _plan("frames")
    assert plan.upgrade_headers() == []
    assert json.loads(plan.start_frame() or "") == {
        "type": "start",
        "job_id": str(JOB),
        "session_id": str(SESSION),
    }
    assert json.loads(plan.end_frame("idle") or "") == {"type": "end", "job_id": str(JOB), "reason": "idle"}


def test_verbatim_mode_adds_no_frame_and_starts_in_the_upgrade_headers() -> None:
    plan = _plan("verbatim")
    assert plan.start_frame() is None
    assert all(plan.end_frame(ended) is None for ended in ENDS)
    assert dict(plan.upgrade_headers()) == {
        b"livepeer-job-id": str(JOB).encode(),
        b"livepeer-session-id": str(SESSION).encode(),
    }


def test_every_ending_has_a_close_code() -> None:
    assert set(CLOSE_CODES) == ENDS
    for ended, code in CLOSE_CODES.items():
        assert code in (1000, 1001, 1011, 1012) or 4000 <= code <= 4999, ended


@pytest.mark.parametrize(
    ("ended", "expected"),
    [
        ("closed", (1000, "closed")),
        ("engine_stopped", (1001, "engine_stopped")),
        ("idle", (4001, "idle")),
        ("max_duration", (4002, "max_duration")),
        ("released", (4003, "released")),
        ("funding_stopped", (4004, "funding_stopped")),
    ],
)
def test_a_session_end_is_its_close_code_and_reason(ended: RelayEnd, expected: tuple[int, str]) -> None:
    assert SessionRelayPlan.close(ended, runner_code=1000, runner_reason="ignored") == expected


def test_a_runner_close_passes_its_code_and_reason_on() -> None:
    assert SessionRelayPlan.close("socket_closed", 4100, "model unloaded") == (4100, "model unloaded")
    assert SessionRelayPlan.close("socket_closed") == (1000, "socket_closed")


@pytest.mark.parametrize(("code", "sent"), [(1005, 1000), (1006, 1011), (1015, 1011)])
def test_a_close_code_that_cannot_be_sent_is_replaced(code: int, sent: int) -> None:
    assert SessionRelayPlan.close("socket_closed", code)[0] == sent


def test_a_long_runner_reason_is_clipped_to_a_close_frame() -> None:
    _, reason = SessionRelayPlan.close("socket_closed", 1000, "é" * 100)
    assert len(reason.encode()) <= 123
    assert reason == "é" * 61
