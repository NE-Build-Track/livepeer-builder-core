"""The dev stack starts and the engine can reach it.

The README states the Batteries permissions the engine needs, and they match what
``deploy/dev-stack/config/init-secrets.py`` writes; any deployment copies that list from the README.
The signer, discovery and Batteries listen where their callers call them, and every upstream source
the stack builds is a commit docs/references/upstream-baseline.md records.
"""

import ipaddress
import json
import re
import shutil
import socket
import subprocess
import threading
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STACK = ROOT / "deploy" / "dev-stack"
INIT_SECRETS = STACK / "config" / "init-secrets.py"
README = STACK / "README.md"
BASELINE = ROOT / "docs" / "references" / "upstream-baseline.md"


def _written(credential: str) -> set[str]:
    """The ``allow`` list init-secrets.py writes for one credential id."""
    block = INIT_SECRETS.read_text().split(f'id = "{credential}"', 1)[1].split("[[credentials]]", 1)[0]
    allow = block.split("allow = [", 1)[1].split("]", 1)[0]
    return set(re.findall(r'"([^"]+)"', allow))


def _documented(credential: str) -> set[str]:
    """The permissions on the README bullet that starts with this credential id."""
    text = README.read_text()
    item = text.split(f"  - `{credential}` (", 1)[1].split("\n  - ", 1)[0].split("\n- ", 1)[0]
    return set(re.findall(r"`([a-z_]+\.[a-z_*]+)`", item))


def test_the_readme_lists_the_engine_permissions_init_secrets_writes() -> None:
    for credential in ("builder-engine", "grant-desk"):
        written = _written(credential)
        assert written, f"init-secrets.py writes no allow list for {credential}"
        assert _documented(credential) == written, (
            f"deploy/dev-stack/README.md lists other {credential} permissions"
        )


def _host_port(bind: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]:
    host, _, port = bind.removeprefix("unsafe@").rpartition(":")
    return ipaddress.ip_address(host.strip("[]")), int(port)


def _engine_url_port(text: str, setting: str, host: str) -> int:
    match = re.search(rf"{setting}[=:]\s*http://{host}:(\d+)", text)
    assert match, f"{setting} does not point at {host}"
    return int(match.group(1))


def test_the_signer_and_discovery_listen_where_the_engine_calls_them() -> None:
    """livepeer/node (boa v1.0.4 at f45d83f, v1.0.5 at eee09c4) refuses a non-loopback bind without
    ``unsafe@`` and exits. The engine calls both over the compose network, so neither may listen on
    loopback. Their metrics stay on loopback: those ports are not published."""
    engine_calls = {
        "signer": _engine_url_port(
            (STACK / "engine.env.example").read_text(), "LPB_SIGNER_URL", "clearinghouse"
        ),
        "discovery": _engine_url_port((STACK / "compose.yaml").read_text(), "LPB_DISCOVERY_URL", "discovery"),
    }
    for name, port in engine_calls.items():
        config = tomllib.loads((STACK / "config" / f"{name}.toml").read_text())
        listen, metrics = config["Listen"], config["MetricsListen"]
        assert listen.startswith("unsafe@"), f"{name}.toml Listen {listen!r} needs the unsafe@ prefix"
        host, listen_port = _host_port(listen)
        assert not host.is_loopback, f"{name}.toml Listen {listen!r} is loopback; the engine cannot reach it"
        assert listen_port == port, f"{name}.toml listens on {listen_port}; the engine calls {port}"
        assert _host_port(metrics)[0].is_loopback, (
            f"{name}.toml MetricsListen {metrics!r} must stay on loopback"
        )


def _service(compose: str, name: str) -> str:
    """The block of one compose service."""
    return re.split(r"\n(?=  [\w-]+:)", compose.split(f"\n  {name}:", 1)[1], maxsplit=1)[0]


def test_a_service_that_reads_an_owner_only_secret_runs_as_root() -> None:
    """``secrets/`` is owner-only on the host (init-secrets.py writes mode 0600), and the signer's image
    runs as its own user, which could not read it."""
    block = _service((STACK / "compose.yaml").read_text(), "signer")
    assert "/run/secrets" in block, "the signer reads no secret; this check is stale"
    assert 'user: "0:0"' in block, "the signer cannot read its owner-only secret"


def test_discovery_reads_its_settings_in_a_clone_only_its_owner_reads() -> None:
    """#385. ``git clone`` under ``umask 077`` makes ``config/discovery.toml`` owner-only. The image's own user
    could not read it: discovery stopped, and with it the engine and the signer."""
    block = _service((STACK / "compose.yaml").read_text(), "discovery")
    assert "./config/discovery.toml:" in block, "discovery reads no file of the clone; this check is stale"
    assert 'user: "0:0"' in block, "discovery cannot read an owner-only config/discovery.toml"


