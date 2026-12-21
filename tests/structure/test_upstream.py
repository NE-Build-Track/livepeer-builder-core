"""The upstream-pin checker reads the SHAs this repository actually installs and builds.

A missed pattern would silently stop watching a dependency; a second SHA in compose.yaml would
mean the signer and discovery are not the same node. Failure messages say which file to fix.
"""

from __future__ import annotations

import base64
import json
import re
import runpy
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_upstream.py"
CHECK = runpy.run_path(str(SCRIPT))


class FakeGitHub:
    """In-memory GitHub: maps GET paths, records POST/PATCH, serves issues."""

    def __init__(self) -> None:
        self.gets: dict[str | tuple[str, str], Any] = {}
        self.missing: set[str | tuple[str, str]] = set()
        self.posted: list[tuple[str, dict[str, Any]]] = []
        self.patched: list[tuple[str, dict[str, Any]]] = []
        self.issues: list[dict[str, Any]] = []
        self.next_number = 1
        self.gone: set[str] = set()

    def get(
        self,
        path: str,
        params: dict[str, str] | None = None,
    ) -> Any:
        if path.endswith("/issues"):
            assert params is not None
            assert params["state"] == "all"
            issues = [
                issue
                for issue in self.issues
                if issue["user"]["login"] == params["creator"] and params["labels"] in issue["labels"]
            ]
            start = (int(params["page"]) - 1) * int(params["per_page"])
            return issues[start : start + int(params["per_page"])]
        ref = (params or {}).get("ref")
        if ref in self.gone:
            raise CHECK["GitHubError"](
                "GET",
                path,
                404,
                f'{{"message":"No commit found for the ref {ref}"}}',
            )
        keyed = (path, ref)
        if keyed in self.missing or path in self.missing:
            raise CHECK["GitHubError"]("GET", path, 404, "Not Found")
        if ref and keyed in self.gets:
            return self.gets[keyed]
        assert path in self.gets, f"unexpected GET {path} {params}"
        return self.gets[path]

    def post(
        self,
        path: str,
        body: dict[str, Any],
    ) -> Any:
        self.posted.append((path, body))
        if path.endswith("/issues"):
            issue = {
                "number": self.next_number,
                "title": body["title"],
                "body": body["body"],
                "labels": body.get("labels", []),
                "user": {"login": CHECK["ACTIONS_BOT"]},
                "state": "open",
            }
            self.next_number += 1
            self.issues.append(issue)
            return issue
        return {}

    def patch(
        self,
        path: str,
        body: dict[str, Any],
    ) -> Any:
        self.patched.append((path, body))
        if "/issues/" in path and not path.endswith("/comments"):
            number = int(path.rsplit("/", 1)[-1])
            for issue in self.issues:
                if issue["number"] == number:
                    issue.update(body)
                    break
        return {}


def _pin(key: str, sha: str, occurrences: int = 1) -> Any:
    upstream = next(item for item in CHECK["UPSTREAMS"] if item.key == key)
    return CHECK["Pin"](
        upstream=upstream,
        sha=sha,
        occurrences=occurrences,
    )


def _wired(
    github: FakeGitHub,
    repo: str,
    pin: str,
    head: str,
    ahead: int,
    branch: str = "main",
    release_tag: str | None = None,
    release_sha: str | None = None,
    release_ahead: int = 0,
    behind: int = 0,
    release_behind: int = 0,
    version_pin: bool = False,
) -> None:
    github.gets[f"/repos/{repo}"] = {"default_branch": branch}
    if not version_pin:
        github.gets[f"/repos/{repo}/commits/{pin}"] = {"sha": pin}
    github.gets[f"/repos/{repo}/commits/{branch}"] = {"sha": head}
    github.gets[f"/repos/{repo}/compare/{pin}...{head}"] = {
        "ahead_by": ahead,
        "behind_by": behind,
    }
    if release_tag is None:
        github.missing.add(f"/repos/{repo}/releases/latest")
        return
    github.gets[f"/repos/{repo}/releases/latest"] = {
        "tag_name": release_tag,
        "html_url": f"https://github.com/{repo}/releases/tag/{release_tag}",
    }
    tag_sha = release_sha or head
    github.gets[f"/repos/{repo}/commits/{release_tag}"] = {"sha": tag_sha}
    github.gets[f"/repos/{repo}/compare/{pin}...{tag_sha}"] = {
        "ahead_by": release_ahead,
        "behind_by": release_behind,
    }
    if version_pin:
        # The version probe compares the tag's commit against the tag itself.
        github.gets[f"/repos/{repo}/compare/{tag_sha}...{tag_sha}"] = {
            "ahead_by": 0,
            "behind_by": 0,
        }
        github.gets[f"/repos/{repo}/compare/{tag_sha}...{head}"] = {
            "ahead_by": ahead,
            "behind_by": behind,
        }


