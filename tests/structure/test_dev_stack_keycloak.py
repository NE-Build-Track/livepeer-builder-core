"""The dev stack's identity provider (ISS-30): a Keycloak overlay the engine verifies tokens from.

It is not part of CI and cannot be started here, so this file holds what a start would show too late:
the engine's settings load with the overlay on; the realm gives the MCP host's client the endpoint's
resource as its only audience and REST's client REST's only, so neither token is taken at the other; the
MCP host's client is public, PKCE-only and called back where the README tells Claude Code to listen; the
issuer is one URL inside and outside Compose; the scopes are the ones the endpoint's metadata names; and
nothing secret is committed.

The files are read as text and JSON, as tests/structure/test_dev_stack.py reads the dev stack's.
"""

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from livepeer_builder import EngineSettings
from livepeer_builder.mcp_server.metadata import SCOPES

ROOT = Path(__file__).resolve().parents[2]
STACK = ROOT / "deploy" / "dev-stack"
OVERLAY = STACK / "keycloak"
VARIABLE = re.compile(r"\$\{(\w+)(?::[-?+][^}]*)?\}")
MCP_CLIENT = "claude-code"
REST_CLIENT = "rest-builder"


def overlay() -> str:
    return (OVERLAY / "compose.yaml").read_text()


def realm() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((OVERLAY / "realm-livepeer.json").read_text())
    return loaded


def client(client_id: str) -> dict[str, Any]:
    found = [entry for entry in realm()["clients"] if entry["clientId"] == client_id]
    assert len(found) == 1, f"the realm has no client {client_id}"
    return found[0]


def audience(scope: str) -> str:
    """The audience a client scope's audience mapper adds."""
    (entry,) = [entry for entry in realm()["clientScopes"] if entry["name"] == scope]
    (mapper,) = [
        mapper for mapper in entry["protocolMappers"] if mapper["protocolMapper"] == "oidc-audience-mapper"
    ]
    value: str = mapper["config"]["included.custom.audience"]
    return value


def audiences(client_id: str) -> set[str]:
    scopes = client(client_id)["defaultClientScopes"] + client(client_id)["optionalClientScopes"]
    return {audience(scope) for scope in scopes if scope.endswith("-audience")}


def example_env(folder: Path, name: str = ".env.example") -> dict[str, str]:
    """An example env file as Compose reads it: an unquoted value ends at a `` #`` comment."""
    lines = (folder / name).read_text().splitlines()
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    return {name: value.split(" #", 1)[0].strip() for name, value in pairs}


def engine_environment(tenant_id: str | None = "a-grant-id") -> dict[str, str]:
    """The engine's ``LPB_*`` settings as Compose would pass them: the engine's own example file, with the
    tenant's id added to it as the README says, then its compose file's, then the overlay's."""
    settings = example_env(STACK, "engine.env.example")
    if tenant_id is not None:
        settings["LPB_JWT_TENANT_ID"] = tenant_id
    base = (STACK / "compose.yaml").read_text()
    settings |= dict(re.findall(r"(LPB_\w+): (\S+)", base.split("\n  engine:\n", 1)[1].split("\n  ", 1)[0]))
    engine = overlay().split("\n  engine:\n", 1)[1]
    for name, value in re.findall(r"^      (LPB_\w+): (.*)$", engine, flags=re.M):
        assert not VARIABLE.search(value), (
            f"{name} is read from .env: the engine's settings are in engine.env"
        )
        settings[name] = value.split("  #")[0].strip().strip('"')
    return settings


def test_the_engine_loads_with_jwt_beside_its_keys_and_the_mcp_endpoint_on() -> None:
    settings = EngineSettings.from_env(engine_environment())
    assert settings.auth == ("jwt", "api_keys"), "Keycloak's tokens, and the engine's own lpk_ keys"
    assert settings.mcp and settings.mcp_resource == "http://localhost:8080/mcp"
    assert settings.jwt_tenant_id == "a-grant-id" and settings.jwt_tenant_claim is None
    assert settings.jwt_role_claim is None, "nobody is an admin by token here, as the README says"
    with pytest.raises(ValueError, match="LPB_JWT_TENANT_ID"):  # a start without the tenant's id refuses
        EngineSettings.from_env(engine_environment(tenant_id=None))
    assert 'echo "LPB_JWT_TENANT_ID=$TENANT" >> engine.env' in (OVERLAY / "README.md").read_text()
    published = re.search(r'"127\.0\.0\.1:(\d+):8080"', (STACK / "compose.yaml").read_text())
    assert published, "the dev stack publishes the engine on loopback"
    assert urlsplit(settings.mcp_resource).port == int(published.group(1)), (
        "LPB_MCP_RESOURCE is the endpoint's own URL, where Claude Code calls it"
    )


