"""``bare`` keeps an error's kind and words, and drops the words that may quote what the request carried
(review of #106)."""

import asyncio
import contextlib
import socket
import threading

import httpx
import pytest

from livepeer_builder.adapters.clean_errors import bare

TOKEN = "lpk_not_to_be_seen"


def test_an_illegal_header_value_is_not_quoted_back() -> None:
    """h11 refuses a header value with a control character and quotes the whole value in its words, so a
    credential read with a stray newline would reach the log."""
    error = httpx.LocalProtocolError(f"Illegal header value b'Bearer {TOKEN}\\n'")
    clean = bare(error)
    assert type(clean) is httpx.LocalProtocolError
    assert TOKEN not in str(clean)
    assert "left out" in str(clean)


def test_any_other_error_keeps_its_words() -> None:
    clean = bare(httpx.ConnectError("All connection attempts failed"))
    assert (type(clean), str(clean)) == (httpx.ConnectError, "All connection attempts failed")


async def test_a_request_with_a_malformed_credential_leaves_no_trace_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As the discovery reader and the clearinghouse wire send it: the client's own error, made bare. The
    client takes no proxy from the environment, so the request reaches the socket here whatever the
    machine sets, and the listener gives up in time to be joined before its socket closes."""
    refusing = socket.socket()  # bound and never listening: a proxy the environment names, refusing
    refusing.bind(("127.0.0.1", 0))
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{refusing.getsockname()[1]}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    listening.listen(1)
    listening.settimeout(5)

    def accept() -> None:
        with contextlib.suppress(OSError):  # a timeout too: nothing connected
            connection, _ = listening.accept()
            connection.close()

    listener = threading.Thread(target=accept, daemon=True)
    listener.start()
    port = listening.getsockname()[1]
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            with pytest.raises(httpx.LocalProtocolError) as raised:
                await client.get(
                    f"http://127.0.0.1:{port}/", headers={"Authorization": f"Bearer {TOKEN}\n"}, timeout=5
                )
    finally:
        listener.join()
        listening.close()
        refusing.close()
    assert TOKEN in str(raised.value)  # what the client says, before it is made bare
    clean = bare(raised.value)
    assert TOKEN not in str(clean) and TOKEN not in repr(clean)
    if raised.value.__cause__ is not None:
        assert TOKEN not in str(bare(raised.value.__cause__))
    await asyncio.sleep(0)