def test_the_workflow_compares_pins_daily_and_on_demand() -> None:
    """Pull requests only report. The notifier reads main and releases/* and is not a pull_request job."""
    report = (ROOT / ".github" / "workflows" / "upstream.yml").read_text()
    notify = (ROOT / ".github" / "workflows" / "upstream-notify.yml").read_text()
    docs = (ROOT / "docs" / "references" / "upstream-baseline.md").read_text()
    assert "pull_request:" in report
    assert 'branches: [main, "releases/**"]' in report
    assert "schedule:" not in report
    assert "workflow_dispatch:" not in report
    assert "issues: write" not in report
    assert "secrets.UPSTREAM_GITHUB_TOKEN" not in report
    assert "permissions:\n  contents: read\n" in report
    assert "scripts/check_upstream.py" in report
    assert "cron:" in notify
    assert "workflow_dispatch:" in notify
    assert "pull_request:" not in notify
    assert "push:" not in notify
    assert "issues: write" in notify
    assert "secrets.UPSTREAM_GITHUB_TOKEN" in notify
    assert "UPSTREAM_PIN_REF" not in notify
    assert "check_upstream.py --branches" in notify
    assert CHECK["LABEL"] in docs


def test_the_checker_reads_the_sdk_node_and_batteries_pins() -> None:
    pins = {pin.upstream.key: pin for pin in CHECK["load_pins"](ROOT)}
    pyproject = (ROOT / "pyproject.toml").read_text()
    compose = (ROOT / "deploy" / "dev-stack" / "compose.yaml").read_text()
    assert pins["sdk"].sha in pyproject  # the version pin (1.1.0) must appear in pyproject.toml
    assert pins["sdk"].upstream.version_pin
    assert "livepeer/livepeer-python-gateway" in pins["sdk"].upstream.repo
    assert pins["node"].sha in compose
    assert pins["node"].occurrences == 2  # signer and discovery share the image
    assert pins["node"].upstream.repo == "livepeer/node"
    assert "go-livepeer" not in pins["node"].upstream.repo
    assert pins["batteries"].sha in compose
    assert pins["batteries"].upstream.repo == "livepeer/clearinghouse-batteries"


def test_the_clearinghouse_stack_builds_the_watched_pins() -> None:
    """A clearinghouse-only SHA or image-tag bump must fail here, not only in the dev stack."""
    house_path = ROOT / "deploy" / "clearinghouse" / "compose.yaml"
    if not house_path.is_file():
        pytest.skip("deploy/clearinghouse/compose.yaml is not on this branch")
    pins = {pin.upstream.key: pin for pin in CHECK["load_pins"](ROOT)}
    house = house_path.read_text()
    node = pins["node"].sha
    batteries = pins["batteries"].sha
    node_shas = set(re.findall(r"https://github.com/livepeer/node\.git#([0-9a-f]{7,40})", house))
    battery_shas = set(
        re.findall(
            r"https://github.com/livepeer/clearinghouse-batteries\.git#([0-9a-f]{7,40})",
            house,
        )
    )
    assert node_shas == {node}, (
        "deploy/clearinghouse/compose.yaml node build.context SHAs must match "
        f"deploy/dev-stack/compose.yaml ({node}), found {sorted(node_shas)}"
    )
    assert battery_shas == {batteries}, (
        "deploy/clearinghouse/compose.yaml Batteries build.context SHAs must match "
        f"deploy/dev-stack/compose.yaml ({batteries}), found {sorted(battery_shas)}"
    )
    assert f"node:{node[:7]}" in house, (
        f"deploy/clearinghouse/compose.yaml node: image tag must be the dev-stack pin prefix node:{node[:7]}"
    )
    assert f"batteries:{batteries[:7]}" in house, (
        "deploy/clearinghouse/compose.yaml batteries: image tag must be the dev-stack pin prefix "
        f"batteries:{batteries[:7]}"
    )


def test_compose_image_tags_are_the_git_sha_prefix() -> None:
    pins = {pin.upstream.key: pin for pin in CHECK["load_pins"](ROOT)}
    compose = (ROOT / "deploy" / "dev-stack" / "compose.yaml").read_text()
    assert f"node:{pins['node'].sha[:7]}" in compose
    assert f"clearinghouse:{pins['batteries'].sha[:7]}" in compose


def test_upstream_baseline_names_each_pin_sha() -> None:
    pins = CHECK["load_pins"](ROOT)
    baseline = (ROOT / "docs" / "references" / "upstream-baseline.md").read_text()
    missing = [f"{pin.upstream.repo} {pin.sha}" for pin in pins if pin.sha not in baseline]
    assert not missing, f"docs/references/upstream-baseline.md must name the pin SHAs: {missing}"


def test_split_node_shas_fail_loudly(tmp_path: Path) -> None:
    compose = tmp_path / "deploy" / "dev-stack"
    compose.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["livepeer-gateway>=1.0.0", "livepeer-gateway>=2.0.0"]\n'
    )
    (compose / "compose.yaml").write_text(
        "https://github.com/livepeer/node.git#bbbbbbb\n"
        "https://github.com/livepeer/node.git#ccccccc\n"
        "https://github.com/livepeer/clearinghouse-batteries.git#ddddddd\n"
    )
    with pytest.raises(SystemExit, match="more than one version"):
        CHECK["load_pins"](tmp_path)