def test_each_client_gets_one_endpoints_audience_and_not_the_others() -> None:
    settings = EngineSettings.from_env(engine_environment())
    assert audiences(MCP_CLIENT) == {settings.mcp_resource}, (
        "the MCP host's token is for the MCP endpoint only: REST refuses it"
    )
    assert audiences(REST_CLIENT) == set(settings.jwt_audience), (
        "the REST client's token has REST's audience only: the MCP endpoint refuses it"
    )
    assert settings.mcp_resource not in settings.jwt_audience


def test_the_mcp_hosts_client_is_public_with_pkce_and_calls_back_where_claude_code_listens() -> None:
    mcp = client(MCP_CLIENT)
    assert mcp["publicClient"] and "secret" not in mcp
    assert (
        mcp["standardFlowEnabled"] and not mcp["implicitFlowEnabled"] and not mcp["directAccessGrantsEnabled"]
    )
    assert mcp["attributes"]["pkce.code.challenge.method"] == "S256"
    assert not mcp["fullScopeAllowed"], "the token's scopes come from its client scopes, gated by role"
    ports = {urlsplit(uri).port for uri in mcp["redirectUris"]}
    hosts = {urlsplit(uri).hostname for uri in mcp["redirectUris"]}
    assert hosts <= {"localhost", "127.0.0.1"} and len(ports) == 1, "one fixed loopback callback"
    readme = (OVERLAY / "README.md").read_text()
    added = re.search(r"claude mcp add .* --client-id (\S+) --callback-port (\d+)", readme)
    assert added and added.group(1) == MCP_CLIENT and {int(added.group(2))} == ports, (
        "the README's `claude mcp add` names the client and the port its redirect URI allows"
    )


def test_both_clients_issue_rfc_9068_tokens_with_the_scopes_the_metadata_names() -> None:
    settings = EngineSettings.from_env(engine_environment())
    for client_id in (MCP_CLIENT, REST_CLIENT):
        entry = client(client_id)
        assert entry["attributes"]["access.token.header.type.rfc9068"] == "true", "typ at+jwt"
        claimed = [mapper["config"]["claim.value"] for mapper in entry["protocolMappers"]]
        assert claimed == [client_id], "RFC 9068 asks for client_id in the access token"
        assigned = set(entry["defaultClientScopes"]) | set(entry["optionalClientScopes"])
        assert {settings.jwt_scope_prefix + scope for scope in SCOPES} <= assigned
    gated = {
        mapping["clientScope"] for mapping in realm()["scopeMappings"] if mapping["roles"] == ["builder"]
    }
    assert gated == set(SCOPES), "only the builder role may hold the tools' scopes"


def test_the_issuer_is_localhost_and_the_engine_reads_the_keys_at_the_alias() -> None:
    """Claude Code sends a token request over http only to localhost, 127.0.0.1 or ::1. Inside the
    engine's container localhost is the engine, so the keys are read at the container's alias."""
    settings = EngineSettings.from_env(engine_environment())
    assert settings.jwt_issuer == "http://localhost:8190/realms/livepeer"
    assert settings.jwt_jwks_url == (
        "http://keycloak.localhost:8190/realms/livepeer/protocol/openid-connect/certs"
    )
    text = overlay()
    assert "--hostname=http://localhost:8190" in text and "--http-port=8190" in text
    assert "aliases: [keycloak.localhost]" in text
    assert '"127.0.0.1:8190:8190"' in text


def test_keycloak_is_a_pinned_release_and_its_port_is_clear_of_the_other_projects() -> None:
    image = re.search(r"image: quay\.io/keycloak/keycloak:(\S+)", overlay())
    assert image and re.fullmatch(r"\d+\.\d+\.\d+", image.group(1)), "a release, never latest"
    taken: set[str] = set()
    for project in ("dev-stack", "clearinghouse", "enterprise"):
        folder = ROOT / "deploy" / project
        taken |= set(re.findall(r"127\.0\.0\.1:(\d+):", (folder / "compose.yaml").read_text()))
        example = folder / ".env.example"
        taken |= (
            set(re.findall(r"^\w+_PORT=(\d+)", example.read_text(), flags=re.M))
            if example.exists()
            else set()
        )
    published = re.findall(r'"127\.0\.0\.1:(\d+):\d+"', overlay())
    assert published and not set(published) & taken, f"Keycloak's host port is another project's: {published}"


def test_nothing_secret_is_committed() -> None:
    text = (OVERLAY / "realm-livepeer.json").read_text()
    for user in realm()["users"]:
        for credential in user.get("credentials", []):
            assert VARIABLE.fullmatch(credential["value"]), f"{user['username']}'s password is a placeholder"
    assert VARIABLE.fullmatch(client(REST_CLIENT)["secret"]), "the REST client's secret is a placeholder"
    placeholders = set(VARIABLE.findall(text))
    example = example_env(OVERLAY)
    assert placeholders <= set(example), "keycloak/.env.example names every placeholder the realm reads"
    assert all(example[name] == "" for name in placeholders), ".env.example holds no value for them"
    assert "path: keycloak/.env" in overlay()