def test_onchain_discoverys_rpc_url_comes_from_env_not_the_command_line() -> None:
    """The RPC URL carries a provider key. onchain-discovery reads it from its environment, interpolated
    from .env, never from an argument, which the process list and compose.yaml would show."""
    block = _service((STACK / "compose.yaml").read_text(), "onchain-discovery")
    assert "LIVEPEER_ONCHAIN_DISCOVERY_RPC_URL: ${LIVEPEER_ONCHAIN_DISCOVERY_RPC_URL" in block
    assert "--rpc-url" not in block, "onchain-discovery takes the RPC URL as an argument"
    assert "LIVEPEER_ONCHAIN_DISCOVERY_RPC_URL=" in (STACK / ".env.example").read_text()


def test_the_engine_s_settings_are_a_file_of_its_own() -> None:
    """Reviews of #106 and #347. The engine is handed ``engine.env`` and nothing of ``.env``, where the RPC
    URL is. Its settings are not read from ``.env`` by Compose either: Compose takes a variable exported in
    the shell before the one in ``.env``, so another project's ``LPB_SECRET_KEY`` in that shell would start
    the engine with a key that reads none of its stored credentials."""
    block = _service((STACK / "compose.yaml").read_text(), "engine")
    assert "env_file: [engine.env]" in block, "the engine's env_file is engine.env, and only that"
    assert "${LPB_" not in block, (
        "name the setting in engine.env.example: a shell variable would replace ${LPB_...}"
    )
    compose_s, engine_s = (STACK / ".env.example").read_text(), (STACK / "engine.env.example").read_text()
    assert not re.search(r"^LPB_", compose_s, re.M), (
        ".env.example holds an engine setting: move it to engine.env.example"
    )
    assert "RPC_URL" not in engine_s, "engine.env.example holds the RPC URL: the engine never reads it"
    overlay = _service((STACK / "keycloak" / "compose.yaml").read_text(), "engine")
    assert "${LPB_" not in overlay, (
        "the Keycloak overlay reads an engine setting from .env: it belongs in engine.env"
    )
    for ignore in (".gitignore", ".dockerignore"):
        assert "deploy/dev-stack/engine.env" in (ROOT / ignore).read_text().splitlines(), (
            f"{ignore} lacks engine.env"
        )