def test_a_newer_default_branch_is_an_update() -> None:
    github = FakeGitHub()
    pin = _pin("node", "f45d83fd68f73d195dffe8b45f6cac296d023c49")
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head="cafa3cee13d98e183ffeae27e10c2f31a75547cf",
        ahead=12,
        release_tag="v1.0.11",
        release_sha="cafa3cee13d98e183ffeae27e10c2f31a75547cf",
        release_ahead=12,
    )
    report = CHECK["probe"](github, pin)
    assert report.has_update
    assert report.head.ahead == 12
    assert report.release.label == "v1.0.11"


def test_an_older_release_is_not_an_update() -> None:
    """A latest release older than the version pin must not open an issue by itself."""
    github = FakeGitHub()
    pin = _pin("sdk", "1.1.0")
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        ahead=2,
        release_tag="v1.0.0",
        release_sha="44df06157fcdb864e37d971e8caba86b2a7dc92e",
        release_ahead=0,
        version_pin=True,
    )
    report = CHECK["probe"](github, pin)
    assert not report.has_update
    assert report.release is not None
    assert report.release.ahead == 0
    assert "release=none" in report.fingerprint
    body = CHECK["issue_body"](report)
    assert "0 commit(s) ahead" not in body


def test_a_prerelease_pin_still_sees_its_stable_release_as_newer() -> None:
    """The pin pattern accepts rc suffixes, so an rc pin must not suppress the stable tag."""
    key = CHECK["_version_key"]
    assert key("1.1.0rc1") < key("1.1.0")  # an rc pin sees v1.1.0 as newer
    assert key("1.1.0rc1") < key("1.1.0rc2")
    assert key("1.9.0") < key("1.10.0")  # numeric, not lexicographic
    github = FakeGitHub()
    pin = _pin("sdk", "1.1.0rc1")
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        ahead=2,
        release_tag="v1.1.0",
        release_sha="44df06157fcdb864e37d971e8caba86b2a7dc92e",
        version_pin=True,
    )
    report = CHECK["probe"](github, pin)
    assert report.has_update  # the stable tag is newer than the rc pin


def test_issue_body_names_the_pin_the_new_sha_and_the_compare_url() -> None:
    github = FakeGitHub()
    pin = _pin("batteries", "ca09e47c067682fb48c3f15425546fb6aa5b6659")
    head = "fb76150f502574f7d0d649ab2f14bc33b03d60e0"
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head=head,
        ahead=20,
        release_tag="v0.0.3",
        release_sha="03bc9fb5e15b073e68986ec0261e68d7ecd9598b",
        release_ahead=15,
    )
    report = CHECK["probe"](github, pin)
    body = CHECK["issue_body"](report)
    assert pin.sha in body
    assert head in body
    assert "v0.0.3" in body
    assert "03bc9fb5e15b073e68986ec0261e68d7ecd9598b" in body
    assert f"https://github.com/{pin.upstream.repo}/compare/{pin.sha}...{head}" in body
    assert "<!-- upstream-update: livepeer/clearinghouse-batteries -->" in body


def test_a_version_pin_tracker_never_counts_commits_against_the_version() -> None:
    """The release ``ahead`` is a flag and the head distance is from the tag, not the version."""
    github = FakeGitHub()
    pin = _pin("sdk", "1.1.0")
    head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    tag_sha = "cccccccccccccccccccccccccccccccccccccccc"
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head=head,
        ahead=5,  # five commits from the tag to main
        release_tag="v1.2.0",
        release_sha=tag_sha,
        version_pin=True,
    )
    report = CHECK["probe"](github, pin)
    body = CHECK["issue_body"](report)
    # The release row compares versions, not commits.
    assert "newer than the pinned version `1.1.0`" in body
    # The head row measures from the latest tag, and never claims commits "ahead the pin".
    assert "5 commit(s) ahead `v1.2.0`" in body
    assert "commit(s) ahead the pin" not in body
    assert "the same commit as the pin" not in body
    # The summary table shows the flag as a word, and no commit count for the version pin.
    table = CHECK["render"]([report])
    assert "v1.2.0 (newer)" in table
    assert "| — |" in table  # the Ahead column for the version pin


def test_notify_opens_one_issue_and_refreshes_it_instead_of_duplicating() -> None:
    github = FakeGitHub()
    pin = _pin("sdk", "1.1.0")
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head="7dc2a072e618fc526741ad22642e6034836edcc9",
        ahead=4,
        release_tag="v1.2.0",
        release_sha="7dc2a072e618fc526741ad22642e6034836edcc9",
        version_pin=True,
    )
    report = CHECK["probe"](github, pin)
    assert report.has_update
    first = CHECK["notify"](github, "NE-Build-Track/livepeer-builder-core", [report])
    assert first == ["opened #1 for livepeer/livepeer-python-gateway"]
    assert github.issues[0]["labels"] == [CHECK["LABEL"]]
    second = CHECK["notify"](github, "NE-Build-Track/livepeer-builder-core", [report])
    assert second == ["unchanged #1 for livepeer/livepeer-python-gateway"]
    assert len(github.issues) == 1
    github.issues[0]["labels"].append("triaged")
    moved = CHECK["Report"](
        pin=report.pin,
        default_branch=report.default_branch,
        head=CHECK["Ref"](
            sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            ahead=5,
            label="main HEAD",
            url="https://github.com/livepeer/livepeer-python-gateway/commit/aaaaaaaa",
        ),
        release=CHECK["Ref"](
            sha="cccccccccccccccccccccccccccccccccccccccc",
            ahead=1,
            label="v1.3.0",
            url="https://github.com/livepeer/livepeer-python-gateway/releases/tag/v1.3.0",
        ),
    )
    third = CHECK["notify"](github, "NE-Build-Track/livepeer-builder-core", [moved])
    assert third == ["updated #1 for livepeer/livepeer-python-gateway"]
    assert len(github.issues) == 1
    assert "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" in github.issues[0]["body"]
    assert github.issues[0]["labels"] == [CHECK["LABEL"], "triaged"]


