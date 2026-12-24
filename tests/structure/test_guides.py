"""The guides name only what exists: commands, settings, routes, one release, and the image the stack builds.

A reader follows these pages without the code beside them, so a renamed setting or a removed route would
stop them with nothing to look at. What a command prints is not checked here: each guide says how it was run.
The other way round, RELIABILITY.md is where they send the reader for all of them, so it leaves none out.
"""

import argparse
import ast
import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from livepeer_builder import EngineSettings
from livepeer_builder.cli import _parser
from livepeer_builder.config import ENV_PREFIX

ROOT = Path(__file__).resolve().parents[2]
RELIABILITY = ROOT / "docs" / "RELIABILITY.md"
GUIDES = sorted(path for path in (ROOT / "docs" / "guides").glob("*.md") if path.name != "index.md")
SHELL = re.compile(r"^```sh\n(.*?)^```", re.MULTILINE | re.DOTALL)
BASH = shutil.which("bash") or "/bin/bash"
PLACEHOLDER = re.compile(r"<[^<>\n]+>")  # what the reader replaces, such as <ETH>
FILLED = "00000000-0000-0000-0000-000000000000"  # in a placeholder's place: a job's id has to be a UUID
LEVELS = {"exception": "error"}  # the method's name is the level's, but for this one
COMMAND = re.compile(r"(?:^|[(`]|\bengine |:\S+ )lpb ([a-z][^|>`)#;&\n]*)", re.MULTILINE)
SETTING = re.compile(rf"\b{ENV_PREFIX}[A-Z0-9_]*[A-Z0-9]\b(?!_?\*)")
ROUTE = re.compile(r"/v1/[\w/{}$-]+|(?<![\w.])/(?:readyz|livez)\b")
SAVED = re.compile(r" > (?!/dev/)[\w./-]+")
RELEASE = re.compile(r"(?:==|--branch v|livepeer-builder-core/v|release |livepeer-builder:)(\d+\.\d+\.\d+)")


def _shell(page: Path) -> str:
    return "\n".join(SHELL.findall(page.read_text()))


def _segments(route: str) -> list[str]:
    """A route with each part a caller fills in (``{id}``, ``$TENANT``, ``alice``) left to match anything."""
    return ["*" if part[:1] in "{$" else part for part in route.strip("/").split("/")]


def _served() -> list[list[str]]:
    paths: set[str] = set()
    for spec in ("openapi.json", "openapi-clearinghouse.json"):
        paths |= set(json.loads((ROOT / "docs" / "generated" / spec).read_text())["paths"])
    return [_segments(path) for path in paths]


def _is_served(route: str, served: list[list[str]]) -> bool:
    asked = _segments(route)
    return any(
        len(path) == len(asked) and all("*" in (a, b) or a == b for a, b in zip(asked, path, strict=True))
        for path in served
    )


def _accepts(words: list[str]) -> bool:
    try:
        _parser().parse_args(words)
    except SystemExit as ended:
        return ended.code == 0  # --help and --version end the parse too
    return True


@pytest.mark.parametrize("page", GUIDES, ids=lambda page: page.name)
def test_every_command_is_one_lpb_has(page: Path) -> None:
    """A shell block's command parses whole. A sentence may name a command without its arguments."""
    text = page.read_text()
    run = [shlex.split(line) for line in COMMAND.findall(PLACEHOLDER.sub(FILLED, _shell(page)))]
    named = [[*line.strip().split(), "--help"] for line in COMMAND.findall(SHELL.sub("", text))]
    assert [words for words in run + named if not _accepts(words)] == [], page.name


@pytest.mark.parametrize("page", GUIDES, ids=lambda page: page.name)
def test_every_setting_is_one_the_engine_reads(page: Path) -> None:
    known = {ENV_PREFIX + name.upper() for name in EngineSettings.model_fields}
    assert set(SETTING.findall(page.read_text())) - known == set(), page.name


@pytest.mark.parametrize("page", GUIDES, ids=lambda page: page.name)
def test_every_route_is_served(page: Path) -> None:
    served = [*_served(), ["livez"]]
    text = PLACEHOLDER.sub("$X", page.read_text())
    routes = {route.rstrip("/") for route in ROUTE.findall(text)}
    # The app's own path in a job, not a route of the engine's.
    routes -= {"/v1/chat/completions", "/v1/embeddings"}
    assert {route for route in routes if not _is_served(route, served)} == set(), page.name


