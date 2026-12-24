# What the engine is, and what it is not

This page is for people who are deciding whether to use the engine: architects, technical leads and evaluators. It says
what the engine does, what you would run, what it costs, and where its limits are.

## In one paragraph

Livepeer is an open network of operators, called **orchestrators**, who run AI models and media jobs for ETH. Using it
directly means finding an orchestrator, agreeing a price, signing payments, coping with failures and working out
afterwards what was charged. The engine does that for your application. Your application names an app and sends a
request. The engine finds an orchestrator that offers it, pays, returns the answer, and records what the job cost and who
ran it.

It is open source under the MIT licence, written in Python, and comes as one package.

## What it does, and what stays yours

| The engine does | You do |
| --- | --- |
| Lists what the network offers, and at what price | Choose the apps, and write their requests |
| Chooses an orchestrator, and tries another when one refuses | Decide what to do when a job fails for good |
| Signs the payment for each job, within a user's budget | Hold ETH in a wallet, or find a clearinghouse that does |
| Checks who is calling, and what they may do | Sign your users in |
| Records each job and the network's charge for it | Set your own prices, and send your own invoices |
| Keeps separate budgets for separate organizations | Decide who gets how much |

## What you run

```mermaid
flowchart LR
    App["Your application"]
    subgraph Yours["What you run"]
        Engine["The engine<br/>a service, or inside your application"]
        DB[("SQLite or PostgreSQL")]
    end
    subgraph Pay["Payments: run by you, or by a clearinghouse"]
        Signer["Signer<br/>holds the wallet's key"]
        Batteries["Batteries<br/>budgets and charges"]
    end
    Orch["Orchestrators<br/>run the jobs"]
    Chain["Arbitrum One"]
    App --> Engine
    Engine --> DB
    Engine --> Batteries
    Engine --> Signer
    Engine -->|"job and payment"| Orch
    Signer --> Batteries
    Signer --> Chain
```

You make two decisions, and neither limits the other:

- **How your application reaches the engine:** over HTTP, or inside your own Python process.
  [Choose an integration](choosing-an-integration.md) helps you decide. MCP, for AI clients, can be added to either.
- **Who holds the wallet:** you, or a payment clearinghouse that pays for you.
  [Set up payments](payments-setup.md#choose-who-holds-the-wallet) compares them.

[The architecture diagrams](../design-docs/architecture-diagrams.md) show the parts inside the engine, the ways to deploy
it, and each flow step by step. An enterprise can replace the parts that touch its own systems, such as sign-in, secret
storage and access rules, without changing the engine: [Extend the engine](../design-docs/extending-the-engine.md).

## What happens to a job

1. Your application sends a request in the name of one user.
2. The engine checks that this user may run jobs and has a budget.
3. It chooses an orchestrator that offers the app and has room.
4. The signer signs a payment, after Batteries has confirmed the budget.
5. The orchestrator runs the job. If it refuses without running it, the engine tries another.
6. Your application gets the answer: at once, as a stream, or later for a background job.
7. Within minutes the charge arrives, and the engine records it against the job and the user.

**When nobody can know how a paid job ended, the engine says so.** The job is `uncertain`, not failed, and is never run a
second time by itself.

## What it costs

The engine is free. You pay orchestrators for each job, at the price they set, in ETH; the engine also shows it in USD.
Prices differ widely, so look at [the list of offers](rest-builder.md#choose-an-app) before you plan.

With your own wallet, you also lock ETH as a deposit and a reserve, and pay gas when you fund it. You can take the
deposit back. With a clearinghouse, you pay the clearinghouse on whatever terms you agree.

## Who sees your data

| Party | Sees |
| --- | --- |
| The orchestrator that runs the job | **The request and the answer, unencrypted.** It has to, in order to run it |
| Your engine's database | Records of jobs and costs. For background jobs, also the request until the job ends, and the answer for 7 days |
| Batteries and the signer | Payments, amounts and times. No request and no answer |
| A clearinghouse | The same as Batteries and the signer |

Orchestrators are independent operators. **Do not send them data that you may not share with an unknown third party.** You
can restrict jobs to orchestrators you approve, with a few lines of Python
([an example](../design-docs/extending-the-engine.md#wiring-it)).

## Known limits

These are true of the current release. Each is a decision or an open item, not a surprise waiting for you.

**Running it**

| Limit | What it means for you |
| --- | --- |
| One engine process for each database | No high availability, no replicas and no rolling upgrade. An upgrade is a short stop |
| No downgrade | The way back from an upgrade is a backup |
| No metrics endpoint | Your monitoring reads a JSON health page and JSON logs |
| The Docker image is for `amd64` processors only | On another one you build it from the repository |
| Tried on Linux only | macOS and Windows may work. Nobody has checked |
| No published performance figures | Measure with your own jobs before you promise a speed |

**Jobs**

| Limit | What it means for you |
| --- | --- |
| No guarantee that a job runs exactly once | A paid job can end `uncertain`, and someone has to look at it |
| No service level, and no refunds | Orchestrators are independent. A job that fails after payment is a cost, and the engine marks it as one you should not pass on |
| No callback when a background job ends | Your application asks, or reads the events feed |
| You name the app | The engine does not turn "the best chat model" into a choice |

**Payments**

| Limit | What it means for you |
| --- | --- |
| A budget is not an exact limit | The last job can take it slightly below zero |
| Nothing warns you when the wallet runs low | Watch the deposit yourself |
| The smallest deposit that works is not known | [What this project used](payments-setup.md#3-fund-the-wallet) is |
| Nobody runs a public clearinghouse for you | You find one, or run one |
| The clearinghouse project has no TLS | It is an arrangement to copy from. Add TLS before anyone outside your host uses it |

**Access**

| Limit | What it means for you |
| --- | --- |
| A backend cannot name its users with one service key | It sends each user's own token or key, or embeds the engine |
| Only Keycloak has been tried as an identity provider | Others that issue standard JWT access tokens should work |

The full list, with the reason for each item and what would close it, is
[the tech-debt tracker](../exec-plans/tech-debt-tracker.md).

## How far it has been proven

Two applications run on it, and both have run paid jobs on the network with version 0.4.3:
[ChatLPT](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app), a chat product, and
[Inference Gateway](https://github.com/NE-Build-Track/inference-gateway), an API compatible with OpenAI's and
Anthropic's. Both embed the engine. What was tested, with which result, is recorded in
[the evidence](../references/index.md).

## Try it

[Install the engine](install.md) takes no wallet and no money. At its end you see what the network offers. To run a job,
you then [set up payments](payments-setup.md).