def test_notify_closes_the_issue_when_the_pin_has_caught_up() -> None:
    github = FakeGitHub()
    pin = _pin("node", "f45d83fd68f73d195dffe8b45f6cac296d023c49")
    github.issues.append(
        {
            "number": 9,
            "user": {"login": CHECK["ACTIONS_BOT"]},
            "labels": [CHECK["LABEL"]],
            "state": "open",
            "title": "Upstream update: livepeer/node",
            "body": "<!-- upstream-update: livepeer/node -->\n<!-- upstream-fingerprint: head=old release=none -->\n",
        }
    )
    github.next_number = 10
    _wired(github, pin.upstream.repo, pin.sha, head=pin.sha, ahead=0)
    report = CHECK["probe"](github, pin)
    actions = CHECK["notify"](github, "NE-Build-Track/livepeer-builder-core", [report])
    assert actions == ["closed #9 for livepeer/node (pin caught up)"]
    assert github.issues[0]["state"] == "closed"
    assert any(path.endswith("/issues/9") and body.get("state") == "closed" for path, body in github.patched)


def test_main_report_only_does_not_open_issues() -> None:
    github = FakeGitHub()
    for item in CHECK["load_pins"](ROOT):
        ahead = 1 if item.upstream.key == "sdk" else 0
        head = "7dc2a072e618fc526741ad22642e6034836edcc9" if ahead else item.sha
        _wired(
            github,
            item.upstream.repo,
            item.sha,
            head=head,
            ahead=ahead,
        )
    assert CHECK["main"]([], github=github) == 0
    assert github.issues == []
    assert github.posted == []


def test_notify_only_changes_owned_trackers_even_beyond_page_ten() -> None:
    github = FakeGitHub()
    pin = _pin("sdk", "1.1.0")
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head="2222222",
        ahead=1,
        release_tag="v1.2.0",
        release_sha="2222222",
        version_pin=True,
    )
    report = CHECK["probe"](github, pin)
    notify = CHECK["notify"]
    repo = "owner/project"
    notify(github, repo, [report])
    tracker = github.issues[0]
    github.issues[:0] = [
        dict(tracker, number=2, user={"login": "contributor"}),
        dict(tracker, number=3, labels=[]),
        dict(tracker, number=4, pull_request={}),
        *(dict(tracker, number=number, body="unrelated") for number in range(5, 1006)),
    ]
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head="2222222",
        ahead=0,
        release_tag="v1.1.0",
        release_sha="2222222",
        version_pin=True,
    )
    assert notify(github, repo, [CHECK["probe"](github, pin)]) == [
        "closed #1 for livepeer/livepeer-python-gateway (pin caught up)"
    ]
    assert tracker["state"] == "closed"
    assert all(issue["state"] == "open" for issue in github.issues[:-1])


def test_partial_pin_bump_and_release_retag_refresh_the_same_tracker() -> None:
    github = FakeGitHub()
    pin = _pin("node", "1111111")
    _wired(github, pin.upstream.repo, pin.sha, head="3333333", ahead=3, release_tag="v1", release_ahead=3)
    report = CHECK["probe"](github, pin)
    notify = CHECK["notify"]
    repo = "owner/project"
    notify(github, repo, [report])
    moved = replace(report, pin=replace(pin, sha="2222222"))
    assert notify(github, repo, [moved]) == ["updated #1 for livepeer/node"]
    assert "2222222...3333333" in github.issues[0]["body"]
    github.issues[0]["state"] = "closed"
    assert notify(github, repo, [moved]) == ["unchanged #1 for livepeer/node"]
    assert github.issues[0]["state"] == "closed"
    github.issues[0]["body"] = github.issues[0]["body"].replace(
        moved.fingerprint, f"head={moved.head.sha}|release={moved.release.sha}"
    )
    assert notify(github, repo, [moved]) == ["unchanged #1 for livepeer/node"]
    retagged = replace(moved, release=replace(moved.release, label="v2"))
    assert notify(github, repo, [retagged]) == ["reopened #1 for livepeer/node"]
    assert github.issues[0]["state"] == "open"
    assert "[v2]" in github.issues[0]["body"]


