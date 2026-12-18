"""Watch the SDK, livepeer/node and Batteries pins for newer default-branch commits and releases.

Pins are read from ``pyproject.toml`` (the SDK git SHA) and ``deploy/dev-stack/compose.yaml``
(node and Batteries git SHAs). Dependabot does not understand those git build contexts, so this
script is the check. The scheduled workflow opens or updates one ``upstream-update`` issue per
branch and dependency that has moved, and refreshes that issue instead of opening another.

    python scripts/check_upstream.py
    python scripts/check_upstream.py --notify   # GITHUB_TOKEN + GITHUB_REPOSITORY
    python scripts/check_upstream.py --branches --notify  # main and every releases/* branch
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.github.com"
LABEL = "upstream-update"
ACTIONS_BOT = "github-actions[bot]"
LABEL_COLOR = "fbca04"
LABEL_DESCRIPTION = "An upstream pin (SDK, node, or Batteries) has a newer commit or release"
USER_AGENT = "livepeer-builder-upstream-check"
MARKER = "<!-- upstream-update: {identity} -->"
FINGERPRINT = "<!-- upstream-fingerprint: {value} -->"
# A closed tracker for a deleted branch must not keep the live comparison. Restoring the
# branch with the same pin would otherwise match _same_comparison and stay closed.
GONE_FINGERPRINT = "branch-gone"
TITLE = "Upstream update: {repo}"

RequestFn = Callable[[str, str, dict[str, str] | None, Any | None], Any]


class GitHubError(RuntimeError):
    def __init__(
        self,
        method: str,
        path: str,
        status: int,
        body: str,
    ) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.body = body
        super().__init__(f"{method} {path} -> {status}: {body[:300]}")


@dataclass(frozen=True)
class Upstream:
    key: str
    repo: str
    title: str
    pin_file: str
    pin_pattern: str
    why: str
    # A version pin (PyPI requirement) has no git SHA to compare against: the checker watches
    # the repo's latest release tag instead of a pinned commit.
    version_pin: bool = False
    # How a watched branch that has not moved to the form above still pins the same dependency. One
    # run reads every branch with one copy of this script, so it has to know both forms.
    earlier: Upstream | None = None


# The node this engine pays is livepeer/node (D2), not go-livepeer. Each pattern captures the SHA
# the compose file or pyproject.toml actually builds or installs.
UPSTREAMS: tuple[Upstream, ...] = (
    Upstream(
        key="sdk",
        repo="livepeer/livepeer-python-gateway",
        title="Python gateway SDK",
        pin_file="pyproject.toml",
        pin_pattern=r"livepeer-gateway>=(\d+\.\d+\.\d+(?:rc\d+)?)",
        why="Installed from PyPI (1.1.0 is the first release with the payment-session callback; T1 closed)",
        version_pin=True,
        earlier=Upstream(  # main and releases/final
            key="sdk",
            repo="livepeer/livepeer-python-gateway",
            title="Python gateway SDK",
            pin_file="pyproject.toml",
            pin_pattern=(
                # everything after the ``@``, to the end of the requirement string: it is checked to be a SHA
                r"^\s*livepeer-gateway\s*@\s*git\+https://github\.com/livepeer/livepeer-python-gateway\.git"
                r"@(.+?)(?:\s+;.*)?$"  # an environment marker may follow, after a space
            ),
            why="Installed by git SHA (PyPI 1.0.0 lacks on_payment_session; tech debt T1)",
        ),
    ),
    Upstream(
        key="node",
        repo="livepeer/node",
        title="livepeer/node (signer and discovery)",
        pin_file="deploy/dev-stack/compose.yaml",
        pin_pattern=r"https://github.com/livepeer/node\.git#([0-9a-f]{7,40})",
        why="Dev-stack signer and livepeer-discovery; not go-livepeer (D2)",
    ),
    Upstream(
        key="batteries",
        repo="livepeer/clearinghouse-batteries",
        title="Clearinghouse Batteries",
        pin_file="deploy/dev-stack/compose.yaml",
        pin_pattern=r"https://github.com/livepeer/clearinghouse-batteries\.git#([0-9a-f]{7,40})",
        why="Dev-stack clearinghouse image, built from the git SHA",
    ),
)


@dataclass(frozen=True)
class Pin:
    upstream: Upstream
    sha: str
    occurrences: int


@dataclass(frozen=True)
class Ref:
    sha: str
    ahead: int
    label: str
    url: str
    behind: int = 0


@dataclass(frozen=True)
class Report:
    pin: Pin
    default_branch: str
    head: Ref
    release: Ref | None
    ref: str = ""

    @property
    def repo(self) -> str:
        return self.pin.upstream.repo

    @property
    def identity(self) -> str:
        """Tracker key. A pin on main and the same repo on releases/m4 are different issues."""
        if self.ref:
            return f"{self.ref} {self.repo}"
        return self.repo

    @property
    def has_update(self) -> bool:
        if self.pin.upstream.version_pin:
            # A version pin has no commit baseline: only a newer release tag is an update.
            return self.release is not None and self.release.ahead > 0
        if self.head.ahead > 0:
            return True
        return self.release is not None and self.release.ahead > 0

    @property
    def fingerprint(self) -> str:
        # A release that is not ahead of the pin is not part of the comparison. A new tag
        # that is still behind the pin must not reopen a dismissed tracker.
        release = "none"
        if self.release is not None and self.release.ahead > 0:
            release = f"{self.release.sha}@{self.release.label}"
        if self.pin.upstream.version_pin:
            return f"pin={self.pin.sha}|release={release}"
        return f"pin={self.pin.sha}|head={self.head.sha}|release={release}"


class GitHub:
    def __init__(
        self,
        token: str | None = None,
        request: RequestFn | None = None,
    ) -> None:
        self._token = token
        self._request = request or self._http

    def get(
        self,
        path: str,
        params: dict[str, str] | None = None,
    ) -> Any:
        return self._request("GET", path, params, None)

    def post(
        self,
        path: str,
        body: Mapping[str, Any],
    ) -> Any:
        return self._request("POST", path, None, body)

    def patch(
        self,
        path: str,
        body: Mapping[str, Any],
    ) -> Any:
        return self._request("PATCH", path, None, body)

    def _http(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None,
        body: Any | None,
    ) -> Any:
        if not path.startswith("/"):
            raise ValueError(f"GitHub path must be absolute: {path!r}")
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != "api.github.com":
            raise ValueError(f"refusing to open {url}")
        request = urllib.request.Request(  # noqa: S310
            url,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                raw = response.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise GitHubError(
                method=method,
                path=path,
                status=exc.code,
                body=detail,
            ) from None


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [found for each in value.values() for found in _strings(each)]
    if isinstance(value, list):
        return [found for each in value for found in _strings(each)]
    return []


def _requirements(document: Mapping[str, Any]) -> list[str]:
    """The requirement strings that decide what is installed: the project's dependencies, its extras and its
    dependency groups. A string anywhere else (a note of an earlier pin under ``[tool]``) installs nothing."""
    project = document.get("project")
    project = project if isinstance(project, dict) else {}
    return _strings(
        [project.get("dependencies"), project.get("optional-dependencies"), document.get("dependency-groups")]
    )


def _pin_in_text(
    upstream: Upstream,
    text: str,
    where: str,
) -> tuple[Pin | None, str | None]:
    """The pin of ``upstream`` in one file. A TOML file is parsed, and only its strings are read: what a
    string holds cannot be told from the raw text (a ``#`` or a quote in it, a comment after a ``]``)."""
    if where.endswith(".toml"):
        try:
            texts = _requirements(tomllib.loads(text))
        except tomllib.TOMLDecodeError as exc:
            return None, f"{where} is not valid TOML: {exc}"
    else:
        # a comment may name a pin that is not built
        texts = [re.sub(r"(?m)(^|[ \t,])#.*$", "", text)]
    return _pin_in_strings(upstream, texts, where)


def _pin_in_strings(
    upstream: Upstream,
    texts: Sequence[str],
    where: str,
) -> tuple[Pin | None, str | None]:
    found = [each for text in texts for each in re.findall(upstream.pin_pattern, text)]
    earlier = upstream.earlier
    if earlier is not None and any(re.search(earlier.pin_pattern, text) for text in texts):
        if found:
            return None, f"{where} pins {upstream.repo} both by version and by git SHA"
        return _pin_in_strings(earlier, texts, where)
    kind = "version" if upstream.version_pin else "git SHA"
    if where.endswith(".toml") and not upstream.version_pin:
        # the whole revision of the requirement: a tag or a branch is no SHA, and its start is not one either
        named = [rev for rev in found if not re.fullmatch(r"[0-9a-f]{7,40}", rev)]
        if named:
            return None, f"{where} has no {upstream.repo} {kind}: {sorted(set(named))} is a named ref"
    if not found:
        return None, f"{where} has no {upstream.repo} {kind}: {upstream.pin_pattern}"
    unique = set(found)
    if len(unique) != 1:
        return None, f"{where} pins {upstream.repo} to more than one {kind}: {sorted(unique)}"
    (sha,) = unique
    return (
        Pin(
            upstream=upstream,
            sha=sha,
            occurrences=len(found),
        ),
        None,
    )


def pins_from_texts(texts: Mapping[str, str]) -> list[Pin]:
    pins: list[Pin] = []
    for upstream in UPSTREAMS:
        pin, error = _pin_in_text(
            upstream,
            texts[upstream.pin_file],
            upstream.pin_file,
        )
        if error:
            raise SystemExit(error)
        assert pin is not None
        pins.append(pin)
    return pins


def load_pins(root: Path = ROOT) -> list[Pin]:
    texts: dict[str, str] = {}
    for upstream in UPSTREAMS:
        texts[upstream.pin_file] = (root / upstream.pin_file).read_text()
    return pins_from_texts(texts)


def is_watched_branch(name: str) -> bool:
    """main and release branches. GitHub schedules only the default branch, so one run reads these."""
    return name == "main" or name.startswith("releases/")


def watched_branches(github: GitHub, repository: str) -> list[str]:
    names: list[str] = []
    page = 1
    while True:
        batch = github.get(
            f"/repos/{repository}/branches",
            {"per_page": "100", "page": str(page)},
        )
        names.extend(str(item["name"]) for item in batch if is_watched_branch(str(item["name"])))
        if len(batch) < 100:
            break
        page += 1
    return sorted(names, key=lambda name: (name != "main", name))


def _pin_paths() -> list[str]:
    return list(dict.fromkeys(upstream.pin_file for upstream in UPSTREAMS))


def pins_on_ref(
    github: GitHub,
    repository: str,
    ref: str,
) -> tuple[list[Pin], list[str]] | None:
    """Pins on ``ref``, plus errors for files that are present but unreadable.

    None when every pin file is missing: the ref does not carry this checker. A 404 of one
    file keeps the pins parsed from the files that did load.
    """
    texts: dict[str, str] = {}
    missing: list[str] = []
    errors: list[str] = []
    for path in _pin_paths():
        try:
            payload = github.get(
                f"/repos/{repository}/contents/{path}",
                {"ref": ref},
            )
        except GitHubError as exc:
            if exc.status == 404 and "No commit found for the ref" in exc.body:
                raise
            if exc.status == 404:
                missing.append(path)
                continue
            raise
        if not isinstance(payload, dict) or payload.get("encoding") != "base64":
            errors.append(f"{ref}: {path} is not a file the checker can read")
            continue
        try:
            texts[path] = base64.b64decode(str(payload["content"])).decode()
        except (UnicodeDecodeError, ValueError) as exc:
            errors.append(f"{ref}: {path} is not UTF-8 text ({exc.__class__.__name__})")
            continue
    if not texts and not errors:
        return None
    for path in missing:
        errors.append(f"{ref}: {path} is missing")
    pins: list[Pin] = []
    for upstream in UPSTREAMS:
        text = texts.get(upstream.pin_file)
        if text is None:
            continue
        pin, error = _pin_in_text(
            upstream,
            text,
            f"{ref}: {upstream.pin_file}",
        )
        if error:
            errors.append(error)
            continue
        assert pin is not None
        pins.append(pin)
    return pins, errors


@dataclass(frozen=True)
class BranchScan:
    reports: list[Report]
    errors: list[str]
    watched: list[str]


def _failure_text(exc: BaseException) -> str:
    if isinstance(exc, SystemExit) and isinstance(exc.code, str):
        return exc.code
    return str(exc)


def reports_for_watched_branches(
    github: GitHub,
    repository: str,
    probe_with: GitHub | None = None,
) -> BranchScan:
    """One report per pin that parsed on main and each releases/* ref.

    A ref that fails to parse or to probe is named in ``errors`` and does not discard the
    reports already built, or the refs that follow it. ``probe_with`` reads the upstreams.
    """
    upstream = github if probe_with is None else probe_with
    reports: list[Report] = []
    errors: list[str] = []
    skipped: list[str] = []
    names = watched_branches(github, repository)
    for name in names:
        try:
            loaded = pins_on_ref(github, repository, name)
        except GitHubError as exc:
            errors.append(f"{name}: {_failure_text(exc)}")
            continue
        if loaded is None:
            skipped.append(name)
            continue
        pins, pin_errors = loaded
        errors.extend(pin_errors)
        for pin in pins:
            try:
                reports.append(replace(probe(upstream, pin), ref=name))
            except (GitHubError, SystemExit) as exc:
                errors.append(f"{name}: {pin.upstream.repo}: {_failure_text(exc)}")
    if skipped:
        sys.stderr.write("check_upstream: no pin files on " + ", ".join(skipped) + "\n")
    if not reports and not errors:
        raise SystemExit("check_upstream: no main or releases/* branch has the pin files")
    return BranchScan(
        reports=reports,
        errors=errors,
        watched=names,
    )


def _ref(
    github: GitHub,
    repo: str,
    pin_sha: str,
    target_sha: str,
    label: str,
    url: str,
) -> Ref:
    compare = github.get(f"/repos/{repo}/compare/{pin_sha}...{target_sha}")
    return Ref(
        sha=target_sha,
        ahead=int(compare["ahead_by"]),
        behind=int(compare["behind_by"]),
        label=label,
        url=url,
    )


def _distance(ref: Ref) -> str:
    """How a ref sits relative to the pin. A ref behind the pin is not "0 commits ahead"."""
    parts: list[str] = []
    if ref.ahead > 0:
        parts.append(f"{ref.ahead} commit(s) ahead")
    if ref.behind > 0:
        parts.append(f"{ref.behind} commit(s) behind")
    if not parts:
        return "the same commit as the pin"
    return " and ".join(parts) + " the pin"


def _version_distance(report: Report, ref: Ref) -> str:
    """Wording for a version pin, whose ``Ref.ahead`` is a flag, not a commit count.

    For a version pin the release ``Ref`` carries ``ahead=1`` to mean "newer than the pinned
    version", and the head ``Ref`` measures commits from the latest tag's commit, not from the
    pin. Saying "N commit(s) ahead the pin" for either would be wrong, so the tracker names the
    version comparison and the head's distance from the release tag instead.
    """
    if ref is report.release:
        if ref.ahead > 0:
            return f"newer than the pinned version `{report.pin.sha}`"
        return f"not newer than the pinned version `{report.pin.sha}`"
    # The head ref.
    parts: list[str] = []
    if ref.ahead > 0:
        parts.append(f"{ref.ahead} commit(s) ahead")
    if ref.behind > 0:
        parts.append(f"{ref.behind} commit(s) behind")
    if not parts:
        return "the same commit as the latest release"
    label = report.release.label if report.release is not None else "the latest release"
    return " and ".join(parts) + f" `{label}`"


def _version_key(version: str) -> tuple[int, ...]:
    """Comparable key for a release version: ``1.10.0`` is newer than ``1.9.0``.

    A prerelease suffix (``1.1.0rc1``) sorts *below* its stable release (``1.1.0``), so a pin
    of ``1.1.0rc1`` still sees the ``v1.1.0`` tag as newer; rc suffixes of the same core stay
    ordered (``rc1`` < ``rc2``). Key: ``(major, minor, patch, rc_rank)`` where ``rc_rank`` is
    ``N - 1000`` for ``rcN`` and ``0`` for a stable release, so any rc is below stable.
    """
    core, _, suffix = version.partition("rc")
    numbers = [int(chunk) if chunk.isdigit() else 0 for chunk in core.split(".")]
    while len(numbers) < 3:
        numbers.append(0)
    if suffix:
        digits = ""
        for char in suffix:
            if char.isdigit():
                digits += char
            else:
                break
        numbers.append((int(digits) if digits else 0) - 1000)
    else:
        numbers.append(0)
    return tuple(numbers)


def probe(github: GitHub, pin: Pin) -> Report:
    repo = pin.upstream.repo
    info = github.get(f"/repos/{repo}")
    default_branch = str(info["default_branch"])
    try:
        latest = github.get(f"/repos/{repo}/releases/latest")
    except GitHubError as exc:
        if exc.status != 404:
            raise
        latest = None
    if pin.upstream.version_pin:
        return _probe_version(github, pin, default_branch, latest)
    pin_sha = str(github.get(f"/repos/{repo}/commits/{pin.sha}")["sha"])
    head_sha = str(github.get(f"/repos/{repo}/commits/{default_branch}")["sha"])
    head = _ref(
        github,
        repo,
        pin_sha,
        head_sha,
        f"{default_branch} HEAD",
        f"https://github.com/{repo}/commit/{head_sha}",
    )
    release: Ref | None = None
    if latest is not None:
        tag = str(latest["tag_name"])
        tag_sha = str(github.get(f"/repos/{repo}/commits/{tag}")["sha"])
        release = _ref(
            github,
            repo,
            pin_sha,
            tag_sha,
            tag,
            str(latest.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}"),
        )
    return Report(
        pin=Pin(
            upstream=pin.upstream,
            sha=pin_sha,
            occurrences=pin.occurrences,
        ),
        default_branch=default_branch,
        head=head,
        release=release,
    )


def _probe_version(
    github: GitHub,
    pin: Pin,
    default_branch: str,
    latest: dict[str, Any] | None,
) -> Report:
    """A version pin has no commit to compare against: the pinned version is the baseline.

    ``Pin.sha`` holds the version (``1.1.0``). A latest release tag newer than the pin is an
    update. With a release, the default branch is compared against the tag's commit (unreleased
    commits); without one there is no baseline commit and the head carries no distance.
    """
    repo = pin.upstream.repo
    version = pin.sha
    head_sha = str(github.get(f"/repos/{repo}/commits/{default_branch}")["sha"])
    head_url = f"https://github.com/{repo}/commit/{head_sha}"
    release: Ref | None = None
    if latest is not None:
        tag = str(latest["tag_name"])
        tag_sha = str(github.get(f"/repos/{repo}/commits/{tag}")["sha"])
        newer = _version_key(tag.removeprefix("v")) > _version_key(version)
        release = Ref(
            sha=tag_sha,
            ahead=1 if newer else 0,
            behind=0,
            label=tag,
            url=str(latest.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}"),
        )
        head = _ref(
            github,
            repo,
            tag_sha,
            head_sha,
            f"{default_branch} HEAD",
            head_url,
        )
    else:
        head = Ref(
            sha=head_sha,
            ahead=0,
            behind=0,
            label=f"{default_branch} HEAD",
            url=head_url,
        )
    return Report(
        pin=Pin(
            upstream=pin.upstream,
            sha=version,
            occurrences=pin.occurrences,
        ),
        default_branch=default_branch,
        head=head,
        release=release,
    )


def compare_url(report: Report) -> str:
    if report.pin.upstream.version_pin:
        # No commit baseline for a version pin: link the latest release (or the default branch).
        target = report.release if report.release is not None else report.head
        return str(target.url)
    target = report.release if report.head.ahead == 0 and report.release else report.head
    return f"https://github.com/{report.repo}/compare/{report.pin.sha}...{target.sha}"


def issue_title(report: Report) -> str:
    title = TITLE.format(repo=report.repo)
    if report.ref:
        return f"{title} ({report.ref})"
    return title


def issue_body(report: Report) -> str:
    pin = report.pin
    version_pin = pin.upstream.version_pin
    distance = (lambda ref: _version_distance(report, ref)) if version_pin else _distance
    release_row = "_none_"
    if report.release is not None:
        rel = report.release
        release_row = f"[{rel.label}]({rel.url}) `{rel.sha}` ({distance(rel)})"
    branch_row = [f"- **Branch:** `{report.ref}`"] if report.ref else []
    return "\n".join(
        [
            MARKER.format(identity=report.identity),
            FINGERPRINT.format(value=report.fingerprint),
            "",
            f"{pin.upstream.title} (`{report.repo}`) has moved past this repository's pin.",
            "",
            *branch_row,
            f"- **Pinned in:** `{pin.upstream.pin_file}`",
            f"- **Why it is pinned this way:** {pin.upstream.why}",
            f"- **Current pin:** `{pin.sha}`",
            f"- **Default branch (`{report.default_branch}`):** [`{report.head.sha}`]({report.head.url})"
            f" ({distance(report.head)})",
            f"- **Latest release:** {release_row}",
            f"- **Compare:** {compare_url(report)}",
            "",
            "This is a notification only. Do not bump the pin in this issue: a pin change needs a",
            "reviewed PR (adapter tests, and for node the discovery fixture). Close the issue when",
            "the pin catches up; this check will reopen or refresh it if upstream moves again.",
            "",
        ]
    )


def _marker_identity(body: str) -> str | None:
    first = body.partition("\n")[0].rstrip("\r")
    prefix = "<!-- upstream-update: "
    suffix = " -->"
    if first.startswith(prefix) and first.endswith(suffix):
        return first[len(prefix) : -len(suffix)]
    return None


def _marker_in(body: str, report: Report) -> bool:
    return _marker_identity(body) == report.identity


def _branch_of(identity: str) -> str | None:
    """The branch in ``releases/m4 livepeer/node``. A marker with no branch has no space."""
    if " " not in identity:
        return None
    branch, repo = identity.rsplit(" ", 1)
    if not branch or repo.count("/") != 1:
        return None
    return branch


def _ref_is_gone(
    github: GitHub,
    repository: str,
    ref: str,
) -> bool:
    """True when the contents API has no such ref. A missing file on a live ref is not gone."""
    try:
        github.get(
            f"/repos/{repository}/contents/pyproject.toml",
            {"ref": ref},
        )
    except GitHubError as exc:
        if exc.status != 404:
            raise
        return "No commit found for the ref" in exc.body
    return False


def _fingerprint_in(body: str) -> str | None:
    match = re.search(r"<!-- upstream-fingerprint: (.+?) -->", body or "")
    return match.group(1) if match else None


def _same_comparison(issue: dict[str, Any], report: Report) -> bool:
    body = issue.get("body") or ""
    fingerprint = _fingerprint_in(body)
    if fingerprint == report.fingerprint:
        return True
    # Preserve dismissals made before the fingerprint included the pin and release tag.
    release = report.release
    old_release = release.sha if release and release.ahead > 0 else "none"
    release_text = f"[{release.label}](" if release else "_none_"
    return (
        issue["state"] == "closed"
        and fingerprint == f"head={report.head.sha}|release={old_release}"
        and f"- **Current pin:** `{report.pin.sha}`" in body
        and f"- **Latest release:** {release_text}" in body
    )


def _tracking_issues(github: GitHub, repository: str, creator: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = github.get(
            f"/repos/{repository}/issues",
            {"state": "all", "creator": creator, "labels": LABEL, "per_page": "100", "page": str(page)},
        )
        issues.extend(item for item in batch if "pull_request" not in item)
        if len(batch) < 100:
            break
        page += 1
    return issues


def _ensure_label(github: GitHub, repository: str) -> None:
    try:
        github.post(
            f"/repos/{repository}/labels",
            {
                "name": LABEL,
                "color": LABEL_COLOR,
                "description": LABEL_DESCRIPTION,
            },
        )
    except GitHubError as exc:
        if exc.status not in {409, 422}:
            raise


def _close_issue(
    github: GitHub,
    repository: str,
    issue: dict[str, Any],
    identity: str,
    message: str,
    fingerprint: str,
) -> None:
    number = int(issue["number"])
    github.post(
        f"/repos/{repository}/issues/{number}/comments",
        {"body": message},
    )
    github.patch(
        f"/repos/{repository}/issues/{number}",
        {
            "state": "closed",
            "state_reason": "completed",
            "body": "\n".join(
                [
                    MARKER.format(identity=identity),
                    FINGERPRINT.format(value=fingerprint),
                    "",
                    message,
                ]
            ),
        },
    )


def _close_gone_branches(
    github: GitHub,
    repository: str,
    trackers: Sequence[dict[str, Any]],
    watched: Collection[str],
) -> list[str]:
    """Close open trackers whose branch is not watched and no longer exists."""
    watching = set(watched)
    actions: list[str] = []
    for issue in trackers:
        if issue["state"] != "open":
            continue
        identity = _marker_identity(issue.get("body") or "")
        if identity is None:
            continue
        branch = _branch_of(identity)
        if branch is None or branch in watching:
            continue
        if not _ref_is_gone(github, repository, branch):
            continue
        message = f"`{branch}` is gone, so this tracker is closed."
        _close_issue(
            github,
            repository,
            issue,
            identity,
            message,
            GONE_FINGERPRINT,
        )
        actions.append(f"closed #{issue['number']} for {identity} (branch gone)")
    return actions


def notify(
    github: GitHub,
    repository: str,
    reports: Sequence[Report],
    creator: str = ACTIONS_BOT,
    watched: Collection[str] | None = None,
) -> list[str]:
    """Open, update or close one tracking issue per branch and dependency."""
    _ensure_label(github, repository)
    trackers = _tracking_issues(github, repository, creator)
    actions: list[str] = []
    for report in reports:
        existing = max(
            (issue for issue in trackers if _marker_in(issue.get("body") or "", report)),
            key=lambda issue: (issue["state"] == "open", issue["number"]),
            default=None,
        )
        if not report.has_update:
            if existing is not None and existing["state"] == "open":
                number = int(existing["number"])
                where = f" on `{report.ref}`" if report.ref else ""
                message = (
                    f"The pin in `{report.pin.upstream.pin_file}`{where} has caught up at `{report.pin.sha}`."
                )
                _close_issue(
                    github,
                    repository,
                    existing,
                    report.identity,
                    message,
                    report.fingerprint,
                )
                actions.append(f"closed #{number} for {report.identity} (pin caught up)")
            else:
                actions.append(f"ok {report.identity} at {report.pin.sha}")
            continue
        body = issue_body(report)
        title = issue_title(report)
        if existing is None:
            created = github.post(
                f"/repos/{repository}/issues",
                {"title": title, "body": body, "labels": [LABEL]},
            )
            actions.append(f"opened #{created['number']} for {report.identity}")
            continue
        number = int(existing["number"])
        if _same_comparison(existing, report):
            actions.append(f"unchanged #{number} for {report.identity}")
            continue
        changes = {"title": title, "body": body}
        reopened = existing["state"] == "closed"
        if reopened:
            changes["state"] = "open"
        github.patch(f"/repos/{repository}/issues/{number}", changes)
        github.post(
            f"/repos/{repository}/issues/{number}/comments",
            {"body": f"Updated the comparison for pin `{report.pin.sha}`. Compare: {compare_url(report)}"},
        )
        action = "reopened" if reopened else "updated"
        actions.append(f"{action} #{number} for {report.identity}")
    if watched is not None:
        actions.extend(
            _close_gone_branches(
                github,
                repository,
                trackers,
                watched,
            )
        )
    return actions


def render(reports: Sequence[Report], actions: Sequence[str] | None = None) -> str:
    headed = any(report.ref for report in reports)
    if headed:
        lines = [
            "| Branch | Dependency | Pin | Default branch | Ahead | Latest release | Update |",
            "| --- | --- | --- | --- | ---: | --- | --- |",
        ]
    else:
        lines = [
            "| Dependency | Pin | Default branch | Ahead | Latest release | Update |",
            "| --- | --- | --- | ---: | --- | --- |",
        ]
    for report in reports:
        version_pin = report.pin.upstream.version_pin
        release = "—"
        if report.release is not None:
            release = report.release.label
            if version_pin:
                # ahead is a flag for a version pin, not a commit count.
                if report.release.ahead > 0:
                    release += " (newer)"
            elif report.release.ahead > 0:
                release += f" (+{report.release.ahead})"
            elif report.release.behind > 0:
                release += f" ({report.release.behind} behind)"
        ahead = "—" if version_pin else str(report.head.ahead)
        cells = [
            report.repo,
            f"`{report.pin.sha[:12]}`",
            f"`{report.head.sha[:12]}`",
            ahead,
            release,
            "yes" if report.has_update else "no",
        ]
        if headed:
            cells.insert(0, f"`{report.ref}`")
        lines.append("| " + " | ".join(cells) + " |")
    if actions:
        lines.append("")
        lines.extend(f"- {action}" for action in actions)
    return "\n".join(lines) + "\n"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Open or update one tracking issue per dependency that has moved",
    )
    parser.add_argument(
        "--repository",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="owner/name that receives tracking issues (default: GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--branches",
        action="store_true",
        help="Read pins from main and every releases/* branch via the GitHub API",
    )
    return parser.parse_args(argv)


def token_from_env(env: Mapping[str, str] | None = None) -> str | None:
    """GITHUB_TOKEN for public upstreams. UPSTREAM_GITHUB_TOKEN if a private upstream needs a PAT."""
    source = os.environ if env is None else env
    return source.get("UPSTREAM_GITHUB_TOKEN") or source.get("GITHUB_TOKEN") or None


def main(argv: Sequence[str] | None = None, github: GitHub | None = None) -> int:
    args = parse_args(argv)
    failures: list[str] = []
    watched: list[str] | None = None
    if args.branches:
        if not args.repository:
            sys.stderr.write("check_upstream: --branches needs --repository or GITHUB_REPOSITORY\n")
            return 2
        # Branch contents are this repository (GITHUB_TOKEN). Upstream compares use the upstream
        # token when one is set. A test that injects one client uses it for both.
        reader = github or GitHub(token=os.environ.get("GITHUB_TOKEN") or token_from_env())
        upstream = github or GitHub(token=token_from_env())
        scan = reports_for_watched_branches(reader, args.repository, upstream)
        reports = scan.reports
        failures = scan.errors
        watched = scan.watched
    else:
        client = github or GitHub(token=token_from_env())
        reports = [probe(client, pin) for pin in load_pins()]
    actions: list[str] | None = None
    if args.notify:
        if not args.repository:
            sys.stderr.write("check_upstream: --notify needs --repository or GITHUB_REPOSITORY\n")
            return 2
        token = os.environ.get("GITHUB_TOKEN")
        if not token and github is None:
            sys.stderr.write("check_upstream: --notify needs GITHUB_TOKEN\n")
            return 2
        destination = github or GitHub(token=token)
        creator = ACTIONS_BOT
        if os.environ.get("GITHUB_ACTIONS") != "true":
            creator = destination.get("/user")["login"]
        actions = notify(
            destination,
            args.repository,
            reports,
            creator,
            watched=watched,
        )
    text = render(reports, actions)
    sys.stdout.write(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(text)
    if failures:
        for failure in failures:
            sys.stderr.write(f"check_upstream: {failure}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
