"""ISS-27: the close a relayed socket ends with (``http/session_relay.py``), whatever code the app's own close
carried: the caller's server sends only a code a close frame may carry (Cursor, #229)."""

import pytest
from websockets.frames import Close

from livepeer_builder.http.session_relay import CLOSE_CODES, RelayPlan

SENT = [*range(0, 5100), 65535]


def test_every_code_an_app_closes_with_is_sent_as_one_a_close_frame_may_carry() -> None:
    for code in SENT:
        sent, reason = RelayPlan.close("app_closed", code)
        Close(sent, reason).check()  # websockets, which lpb serve runs on, raises on any other code
    assert RelayPlan.close("app_closed", 4001) == (4001, "app_closed")  # a private code is the app's own
    assert RelayPlan.close("app_closed", 1008) == (1008, "app_closed")


@pytest.mark.parametrize(
    ("code", "sent"),
    [(1005, 1000), (1006, 1011), (1015, 1011), (1004, 1011), (1016, 1011), (2999, 1011), (5000, 1011)],
)
def test_a_code_a_close_frame_cannot_carry_is_a_normal_close_or_the_servers_failure(
    code: int, sent: int
) -> None:
    assert RelayPlan.close("app_closed", code) == (sent, "app_closed")


def test_each_ending_has_a_code_a_close_frame_may_carry() -> None:
    for ending in CLOSE_CODES:
        Close(*RelayPlan.close(ending)).check()
