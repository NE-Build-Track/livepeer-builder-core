# livepeer-builder

The shared builder engine for Livepeer. It discovers capabilities, runs paid jobs through the
Python gateway SDK, controls access, and reports network cost. Use it in two ways:

- **Embed it** in your Python backend.
- **Run it as a REST service** with `lpb serve`, optionally with an MCP endpoint beside it.

Retail pricing, customer accounts and billing stay in your application. The engine reports
wholesale **network** cost and classifies every charge, so you can reconcile what you bill.

> Status: the current release is **v0.5.0** (`livepeer-builder` 0.5.0 on PyPI). M4 closed on 20 December
> 2026, and M5, the documentation and the final release, is open (Cloud SPE Build Track). The builder journey
> works end to end: access, discovery, paid jobs, history and network-cost reports, in both payment
> configurations, with async jobs, persistent sessions and the events feed. An engine whose supplied store or
> transport cannot keep one of those three answers `501` for it.
> See [docs/PLANS.md](docs/PLANS.md).

## Start here

To find out whether the engine fits your need, read [the overview](docs/guides/overview.md): what it does, what it costs
and where its limits are. An AI agent that helps someone with it starts at
[the page for agents](docs/guides/for-agents.md). Otherwise:

1. [Choose an integration](docs/guides/choosing-an-integration.md): a service, or embedded in your Python backend.
2. [Install the engine](docs/guides/install.md).
3. [Set up payments](docs/guides/payments-setup.md): your own wallet, or a payment clearinghouse.
4. [Manage tenants, budgets and keys](docs/guides/administration.md), and
   [let people sign in with your identity provider](docs/guides/enterprise-sign-in.md).
5. [Operate the engine](docs/guides/operations.md): watch it, back it up, upgrade it.

## Install

```sh
uv sync --all-extras          # development
pip install "livepeer-builder[server]"            # REST service
pip install "livepeer-builder[server,postgres]"   # optional PostgreSQL store
pip install "livepeer-builder[mcp]"               # REST service with the MCP endpoint (LPB_MCP=true)
```

The engine installs the SDK from PyPI: `livepeer-gateway>=1.1.0,<1.2` (see
[docs/references/upstream-baseline.md](docs/references/upstream-baseline.md)).

## Embed it

Your backend authenticates users and calls the engine in-process. Full walkthrough:
[docs/guides/embedded-mode.md](docs/guides/embedded-mode.md).

<!-- example: tests/unit/test_readme_example.py#quick-start -->
```python
from livepeer_builder import (
    ActorContext,
    BuilderEngine,
    Decorate,
    EngineSettings,
    EngineSupply,
    JobCost,
    JobRequest,
)


async def quick_start(
    settings: EngineSettings, supply: EngineSupply | None = None, decorate: Decorate | None = None
) -> JobCost:
    """Run one paid job for a customer and read what it cost. ``supply`` replaces parts and ``decorate`` wraps them."""
    settings.require_discovery_url()  # an engine does not start without it: refuse before the database is opened
    async with await BuilderEngine.create(settings, supply=supply, decorate=decorate) as engine:
        actor = ActorContext(
            actor_id="customer-42",
            permissions=frozenset({"discover", "jobs.run", "jobs.read", "costs.read"}),
        )
        job = JobRequest(app="livepeer-example/echo", path="/echo", payload={"x": 1})
        result = await engine.jobs.run(actor, job)
        return await engine.costs.for_job(actor, result.job.id)  # "pending" until Batteries reports it
```

Run it with `asyncio.run(quick_start(EngineSettings.from_env()))`. `async with` starts the engine and
stops it, closing what it opened. `create` opens the database and migrates it, so the address the
engine needs to start is asked for first. This block is tested (`tests/unit/test_readme_example.py`).

The customer needs an allocation before its first job: an admin allots one, once
([embedded-mode.md](docs/guides/embedded-mode.md#3-allot-before-paid-work)). A job for an actor
with no allocation fails `not_provisioned`, and nothing is paid.

## Run the service

```sh
export LPB_DATABASE_URL=sqlite+aiosqlite:///./livepeer-builder.db
export LPB_DISCOVERY_URL=http://discovery:8939/discovery
export LPB_SIGNER_URL=https://signer.example LPB_BATTERIES_URL=https://batteries.example
export LPB_BATTERIES_TOKEN=... LPB_SECRET_KEY="$(uv run lpb gen-secret-key)"
export LPB_BATTERIES_GRANTS_TOKEN=...     # optional: turns on the tenant desk (onboard and list tenants)
uv run lpb migrate
uv run lpb bootstrap-admin   # prints the first admin key once
uv run lpb serve
```

Configuration, backup/restore and retention are covered in
[docs/RELIABILITY.md](docs/RELIABILITY.md). Credentials and trust boundaries are covered in
[docs/SECURITY.md](docs/SECURITY.md).

## Develop

See [AGENTS.md](AGENTS.md) for the repository map and commands, and
[ARCHITECTURE.md](ARCHITECTURE.md) for the layers. To run a real node stack locally, see
[deploy/dev-stack](deploy/dev-stack/README.md); for a payment clearinghouse and an enterprise that uses
it, see [deploy/](deploy/README.md). This repository does not deploy.

## License

MIT. See [LICENSE](LICENSE).
