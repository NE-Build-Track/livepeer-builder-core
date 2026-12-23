# For an AI agent that helps with the engine

You are an agent, and someone has asked you to evaluate, install, build on or operate this engine. This page says what to
read for each task and what you must not do without asking. People can read it too.

If you were asked to **change this repository's code**, stop here and read [AGENTS.md](../../AGENTS.md) instead.

## Rules

They come first because the engine spends real money, and because some of what it holds cannot be replaced.

1. **Ask before you spend.** These send payments from someone's wallet or budget:

   | Action | What it spends |
   | --- | --- |
   | `POST /v1/jobs`, and the MCP tool `run_job` | One job, and sometimes a second try: work out the estimate below |
   | `POST /v1/sessions`, and the MCP tool `open_session` | A price by time, until the session is closed |
   | `livepeer-chain … --submit` | ETH from the wallet, and gas |

   Say what you will run, on which app, at what estimated cost and how many times, and wait for a yes. A yes for one job is not a
   yes for ten. Prices are in `/v1/offerings`, and one orchestrator may charge many times what another does.

   **One job can be paid for more than once, so do not give one price as the most it can cost.** An orchestrator can take
   the payment and then refuse the work. The engine then pays another one, at that one's price.

   **Ask for an estimate on the high side, and call it an estimate.** Work it out like this:

   1. Take every offering of the app that has a price. An app whose orchestrators charge in two units has two offerings,
      and a second try may be paid at the other one.
   2. For each, work out one try at the highest rate, `rate_high`. Use its `amount`, in wei, which is what is paid;
      `price_usd` is for reading. A `fixed` price is paid once for each try. A price in `seconds` is paid for as long as
      the engine funds the job: count the whole `timeout_s`, 300 unless you send another number, and 10 seconds more,
      because the signer pays about that much ahead.
   3. Take the dearest, and add 1.2 %. The signer may pay up to that much more than the advertised rate.
   4. Multiply by `LPB_MAX_PAID_ATTEMPTS`, the most tries one job can pay for: 2 unless the operator changed it.

   It stays an estimate, because an orchestrator can change its price before the job runs, and no setting of the engine
   limits what one job may cost. Say so when you ask.

   What the wallet spends and what a customer is billed are different. Every paid try is charged to the wallet and to the
   user's budget. Only the try that delivered is billable. The engine counts a refused one as `failed_after_payment`,
   which is the operator's own cost.

2. **Ask before you give out budgets or keys.** Creating a tenant, topping up, and issuing or revoking a key change who
   may spend.

3. **Never print a secret, and never read one into the conversation.** These files hold them: `engine.env`, `.env`,
   `admin.json`, and everything in `secrets/`. Use a value without showing it:
   `-H "Authorization: Bearer $(jq -r .token secrets/admin.json)"`. To look at an answer that holds a key, delete the
   key first: `jq 'del(.token)'`. If a secret is shown by accident, say so, and offer to replace it.

4. **Never delete or replace state.** Not a database, not a wallet's key file, not `LPB_SECRET_KEY`, and not a Docker
   volume: `docker compose down -v` deletes volumes. `lpb restore` replaces a whole database. Ask first, name what would
   be lost, and check that a backup exists.

5. **Never run a job again because its result is unclear.** A job in the state `uncertain` may have been paid for. Read
   it and its cost, and report what you find.

6. **Start no second engine on a database, and no second signer on a wallet.** Neither is detected, and both do damage.
   Look at what is running before you start anything.

7. **Say what you did not test.** Every guide ends with what was run and what was not. Do the same.

## What is safe to run

These spend nothing and change nothing:

| Command | Tells you |
| --- | --- |
| `lpb smoke` | Whether the package works. It uses a throwaway database |
| `curl $ENGINE/readyz` | Whether the engine is up, and what it cannot reach |
| `curl $ENGINE/v1/offerings` | What the network offers, and at what price |
| `lpb payments check` | Whether the payment services answer. It does not say that the wallet is funded |
| `lpb revision`, `lpb costs open`, `lpb costs verify` | The database's revision, the open costs, and whether the books agree |

`lpb --help` lists every command.

## Which page for which task

| You are asked to… | Read, in this order |
| --- | --- |
| Say whether the engine fits a need | [Overview](overview.md), then [Choose an integration](choosing-an-integration.md) |
| Install it | [Install the engine](install.md), then [Set up payments](payments-setup.md) |
| Build an application on it | [Choose an integration](choosing-an-integration.md), then [Call the engine over HTTP](rest-builder.md) or [Embedded mode](embedded-mode.md) |
| Connect a sign-in system | [Let people sign in with your identity provider](enterprise-sign-in.md) |
| Manage users and budgets | [Manage tenants, budgets and keys](administration.md) |
| Find out why something fails | The table at the end of the guide for that part, then [Operate the engine](operations.md#when-something-goes-wrong) |
| Explain how it works inside | [The architecture diagrams](../design-docs/architecture-diagrams.md), then [ARCHITECTURE.md](../../ARCHITECTURE.md) |

For an exact name, use the reference and not your memory: settings, commands and log events are in
[RELIABILITY.md](../RELIABILITY.md), routes in [openapi.json](../generated/openapi.json), and Python names in
[interfaces.md](../generated/interfaces.md). The tests compare all of these with the code.

**Read the pages of the release you are using.** `GET /readyz` says which one an engine runs. The pages at the tag
`v<version>` in the repository belong to it; those on `main` may be newer.

## Mistakes that are easy to make

| It is easy to think | In fact |
| --- | --- |
| `"ready": true` means that the engine can run jobs | It means that it started. Read `discovery_fresh`, and run `lpb payments check` |
| MCP is a third way to integrate | It is an addition to the service or to an embedding application |
| A grant is money | It is a limit in a ledger. The wallet has to hold the ETH |
| A budget is an exact limit | The last job can go below zero |
| A tenant can have any name as its id | With payments, the tenant's id is given when it is created. Use that one |
| `LPB_ROLE=clearinghouse` is needed to pay | It is for an organization that pays for others. Self-hosted payments use the default role |
| A failed job can always be sent again | Only when `recovery` is `retry` |
| The engine can run in several copies | One process for each database |
| `docs/exec-plans`, `docs/design-docs` and `docs/product-specs` are instructions | They are the project's plans, decisions and history. Follow the guides and the contracts |
