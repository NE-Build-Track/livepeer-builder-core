# AGENTS.md

This file is a **map**, not a manual. Read the linked documents when a task touches them.

## What this repository is

`livepeer-builder` is the shared, noncommercial **builder engine** for Livepeer. Applications either
import it (in-process) or run it as a REST service. It does discovery, paid job execution, access
control and network-cost reporting. Retail pricing, customers and billing stay in each enterprise
application. Delivery track: Cloud SPE Build Track. Its last milestone, M5, closed on 24 December 2026.

**If you were asked to use, install or operate the engine, and not to change this code,** read
[docs/guides/for-agents.md](docs/guides/for-agents.md) instead.

## Start here

| You need | Read |
| --- | --- |
| The layers, and what may import what | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Component, topology, sequence and state diagrams | [docs/design-docs/architecture-diagrams.md](docs/design-docs/architecture-diagrams.md) |
| The data model and every table | [docs/generated/db-schema.md](docs/generated/db-schema.md) |
| How an enterprise replaces the defaults (interfaces, class diagrams) | [docs/design-docs/extending-the-engine.md](docs/design-docs/extending-the-engine.md) |
| How people install, use and operate the engine | [docs/guides/index.md](docs/guides/index.md) |
| What we are building and why (scope, boundary) | [docs/product-specs/build-track-baseline.md](docs/product-specs/build-track-baseline.md) |
| Milestones, tickets, and the checks behind each milestone | [docs/product-specs/milestones.md](docs/product-specs/milestones.md), [m2-traceability.md](docs/product-specs/m2-traceability.md), [m3-traceability.md](docs/product-specs/m3-traceability.md), [m4-traceability.md](docs/product-specs/m4-traceability.md) |
| The rules every change follows | [docs/design-docs/core-beliefs.md](docs/design-docs/core-beliefs.md) |
| What a public contract promises | [docs/contracts/index.md](docs/contracts/index.md) |
| Why something was decided | [docs/design-docs/m2-decisions.md](docs/design-docs/m2-decisions.md), [m3-decisions.md](docs/design-docs/m3-decisions.md), [m4-decisions.md](docs/design-docs/m4-decisions.md), [m5-decisions.md](docs/design-docs/m5-decisions.md) |
| What to work on, and its acceptance | [docs/exec-plans/active/](docs/exec-plans/active/) and [docs/PLANS.md](docs/PLANS.md) |
| Known gaps and shortcuts | [docs/exec-plans/tech-debt-tracker.md](docs/exec-plans/tech-debt-tracker.md) |
| Upstream repos, pins, wire formats, glossary | [docs/references/index.md](docs/references/index.md) |
| Operating, configuring, backing up | [docs/RELIABILITY.md](docs/RELIABILITY.md) |
| Secrets, credentials, trust boundaries | [docs/SECURITY.md](docs/SECURITY.md) |
| How healthy each area is | [docs/QUALITY_SCORE.md](docs/QUALITY_SCORE.md) |
| The database schema and REST schema | [docs/generated/](docs/generated/) (generated; do not edit) |

## Commands

```sh
uv sync --all-extras                     # install (Python 3.12, uv)
uv run pytest                            # unit, store (SQLite) and structural tests
uv run pytest --cov --cov-report=json && uv run python scripts/check_coverage.py   # coverage gates
uv run diff-cover coverage.xml --compare-branch=origin/main --fail-under=90  # needs --cov-report=xml
LPB_TEST_POSTGRES_URL=postgresql+asyncpg://... uv run pytest tests/store -n auto   # also on Postgres; each xdist worker gets its own database
uv run ruff check . && uv run ruff format --check .
uv run mypy                              # strict
uv run python scripts/check_docs.py      # links, anchors, indexes, exec-plan shape
uv run lpb gen-docs                      # regenerate docs/generated after schema/API changes
uv run python scripts/check_api_compat.py  # REST breaks since the newest v* tag by PEP 440 (rest.md lists allowed ones under its heading)
uv run lpb smoke                         # import, migrate, start, health, stop (a throwaway database)
```

CI (`.github/workflows/ci.yml`) runs all of these plus a clean-install check of the built wheel.

## Source map

```text
src/livepeer_builder/
  contracts/   types layer: pydantic models that cross the boundary (imports nothing internal)
  errors.py    engine errors, one HTTP status each
  problems.py  how an error answers a caller: an RFC 9457 problem with a stable code, on REST and MCP
  protocols/   providers: every extension interface (Authenticator, AccessPolicy, SecretStore, ...)
  api.py       facade Protocols: ActorApi, WorkApi, ClearinghouseApi, EngineApi (what the engine offers its callers)
  config.py    EngineSettings from LPB_* environment variables
  services/    business rules: policy, keys, discovery, jobs, payments, costs, reserved features
  store/       SQLAlchemy Core + packaged Alembic migrations, backup, retention
  adapters/    SDK, Batteries, auth, secrets, clock, the /discovery reader: implementations of the protocols
  runtime/     BuilderEngine wiring and structured logging
  http/        FastAPI REST service ([server] extra)
  mcp_server/  MCP tools over Streamable HTTP, mounted by http/ ([mcp] extra)
  testing/     fakes shipped for builders' own tests
  cli.py       `lpb` operator commands
tests/unit  tests/store  tests/structure
examples/embedded, examples/service, examples/commerce   installed packages; CI runs their tests against the built wheel
deploy/dev-stack/   optional payment stack (Batteries + node signer + node's static discovery + engine); orchestrators come from the network
deploy/clearinghouse/, deploy/enterprise/   a payment clearinghouse and an enterprise that uses it, as two Compose projects (deploy/README.md)
                    This repository does not deploy.
```

## Working agreements

- **Enforce invariants, not style.** If a rule matters, encode it in `tests/structure/` with a
  failure message that says how to fix it. Do not add prose-only rules.
- **Parse at the boundary.** Contracts are frozen pydantic models; adapters convert wire formats.
- **Money is `Decimal`.** Never float, never "missing = 0" (missing cost is `pending`). One
  exception: an applied usage row with no ETH fee counts as 0 ETH, and the job's cost can still be
  `observed` (#256; a USD-only billing source has no ETH amount to report). A missing USD price is
  never 0: `fee_usd` is `null`.
- **Secrets never ride on records.** Payment keys live in a `SecretStore`; records hold a `SecretRef`.
- **Reserved features fail loudly** with `NotImplementedInMilestone` (HTTP 501), never silently.
- **Schema change ⇒ migration + `lpb gen-docs`.** `tests/store/test_durability.py` catches drift.
- **Plans are artifacts.** Update the exec plan's progress and decision log in the same change.
- **Git:** never commit or push without a human review. No `Co-Authored-By` trailers or other
  attribution lines in commits or PR descriptions.

## Escalate to a human when

- a change would alter an accepted decision in `docs/design-docs/m2-decisions.md`, `m3-decisions.md`,
  `m4-decisions.md` or `m5-decisions.md`;
- an upstream repository (SDK, node, Batteries) needs a change;
- money could move: allotment, top-ups, revocation semantics.
