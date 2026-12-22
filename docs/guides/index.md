# Guides

How to install the engine, pay for jobs, run it and build on it. Contracts and design decisions live in
[contracts/](../contracts/index.md) and [design-docs/](../design-docs/index.md). Every setting, command and log event
is in [RELIABILITY.md](../RELIABILITY.md).

| You want to… | Read | For |
| --- | --- | --- |
| Decide between calling the engine over HTTP and embedding it, and whether to add MCP | [choosing-an-integration.md](choosing-an-integration.md) | Application developers |
| Install the engine and check that it works | [install.md](install.md) | Whoever runs the engine |
| Pay for jobs, with your own wallet or through a clearinghouse | [payments-setup.md](payments-setup.md) | Whoever runs the engine |
| Watch the engine, back it up, upgrade it and mend it | [operations.md](operations.md) | Whoever runs the engine |
| Create tenants, give users budgets and keys, and see what was spent | [administration.md](administration.md) | Whoever decides who may spend |
| Let people sign in with your identity provider | [enterprise-sign-in.md](enterprise-sign-in.md) | Application developers, and whoever runs the identity provider |
| Run the engine inside your Python backend | [embedded-mode.md](embedded-mode.md) | Application developers |
| Call the engine's REST service: run a job, keep its result, page your history | [rest-builder.md](rest-builder.md) | Application developers |

`tests/structure/test_guides.py` compares the commands, settings, routes and versions these pages name with the code,
and checks that RELIABILITY.md leaves out no setting, command or log event.