def test_a_new_tag_behind_the_pin_does_not_reopen_a_dismissed_tracker() -> None:
    github = FakeGitHub()
    pin = _pin("sdk", "1.2.0")
    head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head=head,
        ahead=2,
        release_tag="v1.1.0",
        release_sha="44df06157fcdb864e37d971e8caba86b2a7dc92e",
        release_ahead=0,
        version_pin=True,
    )
    report = CHECK["probe"](github, pin)
    assert not report.has_update  # v1.1.0 is older than the 1.2.0 pin: not an update
    assert "44df061" not in report.fingerprint
    repo = "owner/project"
    assert CHECK["notify"](github, repo, [report]) == ["ok livepeer/livepeer-python-gateway at 1.2.0"]
    # A newer tag does reopen a dismissed tracker.
    newer = replace(report, release=replace(report.release, label="v1.3.0", ahead=1))
    assert newer.has_update
    assert CHECK["notify"](github, repo, [newer]) == ["opened #1 for livepeer/livepeer-python-gateway"]
    github.issues[0]["state"] = "closed"
    retagged = replace(
        newer,
        release=replace(
            newer.release,
            sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            label="v1.3.1",
            ahead=1,
            behind=20,
        ),
    )
    assert retagged.fingerprint != newer.fingerprint
    assert CHECK["notify"](github, repo, [retagged]) == ["reopened #1 for livepeer/livepeer-python-gateway"]
    assert github.issues[0]["state"] == "open"


def test_a_new_tag_behind_a_sha_pin_does_not_reopen_a_dismissed_tracker() -> None:
    """Node and Batteries: a newer tag still behind the pinned SHA is left out of the fingerprint."""
    github = FakeGitHub()
    pin = _pin("node", "7fafb26d98e8d767645896ca5b585e8b33e89ee7")
    head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        head=head,
        ahead=2,
        release_tag="v1.0.12",
        release_sha="44df06157fcdb864e37d971e8caba86b2a7dc92e",
        release_ahead=0,
        release_behind=12,
    )
    report = CHECK["probe"](github, pin)
    assert report.has_update  # main is ahead of the pin
    assert "44df061" not in report.fingerprint
    repo = "owner/project"
    assert CHECK["notify"](github, repo, [report]) == ["opened #1 for livepeer/node"]
    github.issues[0]["state"] = "closed"
    retagged = replace(
        report,
        release=replace(
            report.release,
            sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            label="v1.0.13",
            ahead=0,
            behind=20,
        ),
    )
    assert retagged.fingerprint == report.fingerprint
    assert CHECK["notify"](github, repo, [retagged]) == ["unchanged #1 for livepeer/node"]
    assert github.issues[0]["state"] == "closed"


def test_release_only_notification_links_to_its_commits() -> None:
    github = FakeGitHub()
    pin = _pin("node", "1111111")
    _wired(
        github,
        pin.upstream.repo,
        pin.sha,
        pin.sha,
        0,
        release_tag="v1",
        release_sha="2222222",
        release_ahead=1,
    )
    report = CHECK["probe"](github, pin)
    assert report.has_update
    assert f"/compare/{pin.sha}...2222222" in CHECK["issue_body"](report)


def _file(text: str) -> dict[str, str]:
    return {
        "encoding": "base64",
        "content": base64.b64encode(text.encode()).decode(),
        "type": "file",
    }


def test_main_and_a_release_branch_get_separate_trackers() -> None:
    github = FakeGitHub()
    pin = _pin("node", "889d0fa4a5c35808032e42d0983f5d6f03ced7ff")
    _wired(github, pin.upstream.repo, pin.sha, head="cafa3cee13d98e183ffeae27e10c2f31a75547cf", ahead=15)
    report = CHECK["probe"](github, pin)
    actions = CHECK["notify"](
        github,
        "owner/project",
        [replace(report, ref="main"), replace(report, ref="releases/m4")],
    )
    assert actions == [
        "opened #1 for main livepeer/node",
        "opened #2 for releases/m4 livepeer/node",
    ]
    assert github.issues[0]["title"] == "Upstream update: livepeer/node (main)"
    assert "<!-- upstream-update: main livepeer/node -->" in github.issues[0]["body"]
    assert "<!-- upstream-update: releases/m4 livepeer/node -->" in github.issues[1]["body"]
    assert "- **Branch:** `releases/m4`" in github.issues[1]["body"]


def test_watched_branches_skip_a_ref_with_no_pin_files() -> None:
    github = FakeGitHub()
    repo = "owner/project"
    github.gets[f"/repos/{repo}/branches"] = [
        {"name": "tasks/m4/iss-28"},
        {"name": "releases/m4"},
        {"name": "main"},
        {"name": "releases/empty"},
    ]
    pyproject = '[project]\ndependencies = ["livepeer-gateway>=1.1.0"]\n'
    compose = (
        "https://github.com/livepeer/node.git#bbbbbbb\n"
        "https://github.com/livepeer/node.git#bbbbbbb\n"
        "https://github.com/livepeer/clearinghouse-batteries.git#ccccccc\n"
    )
    for ref in ("main", "releases/m4"):
        github.gets[(f"/repos/{repo}/contents/pyproject.toml", ref)] = _file(pyproject)
        github.gets[(f"/repos/{repo}/contents/deploy/dev-stack/compose.yaml", ref)] = _file(compose)
    github.missing.add((f"/repos/{repo}/contents/pyproject.toml", "releases/empty"))
    github.missing.add((f"/repos/{repo}/contents/deploy/dev-stack/compose.yaml", "releases/empty"))
    for key in ("sdk", "node", "batteries"):
        pin = _pin(key, {"sdk": "1.1.0", "node": "bbbbbbb", "batteries": "ccccccc"}[key])
        _wired(
            github,
            pin.upstream.repo,
            pin.sha,
            head=pin.sha,
            ahead=0,
            version_pin=pin.upstream.version_pin,
        )
    scan = CHECK["reports_for_watched_branches"](github, repo)
    assert scan.errors == []
    reports = scan.reports
    assert [report.ref for report in reports] == [
        "main",
        "main",
        "main",
        "releases/m4",
        "releases/m4",
        "releases/m4",
    ]
    assert [report.repo for report in reports] == [
        "livepeer/livepeer-python-gateway",
        "livepeer/node",
        "livepeer/clearinghouse-batteries",
    ] * 2
    assert not CHECK["is_watched_branch"]("tasks/m4/iss-28")
    assert CHECK["is_watched_branch"]("releases/final")


