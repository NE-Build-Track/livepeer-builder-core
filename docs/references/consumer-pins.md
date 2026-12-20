# Consumer pins

Which engine each consumer runs, for ISS-32's candidate
([exec plan](../exec-plans/completed/iss-32-embedding-and-extensions.md), slice 5). A row is true for the
commit named under "Last verified", and only for that commit.

**Since then,** `v0.3.0` (17 December 2026) and `v0.4.0` (`898d4c6b`, 19 December 2026), the current release,
have been tagged. This page is the record of 14 December: no row was checked again against them.
inference-gateway#24 merged on 15 December 2026, and on 19 December 2026 both embedded consumers moved to
`v0.4.0`: ChatLPT in
[chatlpt-sample-enterprise-app#35](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/35)
and inference-gateway in [inference-gateway#41](https://github.com/NE-Build-Track/inference-gateway/pull/41).

## The candidate

`v0.3.0rc3`, an annotated tag on `releases/m4` at `c180610` (14 December 2026), after #259, #265 and #266
merged. `v0.3.0rc2` (`a326d0d`, 9 December) predates two of them and is not the candidate.

- **CI.** `ci.yml` runs on pushes to branches, not tags, so no `ci` run names the tag. The `ci` run of the
  `releases/m4` push at `c180610`
  ([49385842980](https://github.com/NE-Build-Track/livepeer-builder-core/actions/runs/49385842980)) passed
  all six jobs, `examples install the wheel` among them. Its wheel carried that run's development version,
  not `0.3.0rc3`: the code is the tag's, the version string is not.
- **Release.** The tag's `release` run
  ([49396697616](https://github.com/NE-Build-Track/livepeer-builder-core/actions/runs/49396697616))
  passed: the wheel built as `0.3.0rc3`, and the publish job put it on PyPI as `livepeer-builder 0.3.0rc3`,
  then the package's only release there.

## How a consumer pins it

`livepeer-builder==0.3.0rc3`, from PyPI, then `uv lock`. The lock holds the wheel the release run built
and checked against the tag, with its hash. A git URL (`livepeer-builder @ git+…@<commit or tag>`) is
no longer needed: it was the only way while the engine took the SDK by git commit, which PyPI refuses
(tech debt T1, closed).

On 14 December a bare `livepeer-builder` resolved to `0.3.0rc3` only because it was the sole release, and uv
and pip take a pre-release when no final release exists. It names no engine, so this table cannot read it,
and the next `uv lock --upgrade` moves to whatever is newest. A range must name a pre-release
(`>=0.3.0rc3,<0.4`) to keep accepting one once a final release exists, as one now does.

Both embedded consumers pass their own checks on the release: inference-gateway's 809 tests in #24, and
ChatLPT's 630 tests, `mypy` and `chatlpt smoke` in a throwaway copy of its `main` (`d036ff4`) with the
pin swapped to `livepeer-builder==0.3.0rc3`.

## Pins

| Consumer | Mode | Tag | Commit | Where | Last verified |
| --- | --- | --- | --- | --- | --- |
| ChatLPT | embedded | `v0.3.0rc3`, pinned by its commit, not by the tag's name | `c180610` | `pyproject.toml`, `livepeer-builder @ git+…@c180610f…` | 14 December 2026, `main` at `d036ff4` ([chatlpt-sample-enterprise-app#14](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/14)). [#12](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/12), open, names the same commit at its head `b0f89e0` |
| inference-gateway | embedded | none on `main`; `v0.3.0rc3` from PyPI in an open pull request | `main`: `719378f` (`v0.3.0rc1`). [inference-gateway#24](https://github.com/NE-Build-Track/inference-gateway/pull/24), open: `c180610`, as the release `0.3.0rc3` | `pyproject.toml`: on `main`, `livepeer-builder @ git+…@719378fe…`; in #24, `livepeer-builder==0.3.0rc3` | 14 December 2026, `main` and #24's head `f3ad8b6` |
| Builder console | engine server: the stock `lpb serve` image, built by Compose | none: `v0.3.0rc1` by its commit | `719378f` | `deploy/compose.yaml` and `deploy/keycloak/compose.yaml`, the engine's build context `livepeer-builder-core.git#719378fe…` | 14 December 2026, `main` at `b185242`. No open pull request changes the pin |

To check a row again, read the file at the consumer's `main`:

```sh
gh api repos/NE-Build-Track/<repository>/contents/<file> --jq .content | base64 -d | grep -n livepeer-builder
```

## What is left

- inference-gateway is on the candidate when #24 merges.
- Nothing for the console: it is out of scope for ISS-32 for now (the exec plan's decision log). Its
  row is a record, not a task.
- ChatLPT takes `livepeer-builder==0.3.0rc3` from PyPI in place of its commit. At `b0f89e0`, #12 still
  names the commit.