def _keycloak_is_healthy(answer: bytes | None) -> bool:
    """Runs the Keycloak overlay's healthcheck, as written in its compose.yaml, against a listener that
    sends ``answer`` to whatever it is asked; with None, against a port nothing listens on."""
    overlay = (STACK / "keycloak" / "compose.yaml").read_text()
    found = re.search(r'^      test: \[CMD-SHELL, ("(?:[^"\\]|\\.)*")\]$', overlay, flags=re.M)
    assert found, "the Keycloak overlay's healthcheck is one CMD-SHELL line"
    command = json.loads(found.group(1))  # YAML's double-quoted escapes here are JSON's
    assert "$" not in command, "Compose reads a $ in the command as a variable of its own: write $$"
    assert "/dev/tcp/127.0.0.1/9000" in command, "Keycloak's management port, where /health/ready is"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        if answer is not None:
            listener.listen()

            def serve() -> None:
                peer, _ = listener.accept()
                with peer:
                    asked = b""
                    while not asked.endswith(
                        b"\r\n\r\n"
                    ):  # the whole request: closing on unread bytes resets
                        asked += peer.recv(4096)
                    assert asked == b"GET /health/ready HTTP/1.0\r\n\r\n"
                    peer.sendall(answer)
                    peer.shutdown(socket.SHUT_WR)
                    while peer.recv(4096):  # until the check closes its end
                        pass

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
        ran = subprocess.run(  # noqa: S603 - the command is this repository's own, read from its file
            [shutil.which("bash") or "bash", "-c", command.replace("127.0.0.1/9000", f"127.0.0.1/{port}")],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if answer is not None:
            thread.join(timeout=10)
    return ran.returncode == 0


def _answer(status: str, body: str) -> bytes:
    head = f"HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {len(body)}\r\n\r\n"
    return (head + body).encode()


@pytest.mark.skipif(shutil.which("bash") is None, reason="the healthcheck is a bash command")
def test_keycloak_is_healthy_only_when_it_answers_200() -> None:
    """Review of #106. The engine waits for ``service_healthy``. The check looked for ``UP`` anywhere in
    the answer, and a 503 names each check that passed as ``UP`` beside the one that failed, so the engine
    could start before Keycloak took requests. It reads the status line now."""
    ready = '{"status": "UP", "checks": []}'
    starting = '{"status": "DOWN", "checks": [{"name": "Keycloak database connections", "status": "UP"}]}'
    assert _keycloak_is_healthy(_answer("200 OK", ready))
    assert not _keycloak_is_healthy(_answer("503 Service Unavailable", starting)), (
        "a 503 that names a check as UP counts as healthy"
    )
    assert not _keycloak_is_healthy(_answer("503 Service Unavailable", "HTTP/1.1 200 is not this answer's"))
    assert not _keycloak_is_healthy(None), "nothing listens on the port"


def test_only_discovery_reaches_onchain_discovery() -> None:
    """onchain-discovery shares discovery's network namespace and binds its loopback. node refuses a
    loopback source unless it is granted, so discovery lists that address and grants exactly it."""
    block = _service((STACK / "compose.yaml").read_text(), "onchain-discovery")
    assert "network_mode: service:discovery" in block, "onchain-discovery is not in discovery's namespace"
    listen = re.search(r"--listen=(\S+)", block)
    assert listen, "onchain-discovery starts without --listen"
    host, port = _host_port(listen.group(1))
    assert host.is_loopback, f"onchain-discovery listens on {listen.group(1)!r}; keep it on loopback"
    config = tomllib.loads((STACK / "config" / "discovery.toml").read_text())
    assert f"http://{host}:{port}" in config["Nodes"], "discovery.toml does not poll onchain-discovery"
    assert config["Grants"] == [f"{host}:{port}"], (
        "discovery.toml grants more, or other, than onchain-discovery"
    )


def _batteries_bind(bind: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]:
    """Batteries (boa.HTTPBind) reads ``:port`` as loopback."""
    return _host_port(f"127.0.0.1{bind}" if bind.startswith(":") else bind)


def test_batteries_listens_where_the_engine_and_signer_call_it() -> None:
    """Clearinghouse v0.0.3 (boa.HTTPBind, clearinghouse-batteries#44) removed ``UnsafeHTTPBind``; it
    ignores the key, and exits on a non-loopback bind without ``unsafe@`` on that address. The
    engine calls the management API over the compose network; the signer shares Batteries' network
    namespace and calls the webhook on loopback, so the webhook stays there."""
    config = tomllib.loads((STACK / "config" / "clearinghouse.toml").read_text())
    assert "UnsafeHTTPBind" not in config, (
        "clearinghouse.toml sets UnsafeHTTPBind, which Batteries v0.0.3 removed; "
        "prefix the non-loopback bind with unsafe@ instead"
    )
    management = config["EnableManagementAPI"]
    assert management.startswith("unsafe@"), f"EnableManagementAPI {management!r} needs the unsafe@ prefix"
    host, port = _batteries_bind(management)
    assert not host.is_loopback, f"EnableManagementAPI {management!r} is loopback; the engine cannot reach it"
    engine_port = _engine_url_port(
        (STACK / "engine.env.example").read_text(), "LPB_BATTERIES_URL", "clearinghouse"
    )
    assert port == engine_port, f"the management API listens on {port}; the engine calls {engine_port}"

    webhook = config["EnableAuthWebhook"]
    host, port = _batteries_bind(webhook)
    assert host.is_loopback, f"EnableAuthWebhook {webhook!r} must stay on loopback (only the signer calls it)"
    signer_calls = re.search(r'"webhook-url": "http://127\.0\.0\.1:(\d+)/', INIT_SECRETS.read_text())
    assert signer_calls, "init-secrets.py writes no loopback webhook-url for the signer"
    assert port == int(signer_calls.group(1)), (
        f"the webhook listens on {port}; the signer calls {signer_calls.group(1)}"
    )


def test_every_upstream_source_is_a_baseline_commit() -> None:
    """Each git build context in compose.yaml is pinned to a full commit listed in upstream-baseline.md,
    and its image tag names that commit, so a pin bump moves the source, the tag and the record together."""
    compose = (STACK / "compose.yaml").read_text()
    baseline = BASELINE.read_text()
    pins = re.findall(r"image: \S+:(\S+)\n\s+build:\n\s+context: https://github\.com/\S+\.git#(\S+)", compose)
    assert pins, "compose.yaml builds no upstream source from a pinned git context"
    for tag, commit in pins:
        assert re.fullmatch(r"[0-9a-f]{40}", commit), f"compose.yaml pins {commit!r}; use the full commit"
        assert commit.startswith(tag), f"image tag {tag!r} does not name the commit it builds ({commit})"
        assert commit in baseline, f"compose.yaml builds {commit}, which upstream-baseline.md does not record"