def _pin_files(pyproject: str, compose: str) -> dict[str, str]:
    return {
        "pyproject.toml": pyproject,
        "deploy/dev-stack/compose.yaml": compose,
    }


def _pyproject(*requirements: str, after: str = "") -> str:
    listed = ", ".join(json.dumps(each) for each in requirements)
    return f"[project]\ndependencies = [{listed}]{after}\n"


SDK_BY_VERSION = "livepeer-gateway>=1.1.0"
PYPROJECT = _pyproject(SDK_BY_VERSION)
COMPOSE = (
    "https://github.com/livepeer/node.git#bbbbbbb\n"
    "https://github.com/livepeer/node.git#bbbbbbb\n"
    "https://github.com/livepeer/clearinghouse-batteries.git#ccccccc\n"
)


def _put_pins(github: FakeGitHub, repo: str, ref: str, files: dict[str, str]) -> None:
    for path, text in files.items():
        github.gets[(f"/repos/{repo}/contents/{path}", ref)] = _file(text)


def _wire_known_pins(github: FakeGitHub, extra: tuple[tuple[str, str], ...] = ()) -> None:
    pins = (("sdk", "1.1.0"), ("node", "bbbbbbb"), ("batteries", "ccccccc"), *extra)
    for key, sha in pins:
        pin = _pin(key, sha)
        _wired(
            github,
            pin.upstream.repo,
            pin.sha,
            head="2222222",
            ahead=1,
            version_pin=pin.upstream.version_pin,
        )


def _tracker(number: int, identity: str) -> dict[str, Any]:
    return {
        "number": number,
        "user": {"login": CHECK["ACTIONS_BOT"]},
        "labels": [CHECK["LABEL"]],
        "state": "open",
        "title": f"Upstream update: {identity}",
        "body": f"<!-- upstream-update: {identity} -->\n",
    }


def test_one_bad_ref_does_not_drop_the_branches_around_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing file or a split SHA on one ref still notifies the refs that parsed."""
    github = FakeGitHub()
    repo = "owner/project"
    github.gets[f"/repos/{repo}/branches"] = [
        {"name": "main"},
        {"name": "releases/final"},
        {"name": "releases/m4"},
    ]
    for ref in ("main", "releases/m4"):
        _put_pins(github, repo, ref, _pin_files(PYPROJECT, COMPOSE))
    github.missing.add((f"/repos/{repo}/contents/pyproject.toml", "releases/final"))
    split = (
        "https://github.com/livepeer/node.git#bbbbbbb\n"
        "https://github.com/livepeer/node.git#ddddddd\n"
        "https://github.com/livepeer/clearinghouse-batteries.git#ccccccc\n"
    )
    _put_pins(github, repo, "releases/final", {"deploy/dev-stack/compose.yaml": split})
    _wire_known_pins(github)
    github.issues.extend(
        [
            _tracker(6, "livepeer/node"),
            _tracker(7, "archive/old livepeer/node"),
            _tracker(8, "releases/retired livepeer/node"),
        ]
    )
    github.gets[(f"/repos/{repo}/contents/pyproject.toml", "archive/old")] = _file("still here")
    github.gone.add("releases/retired")
    github.next_number = 9
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert CHECK["main"](["--branches", "--notify", "--repository", repo], github=github) == 1
    bodies = [issue["body"] for issue in github.issues]
    assert any("upstream-update: main " in body for body in bodies)
    assert any("upstream-update: releases/m4 " in body for body in bodies)
    assert any("upstream-update: releases/final livepeer/clearinghouse-batteries" in body for body in bodies)
    assert not any("upstream-update: releases/final livepeer/node" in body for body in bodies)
    by_number = {issue["number"]: issue for issue in github.issues}
    assert by_number[6]["state"] == "open"
    assert by_number[7]["state"] == "open"
    assert by_number[8]["state"] == "closed"
    scan = CHECK["reports_for_watched_branches"](github, repo)
    assert any("releases/final" in error and "pyproject.toml is missing" in error for error in scan.errors)
    assert any(report.ref == "releases/m4" and report.repo == "livepeer/node" for report in scan.reports)
    assert any(
        report.ref == "releases/final" and report.repo == "livepeer/clearinghouse-batteries"
        for report in scan.reports
    )
    assert not any(
        report.ref == "releases/final" and report.repo == "livepeer/node" for report in scan.reports
    )


SDK_BY_SHA = (
    "livepeer-gateway @ git+https://github.com/livepeer/livepeer-python-gateway.git"
    "@2017a80c740af5fcb0fef4ee84659af9b07fb90c"
)


def test_one_run_reads_a_branch_that_pins_the_sdk_by_sha_and_one_that_pins_it_by_version() -> None:
    """The daily run reads every branch with main's copy of the script. releases/m4 moved to the PyPI
    requirement before main did, and each copy then failed on the other's branch."""
    github = FakeGitHub()
    repo = "owner/project"
    github.gets[f"/repos/{repo}/branches"] = [{"name": "main"}, {"name": "releases/m4"}]
    _put_pins(github, repo, "main", _pin_files(_pyproject(SDK_BY_SHA), COMPOSE))
    _put_pins(github, repo, "releases/m4", _pin_files(PYPROJECT, COMPOSE))
    _wire_known_pins(github)
    sdk = "livepeer/livepeer-python-gateway"
    sha = SDK_BY_SHA.rpartition("@")[2]
    github.gets[f"/repos/{sdk}/commits/{sha}"] = {"sha": sha}
    github.gets[f"/repos/{sdk}/compare/{sha}...2222222"] = {"ahead_by": 8, "behind_by": 0}
    scan = CHECK["reports_for_watched_branches"](github, repo)
    assert scan.errors == []
    found = {report.ref: report for report in scan.reports if report.repo == sdk}
    assert (found["main"].pin.sha, found["main"].head.ahead) == (sha, 8)
    assert found["main"].has_update and not found["main"].pin.upstream.version_pin
    assert "Installed by git SHA" in CHECK["issue_body"](found["main"])
    assert found["releases/m4"].pin.sha == "1.1.0" and found["releases/m4"].pin.upstream.version_pin
    assert not found["releases/m4"].has_update  # commits with no newer release are none, for a version


