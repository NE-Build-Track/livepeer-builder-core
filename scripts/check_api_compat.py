"""Fail on a breaking change to the REST API since the newest release (ISS-29, D72 point 5).

Within ``/v1`` a change is additive: new routes, new optional fields, new codes and enum values, which
clients must tolerate. This compares the generated spec (``docs/generated/openapi.json``) with the one at
the newest ``v*`` tag and reports each break:

- an operation the release served and this one does not;
- a field of a success answer the release sent and this one does not;
- a request field or a parameter that this one requires and the release did not.

A break passes only when ``docs/contracts/rest.md`` lists it, word for word as reported, under
"Upgrading: the breaks the compatibility check allows", beside the decision that made it. With no
release tag there is nothing to compare.

    uv run python scripts/check_api_compat.py [--since TAG]
"""

import argparse
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SPEC = "docs/generated/openapi.json"
REST = ROOT / "docs" / "contracts" / "rest.md"
ALLOWED_HEADING = "### Upgrading: the breaks the compatibility check allows"
METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


def git(*args: str) -> str:
    """A git command in the repository: its output. The arguments are this script's own and a tag name."""
    run = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True)  # noqa: S603, S607
    return run.stdout


def newest_release() -> str | None:
    tags = git("tag", "--list", "v*", "--sort=-v:refname").split()
    return tags[0] if tags else None


def released_spec(tag: str) -> dict[str, Any]:
    return dict(json.loads(git("show", f"{tag}:{SPEC}")))


def operations(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each operation by ``METHOD /path``."""
    return {
        f"{method.upper()} {path}": operation
        for path, item in spec.get("paths", {}).items()
        for method, operation in item.items()
        if method in METHODS
    }


def resolved(spec: dict[str, Any], schema: dict[str, Any] | None) -> dict[str, Any]:
    """A schema with its ``$ref`` followed, and a nullable ``anyOf`` (a model or null) taken as the model."""
    seen = 0
    while schema and seen < 32:
        seen += 1
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            schema = spec.get("components", {}).get("schemas", {}).get(name, {})
            continue
        options = [option for option in schema.get("anyOf", ()) if option.get("type") != "null"]
        if "anyOf" in schema and len(options) == 1:
            schema = options[0]
            continue
        if schema.get("type") == "array" and "items" in schema:
            schema = schema["items"]
            continue
        return schema
    return schema or {}


def fields(spec: dict[str, Any], schema: dict[str, Any] | None) -> set[str]:
    return set(resolved(spec, schema).get("properties", {}))


def required(spec: dict[str, Any], schema: dict[str, Any] | None) -> set[str]:
    return set(resolved(spec, schema).get("required", ()))


def answers(operation: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any] | None]]:
    """Each success answer's JSON schema, by status."""
    for status, answer in operation.get("responses", {}).items():
        if str(status).startswith("2"):
            yield str(status), answer.get("content", {}).get("application/json", {}).get("schema")


def body(operation: dict[str, Any]) -> dict[str, Any] | None:
    content = operation.get("requestBody", {}).get("content", {})
    return next((media.get("schema") for media in content.values()), None)


def needed_parameters(operation: dict[str, Any]) -> set[str]:
    return {
        f"{parameter['in']} {parameter['name']}"
        for parameter in operation.get("parameters", ())
        if parameter.get("required") and parameter.get("in") != "path"
    }


def breaks(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Every break from ``old`` (the release) to ``new``, in a stable order."""
    found: list[str] = []
    before, after = operations(old), operations(new)
    for name in sorted(before):
        if name not in after:
            found.append(f"removed operation {name}")
            continue
        was, now = before[name], after[name]
        now_answers = dict(answers(now))
        for status, schema in answers(was):
            if status in now_answers:
                gone = fields(old, schema) - fields(new, now_answers[status])
                found += [f"removed response field {field} from {name} {status}" for field in sorted(gone)]
        added = required(new, body(now)) - required(old, body(was))
        found += [f"new required request field {field} in {name}" for field in sorted(added)]
        newly = needed_parameters(now) - needed_parameters(was)
        found += [f"new required parameter {parameter} in {name}" for parameter in sorted(newly)]
    return found


def allowed(rest: str) -> set[str]:
    """The breaks ``rest.md`` lists under its heading, one per bullet, in backticks."""
    if ALLOWED_HEADING not in rest:
        return set()
    section = rest.split(ALLOWED_HEADING, 1)[1].split("\n#", 1)[0]
    return {
        line.split("`")[1] for line in section.splitlines() if line.startswith("- `") and line.count("`") >= 2
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--since", help="the release to compare with (default: the newest v* tag)")
    args = parser.parse_args(argv)
    tag = args.since or newest_release()
    if tag is None:
        sys.stdout.write("api compat: no release tag to compare with\n")
        return 0
    current = json.loads((ROOT / SPEC).read_text())
    found = breaks(released_spec(tag), current)
    accepted = allowed(REST.read_text())
    unlisted = [each for each in found if each not in accepted]
    for each in found:
        sys.stdout.write(f"{'allowed' if each in accepted else 'BREAK'}: {each}\n")
    if unlisted:
        heading = ALLOWED_HEADING.removeprefix("### ")
        sys.stdout.write(
            f"api compat: {len(unlisted)} breaking change(s) since {tag} not listed in "
            f'docs/contracts/rest.md under "{heading}"\n'
        )
        return 1
    sys.stdout.write(f"api compat: ok since {tag} ({len(found)} allowed)\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
