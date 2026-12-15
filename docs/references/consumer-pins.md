# Consumer pins

Which engine each consumer runs, for ISS-32's candidate
([exec plan](../exec-plans/active/iss-32-embedding-and-extensions.md), slice 5). A row is true for the
commit named under "Last verified", and only for that commit.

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
  passed: the wheel built as `0.3.0rc3`, and the publish job succeeded.

## Pins

| Consumer | Mode | Tag | Commit | Where | Last verified |
| --- | --- | --- | --- | --- | --- |
| ChatLPT | embedded | `v0.3.0rc3`, pinned by its commit, not by the tag's name | `c180610` | `pyproject.toml`, `livepeer-builder @ git+…@c180610f…` | 14 December 2026, `main` at `d036ff4` ([chatlpt-sample-enterprise-app#14](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/14)). [#12](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/12), open, names the same commit at its head `b0f89e0` |
| inference-gateway | embedded | none on `main`; `v0.3.0rc3`'s commit in an open pull request | `main`: `719378f` (`v0.3.0rc1`). [inference-gateway#24](https://github.com/NE-Build-Track/inference-gateway/pull/24), open: `c180610` | `pyproject.toml`, `livepeer-builder @ git+…@<commit>` | 14 December 2026, `main` and #24's head `a47e994` |
| Builder console | engine server: the stock `lpb serve` image, built by Compose | none: `v0.3.0rc1` by its commit | `719378f` | `deploy/compose.yaml` and `deploy/keycloak/compose.yaml`, the engine's build context `livepeer-builder-core.git#719378fe…` | 14 December 2026, `main` at `b185242`. No open pull request changes the pin |

To check a row again, read the file at the consumer's `main`:

```sh
gh api repos/NE-Build-Track/<repository>/contents/<file> --jq .content | base64 -d | grep -n livepeer-builder-core
```

## What is left

- inference-gateway pins the candidate when #24 merges, by the tag's name rather than its commit.
- The console builds its engine image from `c180610` (or `v0.3.0rc3`) in both Compose files.
- ChatLPT names the tag rather than its commit. #12 is to carry that change; at `b0f89e0` it does not yet.
