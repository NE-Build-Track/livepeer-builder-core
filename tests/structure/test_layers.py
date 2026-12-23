"""Architecture invariants, enforced mechanically (ARCHITECTURE.md#layers).

Failures explain how to fix the violation, so an agent can repair it without asking.
"""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "livepeer_builder"

# layer -> layers it may import (itself is always allowed)
ALLOWED: dict[str, set[str]] = {
    "utils": set(),
    "contracts": set(),
    "errors": {"contracts"},
    # how an error answers a caller: the RFC 9457 problem every adapter sends (ISS-29, ISS-30)
    "problems": {"contracts", "errors"},
    "protocols": {"contracts", "errors"},
    "api": {"contracts", "errors", "protocols"},
    "config": {"contracts", "errors"},
    "services": {"contracts", "errors", "protocols", "config", "utils"},
    "store": {"contracts", "errors", "protocols", "config", "utils"},
    "adapters": {"contracts", "errors", "protocols", "config", "utils"},
    # make_engine builds a real engine, so testing may import what runtime does
    "testing": {
        "contracts",
        "errors",
        "protocols",
        "api",
        "utils",
        "config",
        "runtime",
        "store",
        "adapters",
        "services",
    },
    "runtime": {
        "contracts",
        "errors",
        "protocols",
        "api",
        "config",
        "utils",
        "services",
        "store",
        "adapters",
    },
    "http": {"contracts", "errors", "problems", "api", "runtime", "config", "mcp_server"},
    # the MCP adapter (ISS-30) is a second transport over the same facade: no runtime, services or store
    "mcp_server": {"contracts", "errors", "problems", "api", "config"},
    "entry": {"*"},
}

# third-party package -> the only modules (path prefixes under src/livepeer_builder) that may import it
CONFINED: dict[str, tuple[str, ...]] = {
    # adapters/signer_failures.py is runner_call's reading of the SDK's signer errors (D58), and
    # adapters/payment_events.py turns them into the engine's
    "livepeer_gateway": (
        "adapters/sdk.py",
        "adapters/runner_call.py",
        "adapters/payment_events.py",
        "adapters/signer_failures.py",
        "adapters/signer_state.py",
    ),
    # adapters/reservation.py is the engine's reserve and stop of a persistent runner (ISS-27);
    # adapters/payment_events.py is runner_call's account of a call's network failures
    "aiohttp": (
        "adapters/runner_call.py",
        "adapters/payment_events.py",
        "adapters/signer_failures.py",
        "adapters/reservation.py",
        "adapters/session_keepalive.py",  # a session's keepalive through its proxy (ISS-27)
    ),
    # The engine keeps a runner URL only when aiohttp's parser connects to the host it names: the rule is
    # contracts/discovery.py's, so the reader and the discovery service ask one function (#158). A runner
    # call's address is handed to aiohttp as built, so yarl cannot re-normalize it (#113, C3).
    "yarl": ("contracts/discovery.py", "adapters/runner_address.py"),
    "publicsuffixlist": ("adapters/runner_address.py",),
    # sdk.py fetches /discovery itself so price_usd stays a Decimal (livepeer-python-gateway#88).
    # adapters/clearinghouse_wire.py is the one module that calls a payment clearinghouse's routes (#168).
    "httpx": (
        "adapters/batteries.py",
        "adapters/jwt.py",
        "adapters/sdk.py",
        "adapters/clearinghouse_wire.py",
        "adapters/payment_probes.py",  # `lpb payments check`: GET requests only
    ),
    "jwt": ("adapters/jwt.py",),
    "cryptography": ("adapters/secrets.py",),
    "sqlalchemy": ("store/",),
    "alembic": ("store/",),
    "asyncpg": ("store/",),
    "aiosqlite": ("store/",),
    "fastapi": ("http/",),
    "starlette": ("http/",),
    "uvicorn": ("http/server.py",),
    "mcp": ("mcp_server/",),
    "mcp_types": ("mcp_server/",),
}
# DI containers are allowed nowhere: the engine is wired by hand in runtime/assembly.py (decision 1 in
# docs/exec-plans/active/dependency-injection-refactor.md).
CONTAINERS = (
    "dishka",
    "dependency_injector",
    "wireup",
    "punq",
    "lagom",
    "kink",
    "svcs",
    "injector",
    "that_depends",
)
CONFINED.update(dict.fromkeys(CONTAINERS, ()))

REMEDIATION = {
    "services": "Services reach persistence and the network only through protocols in livepeer_builder.protocols.",
    "store": "The store implements protocols; it must not call services or adapters.",
    "adapters": "Adapters implement protocols; business rules belong in services.",
    "protocols": "Protocols describe interfaces with contract types only.",
    "contracts": "Contracts are the bottom layer and import nothing else in the package.",
    "http": "The HTTP layer calls BuilderEngine (runtime); it never reaches services or stores directly.",
    "testing": "Fakes implement protocols with contract types; they must not depend on implementations.",
    "mcp_server": "The MCP adapter calls the EngineApi facade only, like http/; mount it from http/mcp.py.",
}


def layer_of(path: Path) -> str:
    relative = path.relative_to(SRC)
    head = relative.parts[0]
    if head in ("cli.py", "docs_gen.py", "docs_diagrams.py", "__init__.py"):
        return "entry"
    return head.removesuffix(".py")


def module_files() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


def imports_of(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text())
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(alias.name, node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.module, node.lineno))
    return found


@pytest.mark.parametrize("path", module_files(), ids=lambda p: str(p.relative_to(SRC)))
def test_layer_edges(path: Path) -> None:
    layer = layer_of(path)
    allowed = ALLOWED[layer]
    if "*" in allowed:
        return
    for module, line in imports_of(path):
        if not module.startswith("livepeer_builder."):
            continue
        target = module.split(".")[1]
        target_layer = "entry" if target in ("cli", "docs_gen", "docs_diagrams") else target
        if target_layer == layer or target_layer in allowed:
            continue
        pytest.fail(
            f"{path.relative_to(SRC)}:{line} imports {module} ({layer} -> {target_layer} is not an allowed edge). "
            f"{REMEDIATION.get(layer, '')} See ARCHITECTURE.md#layers."
        )


@pytest.mark.parametrize("path", module_files(), ids=lambda p: str(p.relative_to(SRC)))
def test_third_party_packages_are_confined(path: Path) -> None:
    relative = path.relative_to(SRC).as_posix()
    for module, line in imports_of(path):
        package = module.split(".")[0]
        homes = CONFINED.get(package)
        if homes is None or any(relative.startswith(home) for home in homes):
            continue
        if package == "fastapi" and relative == "cli.py":
            continue
        if not homes:
            pytest.fail(
                f"{relative}:{line} imports {package}, a DI container. The engine is wired by hand: supply "
                "or decorate parts through EngineSupply and BuilderEngine.create (decision 1)."
            )
        pytest.fail(
            f"{relative}:{line} imports {package}, which is confined to {homes}. Wrap it behind a protocol "
            f"and implement that protocol in the owning module (ARCHITECTURE.md#third-party-boundaries)."
        )
