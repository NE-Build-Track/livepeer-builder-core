# Choose an integration

This guide is for the people who build an application on the engine. It answers one question: should your application
call the engine over HTTP, or run it inside its own process?

**The short answer:** embed the engine if your backend is one Python process that already signs users in. Otherwise run
it as a service.

You are not locked in. Both are the same release and the same code, with the same access rules, job states and cost
records ([integration modes](../../ARCHITECTURE.md#integration-modes)).

## Two separate decisions

| Decision | Choices | Who usually decides | Guide |
| --- | --- | --- | --- |
| How does your application reach the engine? | As a **service**, or **embedded** | The application's developers | This one |
| Who holds the wallet that pays? | **You**, or a **payment clearinghouse** | Whoever runs the engine | [Set up payments](payments-setup.md#choose-who-holds-the-wallet) |

Every combination works, and neither decision limits the other.

**MCP is not a third choice.** It is an addition that lets an AI client run jobs and use persistent apps as tools. See
[When to add MCP](#when-to-add-mcp).

## Compare the two

| | Service (`lpb serve`) | Embedded (`BuilderEngine`) |
| --- | --- | --- |
| Your language | Any that speaks HTTP | Python 3.12 or later, with `asyncio` |
| What you deploy | Your application and the engine | Your application |
| How a call is made | `POST /v1/jobs` | `await engine.jobs.run(actor, request)` |
| Who signs users in | The engine checks each request: an engine key, or a token from your identity provider | Your application, as it does now. It tells the engine who the user is |
| What proves who the user is | The credential in the request | Your code. The engine believes the `ActorContext` you build, so build it from your own session and never from a request field |
| Failures arrive as | An HTTP status and a problem document | A Python exception |
| Giving users a budget | HTTP routes with self-hosted payments; [a script](payments-setup.md#3-give-a-user-an-allocation) with a clearinghouse | `engine.payments.allot(...)` with both |
| Replacing a part, such as storage or access rules | By starting the service from your own Python code | Directly, when you create the engine |
| Upgrading the engine | On its own | With your application |
| If the engine stops | Your application stays up, and its jobs fail | They stop together |

## Two rules that decide it for some applications

**One engine process for each database.** The engine does not detect a second one, and a second one's start ends or
requeues the jobs the first is running. So if your web server starts several worker processes, or you run several
replicas, **do not embed the engine in each of them**. Run one engine as a service and let them all call it. If you
want to embed it all the same, run your application as one process.

**The engine must keep running.** It reads charges, refreshes the list of orchestrators and runs background jobs in
loops of its own. A function that starts for one request and then stops is no home for it; call a service instead.

## Choose the service when

- your backend is not written in Python, or several applications will share one engine;
- your application runs as several processes or replicas;
- another team runs the engine, or you want to restart one without the other;
- users call the engine directly, with a token from your identity provider.

**What it takes:** one more service to run and watch, a credential for each caller, and an HTTP call for each job.

**Start here:** [Install the engine](install.md), then [the REST guide](rest-builder.md).

## Choose embedded when

- your backend is one Python process that runs `asyncio`;
- it already signs users in, and you do not want a second set of keys;
- you want your own storage, access rules or accounting inside the same process;
- you want to test your application against the engine with no network: the package has a fake engine for that.

**What it takes:** your application starts and stops the engine, holds its secrets and shares its process. The engine's
tables, whose names begin with `lpb_`, go in the database you name.

**Start here:** [Embedded mode](embedded-mode.md).

## When to add MCP

Add MCP when the user is an AI client, such as a coding assistant, and should run jobs, use persistent
apps through sessions, and read their costs as tools.
Your own application does not need it: the REST routes and the Python calls do more.

- **In a service,** set `LPB_MCP=true` and install the `mcp` extra. MCP is then at `/mcp`, beside the REST routes, with
  the same credentials.
- **In an application that embeds the engine,** mount the endpoint on your own web application, with `mount_mcp`.
- **Users can sign in through your identity provider.** [Keycloak](../../deploy/dev-stack/keycloak/README.md) is the
  worked example.
- **A tool call can spend money.** `run_job` pays for one job, and `open_session` pays for a runner until the session
  ends. The user's allocation is the limit, and it is
  [not an exact one](payments-setup.md#five-terms). Give an AI client's user a small one.

An engine that only runs a clearinghouse serves no MCP, because it runs no jobs. The tools and settings are in
[the MCP contract](../contracts/mcp.md).

## What stays yours either way

The engine finds an orchestrator, pays it, runs the job and reports what the network charged. It does not do these:

| Yours to build | What the engine gives you for it |
| --- | --- |
| Prices for your customers, invoices and payment collection | The network's charge for each job, and whether the job delivered its result ([wholesale and retail](../contracts/payments.md#wholesale-and-retail)) |
| Accounts and sign-in | A place for the identity you established: `actor_id` and `tenant_id` |
| Keeping results | The result of an immediate job once, in the answer. It keeps a background job's result for 7 days unless you change that |
| Storing files that a job reads | It passes a URL to the app unchanged. The orchestrator must be able to reach it |
| Choosing apps and writing their requests | The list of what is offered and at what price. Each app defines its own request |

## See it in two applications

Both embed the engine, both are open source, and both ran paid jobs on version 0.4.3.

| Application | What it shows |
| --- | --- |
| [ChatLPT](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app) | A chat product with its own sign-in, streamed replies, and a retail price beside the network's charge |
| [Inference Gateway](https://github.com/NE-Build-Track/inference-gateway) | An API compatible with OpenAI's and Anthropic's, with its own keys, prices and usage reports |

No sample application calls the REST service yet. [The REST guide](rest-builder.md) shows each call with `curl`.

## Changing your mind

Keep your calls to the engine in one module, and the change is small. The names carry over: `jobs.run` is
`POST /v1/jobs`, `costs.for_job` is `GET /v1/jobs/{id}/cost`, and [the REST contract](../contracts/rest.md#work-routes)
lists the rest. The records carry over too: point the new engine at the same database, with the same `LPB_SECRET_KEY`,
**after the old engine has stopped**.