def _sdk(pyproject: str) -> Any:
    return CHECK["pins_from_texts"](_pin_files(pyproject, COMPOSE))[0]


def test_an_sdk_pinned_both_ways_or_neither_is_an_error() -> None:
    with pytest.raises(SystemExit, match="both by version and by git SHA"):
        _sdk(_pyproject(SDK_BY_SHA, SDK_BY_VERSION))
    with pytest.raises(SystemExit, match="has no livepeer/livepeer-python-gateway version"):
        _sdk(_pyproject("livepeer-gateway"))
    with pytest.raises(SystemExit, match="is not valid TOML"):
        _sdk(f'"{SDK_BY_VERSION}",')


def test_a_pin_in_a_comment_is_not_read() -> None:
    """Only what TOML says is a string is read. ``]#`` starts a comment too (#314 review)."""
    for commented in (
        f"# was {SDK_BY_SHA}\n" + PYPROJECT,
        _pyproject(SDK_BY_VERSION, after=f"  # was {SDK_BY_SHA}"),
        _pyproject(SDK_BY_VERSION, after=f"# was {SDK_BY_SHA}"),
        f'[project]\ndependencies = [\n  "{SDK_BY_VERSION}",# {SDK_BY_SHA}\n]\n',
    ):
        sdk = _sdk(commented)
        assert sdk.sha == "1.1.0" and sdk.upstream.version_pin
    assert _sdk(_pyproject(SDK_BY_SHA)).sha == SDK_BY_SHA[-40:]


def test_only_the_arrays_that_install_something_are_read() -> None:
    """A string elsewhere in the file installs nothing, and an extra or a dependency group does (#314 review)."""
    noted = PYPROJECT + f'[tool.migration]\nprevious = "{SDK_BY_SHA}"\n'
    sdk = _sdk(noted)
    assert sdk.sha == "1.1.0" and sdk.upstream.version_pin
    for elsewhere in (
        f'[project]\ndependencies = []\n[project.optional-dependencies]\nsdk = ["{SDK_BY_VERSION}"]\n',
        f'[project]\ndependencies = []\n[dependency-groups]\ndev = ["{SDK_BY_VERSION}"]\n',
    ):
        assert _sdk(elsewhere).sha == "1.1.0"
    with pytest.raises(SystemExit, match="has no livepeer/livepeer-python-gateway version"):
        _sdk(f'[tool.note]\nwas = "{SDK_BY_VERSION}"\n')


def test_a_named_ref_is_no_sha_and_its_start_is_not_probed() -> None:
    """``2017a80'fix`` is a legal ref name, and inside a double-quoted TOML string the apostrophe ends
    nothing. Reading ``2017a80`` from it would compare an unrelated commit (#314 review)."""
    for name in ("-fix", "+fix", "/fix", "'fix", "#fix", " fix"):
        with pytest.raises(SystemExit, match="has no livepeer/livepeer-python-gateway git SHA"):
            _sdk(_pyproject(SDK_BY_SHA + name))
    short = SDK_BY_SHA[:-33]  # seven characters of the SHA
    with pytest.raises(SystemExit, match="is a named ref"):
        _sdk(_pyproject(short + "'fix"))
    assert _sdk(_pyproject(short)).sha == SDK_BY_SHA[-40:-33]
    with pytest.raises(SystemExit, match="is a named ref"):
        _sdk(_pyproject(SDK_BY_SHA.rpartition("@")[0] + "@main"))


