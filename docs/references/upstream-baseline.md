# Upstream baseline

**Decided 12 October 2026 (D1, D2).** Each repository's `main` at that date is the baseline. M2 work
goes on a `releases/m2` branch in each. The SDK, node and Batteries forks matched their
`livepeer/*` upstream `main` exactly on 12 October.

| Component | Repository | Baseline commit | Used by |
| --- | --- | --- | --- |
| Python gateway SDK | [livepeer/livepeer-python-gateway](https://github.com/livepeer/livepeer-python-gateway) | PyPI `livepeer-gateway` `1.1.0` (11 December; first release with the payment-session callback and TLS enforcement). Before that: pinned to `2017a80` on `main` (26 October: [#76](https://github.com/livepeer/livepeer-python-gateway/pull/76), [#80](https://github.com/livepeer/livepeer-python-gateway/pull/80), [#81](https://github.com/livepeer/livepeer-python-gateway/pull/81), [#83](https://github.com/livepeer/livepeer-python-gateway/pull/83); was `76a1a1c`, and `3238731` on the NE fork before that); baseline `44df06157fcdb864e37d971e8caba86b2a7dc92e` (12 October) | `adapters/sdk.py` |
| Signer and orchestrator | [livepeer/node](https://github.com/livepeer/node) | `f45d83fd68f73d195dffe8b45f6cac296d023c49` (main, 10 commits after v1.0.6; was `406b248` / v1.0.2, and `f970be6` and `1432123` before that). The dev stack builds the signer and `livepeer-discovery` from this commit. `tests/unit/node_discovery_f45d83f.json` is that commit's `livepeer-discovery` output, which the discovery reader is tested against; refresh it when this pin moves | dev stack; `HttpDiscoverySource`; [node-signer.md](node-signer.md) |
| Clearinghouse Batteries | [livepeer/clearinghouse-batteries](https://github.com/livepeer/clearinghouse-batteries) | `ca09e47c067682fb48c3f15425546fb6aa5b6659`. Built from upstream since 28 October, at the same commit: the NE-Build-Track fork has no commits of its own on any branch | `adapters/batteries.py`; [batteries-api.md](batteries-api.md) |
| Prototype (reference only) | [eliteprox/livepeer-core](https://github.com/eliteprox/livepeer-core) | `bbe1253d9bb84d33914cdb19864aba1e32eb8202` | Starting point for this repository (D4) |

## The SDK pin

`pyproject.toml` pins `livepeer-gateway>=1.1.0`, the first PyPI release of
[livepeer/livepeer-python-gateway](https://github.com/livepeer/livepeer-python-gateway) that
carries what the engine needs. That release includes:

- "Enforce TLS" ([#76](https://github.com/livepeer/livepeer-python-gateway/pull/76), `fc47903`);
- streamable runner request bodies ([#80](https://github.com/livepeer/livepeer-python-gateway/pull/80),
  `77ba2ce`): `payload` may be bytes, a file, an async byte iterator or a `StreamPayload`, with
  `content_type`. The engine does not use these yet;
- the payment session callback ([#81](https://github.com/livepeer/livepeer-python-gateway/pull/81);
  supersedes [#77](https://github.com/livepeer/livepeer-python-gateway/pull/77), whose head `e6d243b`
  was an earlier pin);
- the runner-side session stop ([#83](https://github.com/livepeer/livepeer-python-gateway/pull/83),
  `6106141`): `LiveRunnerRegistration.stop_session()` and `LiveRunnerSessionEvent.session_token`.
  They belong to the runner, and the engine does not use them. What they mean for the caller is in
  [sdk-gateway.md](sdk-gateway.md#runner-session-stop-83);
- Ruff typing modernisation ([#84](https://github.com/livepeer/livepeer-python-gateway/pull/84)) and
  the SDK's own lockfile ([#85](https://github.com/livepeer/livepeer-python-gateway/pull/85)), with no
  change to the calls the engine makes.

The 22 October pin was `76a1a1c` (#81). `call_runner`, `discover_runners`, `open_stream` and
`run_payments` are identical in `76a1a1c` and `2017a80`. The 21 October pin `3238731` was the head of NE-Build-Track `dev/bytestreaming`
([NE livepeer-python-gateway#5](https://github.com/NE-Build-Track/livepeer-python-gateway/pull/5)).
#80 and #81 are on upstream `main`, so that fork pin is dropped.

**What the engine uses (D53).** The engine no longer calls `call_runner`. Its own runner call
(`adapters/runner_call.py`) is adapted from `call_runner` at `2017a80` (MIT): it sends the runner
request, answers the 402, and signs through the SDK's signer client (`get_signer_info`,
`LivePaymentSession.get_payment()` and, for metered prices, `run_payments()`). That lets it record each
session's `manifest_id` before the signer is asked, which no SDK callback allows.
`LivePaymentSession.manifest_id` is the manifest from the 402 challenge. The SDK does not decode
signer state. `tests/unit/test_sdk_contract.py` holds the copy to the pinned SDK: it fails when
`call_runner` or a helper the copy follows changes.

- PyPI `livepeer-gateway` 1.1.0 (11 December) is the first release that includes #81 and the TLS
  enforcement (#76), so the engine installs it from PyPI instead of a git SHA (T1 closed).
- Exit condition: met. The pin is a version requirement watched by `scripts/check_upstream.py`.

## Watching for updates

The pins above are a version requirement and git SHAs: the SDK is `livepeer-gateway>=1.1.0` in
`pyproject.toml`, and the dev stack builds [livepeer/node](https://github.com/livepeer/node) and
[livepeer/clearinghouse-batteries](https://github.com/livepeer/clearinghouse-batteries) from
`deploy/dev-stack/compose.yaml` `build.context` URLs. That is **livepeer/node**, not
[go-livepeer](https://github.com/livepeer/go-livepeer) (D2). Dependabot does not follow those git
SHAs. Two workflows share `scripts/check_upstream.py`:

1. Read each pin from those files (the same source the tests use). When
   `deploy/clearinghouse/compose.yaml` is in the tree, it builds the same node and Batteries
   SHAs; a structure test fails when it drifts from the dev stack, including the `node:` and
   `batteries:` image tags.
2. Compare each git SHA pin with the upstream default-branch HEAD and, when one exists, the latest
   GitHub release. A release that is *behind* the pin is not an update. The issue text says how
   many commits that release is behind, and the comparison fingerprint omits it, so a newer tag
   that is still not ahead of the pin does not reopen a dismissed tracker. The SDK version pin has
   no commit baseline: only a latest release tag *newer* than the pinned version is an update.
3. `.github/workflows/upstream-notify.yml` runs on the daily cron, or a default-branch
   `workflow_dispatch` with **Open or update tracking issues**. It reads `main` and every
   `releases/*` branch and opens or refreshes **one** issue labelled `upstream-update` per
   branch and dependency that has moved. The body names the branch, the current pin, the new
   SHA or tag, and a compare URL. A later run updates that issue instead of opening another.
   It closes the issue when the pin catches up and reopens a closed tracker when its
   comparison changes. A branch with no pin files is skipped. A failure reading one
   branch is named and does not stop the others: the run still updates the branches it
   could read, then exits non-zero. An open tracker for a branch that no longer exists
   is closed.

GitHub registers `schedule` and `workflow_dispatch` from the default branch (`main`) only, so
the workflow file has to be present on `main` for the cron to run. That run checks out `main`
and reads the other branches through the GitHub API; it does not check out a single pin ref.
`issues: write` and the optional `UPSTREAM_GITHUB_TOKEN` secret are on that workflow only.
Branch contents are read with `GITHUB_TOKEN`.

Pull requests and pushes to `main` and `releases/*` run `.github/workflows/upstream.yml` against
the branch itself. That job has `contents: read`, passes only `GITHUB_TOKEN`, writes a table to
the job summary, and does not open issues. All three upstream repositories are public, so `GITHUB_TOKEN` is enough to read them.
If one of them is made private, add a repository secret named `UPSTREAM_GITHUB_TOKEN` (a PAT that
can read that upstream). The notifier uses that secret for upstream reads and `GITHUB_TOKEN` for
tracking issues.

Run it locally with `python scripts/check_upstream.py` to compare the checkout. Add `--branches`
to read `main` and every `releases/*` branch. Add `--notify` only when `GITHUB_TOKEN` and
`GITHUB_REPOSITORY` are set. A local run with a personal token manages trackers owned by that
account. Use the default-branch workflow dispatch to update the scheduled bot's trackers.

## Licenses

| Repository | License | Use |
| --- | --- | --- |
| livepeer-python-gateway | MIT | Dependency |
| node | MIT | Run as a service (signer, orchestrator) |
| clearinghouse-batteries | None published | Run as a service; no code copied |
| console, PymtHouse | None published | Out of scope; no code copied |