@pytest.mark.parametrize("page", GUIDES, ids=lambda page: page.name)
def test_every_shell_block_parses(page: Path) -> None:
    for block in SHELL.findall(page.read_text()):
        script = PLACEHOLDER.sub("X", block)
        parsed = subprocess.run(  # noqa: S603 - the guide's own block, parsed and not run
            [BASH, "-n"], input=script, capture_output=True, text=True, check=False
        )
        assert parsed.returncode == 0, f"{page.name}: {parsed.stderr}\n{block}"


@pytest.mark.parametrize("page", GUIDES, ids=lambda page: page.name)
def test_no_step_replaces_a_saved_file(page: Path) -> None:
    """A key is shown once. A step that saves one and is run again would leave an error in its place."""
    text = _shell(page)
    saved = SAVED.search(text)
    if saved is not None:
        assert "set -C" in text[: saved.start()], (
            f"{page.name}: {saved.group().strip()} comes before `set -C`"
        )
    assert re.search(r"\bmv ", text) is None, (
        f"{page.name}: `set -C` does not stop `mv` from replacing a file"
    )


def test_the_guides_name_one_release() -> None:
    """A release changes the version on every page, or a reader installs one and clones another."""
    named = {page.name: set(RELEASE.findall(page.read_text())) for page in GUIDES}
    assert len(set().union(*named.values())) == 1, named


def test_the_signer_image_is_the_one_the_stack_builds() -> None:
    compose = (ROOT / "deploy" / "dev-stack" / "compose.yaml").read_text()
    for image in re.findall(
        r"livepeer-builder-dev/[\w-]+:\w+", _shell(ROOT / "docs/guides/payments-setup.md")
    ):
        assert image in compose, image


def _rows(heading: str) -> list[list[str]]:
    """The cells of each table row in one section of RELIABILITY.md, up to the next heading."""
    section = re.split(r"^#{2,3} ", RELIABILITY.read_text().split(f"{heading}\n", 1)[1], flags=re.M)[0]
    return [
        [cell.strip() for cell in line.split("|")[1:-1]] for line in section.splitlines() if line[:1] == "|"
    ]


def _logged() -> dict[str, str]:
    """Each event the source writes, with its level: ``extra={"event": ...}``, and a key change's ``_audit``."""
    events: dict[str, str] = {}
    for path in sorted((ROOT / "src").rglob("*.py")):
        for call in ast.walk(ast.parse(path.read_text())):
            if not isinstance(call, ast.Call):
                continue
            name = ast.unparse(call.func).rpartition(".")[2]
            if name == "_audit":
                events[ast.literal_eval(call.args[0])] = "info"
            for extra in (word.value for word in call.keywords if word.arg == "extra"):
                for key, value in (
                    zip(extra.keys, extra.values, strict=True) if isinstance(extra, ast.Dict) else ()
                ):
                    if key and ast.unparse(key) == "'event'" and isinstance(value, ast.Constant):
                        events[str(value.value)] = LEVELS.get(name, name)
    return events


def test_every_log_event_is_listed_with_its_level() -> None:
    """An operator who meets an event in the log looks it up there, and writes alerts from its level."""
    listed = {row[0].strip("`"): row[1] for row in _rows("### Log events")[2:]}
    assert listed == _logged()


def test_every_setting_is_listed() -> None:
    listed = set(SETTING.findall(" ".join(row[0] for row in _rows("## Configuration"))))
    assert {ENV_PREFIX + name.upper() for name in EngineSettings.model_fields} - listed == set()


def test_every_command_is_listed() -> None:
    def leaves(parser: argparse.ArgumentParser, name: str) -> list[str]:
        nested = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        below = [leaves(sub, f"{name} {word}") for action in nested for word, sub in action.choices.items()]
        return [leaf for found in below for leaf in found] or [name]

    listed = " ".join(row[0] for row in _rows("## Operations"))
    unlisted = {name for name in leaves(_parser(), "lpb") if f"`{name}" not in listed}
    assert unlisted == {"lpb gen-docs"}  # for this repository's developers, who have AGENTS.md