def test_restoring_a_deleted_branch_reopens_the_tracker() -> None:
    """The closed body must not keep the live fingerprint, or the restore looks unchanged."""
    github = FakeGitHub()
    repo = "owner/project"
    pin = _pin("node", "bbbbbbb")
    _wired(github, pin.upstream.repo, pin.sha, head="2222222", ahead=1)
    report = replace(CHECK["probe"](github, pin), ref="releases/m4")
    github.issues.append(
        {
            "number": 4,
            "user": {"login": CHECK["ACTIONS_BOT"]},
            "labels": [CHECK["LABEL"]],
            "state": "open",
            "title": CHECK["issue_title"](report),
            "body": CHECK["issue_body"](report),
        }
    )
    github.gone.add("releases/m4")
    github.next_number = 5
    closed = CHECK["notify"](github, repo, [], watched=["main"])
    assert closed == ["closed #4 for releases/m4 livepeer/node (branch gone)"]
    assert f"upstream-fingerprint: {CHECK['GONE_FINGERPRINT']}" in github.issues[0]["body"]
    assert report.fingerprint not in github.issues[0]["body"]
    assert github.issues[0]["state"] == "closed"
    github.gone.remove("releases/m4")
    reopened = CHECK["notify"](github, repo, [report], watched=["main", "releases/m4"])
    assert reopened == ["reopened #4 for releases/m4 livepeer/node"]
    assert github.issues[0]["state"] == "open"
    assert "is gone" not in github.issues[0]["body"]
    assert report.fingerprint in github.issues[0]["body"]


def test_a_pin_file_that_is_not_utf8_does_not_stop_the_other_branches() -> None:
    github = FakeGitHub()
    repo = "owner/project"
    github.gets[f"/repos/{repo}/branches"] = [{"name": "releases/bad"}, {"name": "releases/m4"}]
    _put_pins(github, repo, "releases/m4", _pin_files(PYPROJECT, COMPOSE))
    github.gets[(f"/repos/{repo}/contents/pyproject.toml", "releases/bad")] = {
        "encoding": "base64",
        "content": base64.b64encode(b"\xff\xfe").decode(),
        "type": "file",
    }
    _put_pins(github, repo, "releases/bad", {"deploy/dev-stack/compose.yaml": COMPOSE})
    _wire_known_pins(github)
    scan = CHECK["reports_for_watched_branches"](github, repo)
    assert any("releases/bad" in error and "UTF-8" in error for error in scan.errors)
    assert any(report.ref == "releases/m4" and report.repo == "livepeer/node" for report in scan.reports)
    assert any(
        report.ref == "releases/bad" and report.repo == "livepeer/clearinghouse-batteries"
        for report in scan.reports
    )


def test_an_upstream_failure_on_one_ref_keeps_the_next() -> None:
    github = FakeGitHub()
    repo = "owner/project"
    github.gets[f"/repos/{repo}/branches"] = [
        {"name": "main"},
        {"name": "releases/final"},
        {"name": "releases/m4"},
    ]
    for ref in ("main", "releases/m4"):
        _put_pins(github, repo, ref, _pin_files(PYPROJECT, COMPOSE))
    final = (
        "https://github.com/livepeer/node.git#eeeeeee\n"
        "https://github.com/livepeer/node.git#eeeeeee\n"
        "https://github.com/livepeer/clearinghouse-batteries.git#ccccccc\n"
    )
    _put_pins(github, repo, "releases/final", _pin_files(PYPROJECT, final))
    _wire_known_pins(github, extra=(("node", "eeeeeee"),))
    github.missing.add("/repos/livepeer/node/compare/eeeeeee...2222222")
    scan = CHECK["reports_for_watched_branches"](github, repo)
    assert any("releases/final" in error and "livepeer/node" in error for error in scan.errors)
    assert any(report.ref == "releases/m4" and report.repo == "livepeer/node" for report in scan.reports)
    assert any(
        report.ref == "releases/final" and report.repo == "livepeer/livepeer-python-gateway"
        for report in scan.reports
    )
    assert not any(
        report.ref == "releases/final" and report.repo == "livepeer/node" for report in scan.reports
    )


def test_main_keeps_upstream_reads_and_issue_writes_on_their_own_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = FakeGitHub()
    destination = FakeGitHub()
    monkeypatch.setenv("UPSTREAM_GITHUB_TOKEN", "upstream-read")
    monkeypatch.setenv("GITHUB_TOKEN", "destination-write")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    for pin in CHECK["load_pins"]():
        _wired(
            upstream,
            pin.upstream.repo,
            pin.sha,
            "2222222",
            1,
            release_tag="v9.9.9" if pin.upstream.version_pin else None,
            release_sha="2222222",
            version_pin=pin.upstream.version_pin,
        )
    clients = {"upstream-read": upstream, "destination-write": destination}
    with patch.dict(CHECK["main"].__globals__, GitHub=lambda token: clients[token]):
        assert CHECK["main"](["--notify", "--repository", "owner/project"]) == 0
    assert upstream.posted == []
    assert len(destination.issues) == 3
