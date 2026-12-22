"""The class diagrams drawn by hand show the code's own classes, methods and parameters.

The generated diagrams (``docs/generated/``) cannot drift: ``lpb gen-docs --check``. These can, so each
class of ``livepeer_builder`` they draw is compared with the class, and each ``<name>_py`` box with the
module ``http/<name>.py``. A name the package does not define is an
example, a framework's class or the label of a group, and is left alone.
"""

import importlib
import inspect
import pkgutil
import re
from pathlib import Path
from types import ModuleType

import pytest

import livepeer_builder

ROOT = Path(__file__).resolve().parents[2]
DOCS = ("docs/design-docs/interfaces-and-http-servers.md", "docs/design-docs/extending-the-engine.md")
MERMAID = re.compile(r"^```mermaid\n(classDiagram.*?)^```", re.MULTILINE | re.DOTALL)
CLASS = re.compile(r"^\s*class (\w+) \{\n(.*?)^\s*\}", re.MULTILINE | re.DOTALL)
METHOD = re.compile(r"[+-](async )?(\w+)\((.*?)\)")
MEMBER = re.compile(r"[+-](?:async )?(\w+)")


def _drawable() -> dict[str, type | ModuleType]:
    found: dict[str, type | ModuleType] = {}
    for module in pkgutil.walk_packages(livepeer_builder.__path__, "livepeer_builder."):
        if ".migrations" in module.name or module.name.endswith("__main__"):
            continue
        imported = importlib.import_module(module.name)
        if module.name.startswith("livepeer_builder.http."):
            found[module.name.rpartition(".")[2] + "_py"] = imported
        for name, each in vars(imported).items():
            if inspect.isclass(each) and each.__module__ == module.name:
                found[name] = each
    return found


DRAWABLE = _drawable()


def _drawn() -> list[tuple[str, str, str]]:
    """Each class of the package a diagram draws with a body: where, its name and its body."""
    drawn = []
    for doc in DOCS:
        text = (ROOT / doc).read_text()
        for block in MERMAID.finditer(text):
            line = text[: block.start()].count("\n") + 1
            drawn += [(f"{doc}:{line}", name, body) for name, body in CLASS.findall(block.group(1))]
    return [each for each in drawn if each[1] in DRAWABLE]


def _wrong(cls: type | ModuleType, body: str) -> list[str]:
    """What the drawn ``body`` says of ``cls`` that is not so."""
    wrong = []
    for line in body.splitlines():
        drawn = METHOD.match(line.strip())
        if drawn is None:
            continue
        is_async, name, shown = (
            bool(drawn[1]),
            drawn[2],
            [p.strip() for p in drawn[3].split(",") if p.strip()],
        )
        method = getattr(cls, name, None)
        if method is None:
            wrong.append(f"{cls.__name__} has no {name}()")
            continue
        real = [p for p in inspect.signature(method).parameters if p not in ("self", "cls")]
        if shown[-1:] == ["..."]:  # the rest is left out on purpose
            shown, real = shown[:-1], real[: len(shown) - 1]
        if shown != real:
            wrong.append(f"{cls.__name__}.{name} takes ({', '.join(real)}), drawn ({', '.join(shown)})")
        if inspect.iscoroutinefunction(method) is not is_async:
            wrong.append(f"{cls.__name__}.{name} is {'not ' if is_async else ''}async")
    if "<<interface>>" in body:
        wrong += _wrong_interface(cls, body)
    return wrong


def _wrong_interface(cls: type | ModuleType, body: str) -> list[str]:
    """An interface is a Protocol, and one drawn member by member shows every member it adds."""
    if not getattr(cls, "_is_protocol", False):
        return [f"{cls.__name__} is no Protocol, drawn as an interface"]
    drawn = {found[1] for line in body.splitlines() if (found := MEMBER.match(line.strip()))}
    members = {name for name in vars(cls) if not name.startswith("_")}
    left_out = sorted(members - drawn) if drawn else []  # none drawn: its box is a summary in words
    unknown = sorted(name for name in drawn if not hasattr(cls, name) and name != "for")  # "async for"
    return [f"{cls.__name__}.{name} is not drawn" for name in left_out] + [
        f"{cls.__name__} has no {name}" for name in unknown
    ]


@pytest.mark.parametrize(("where", "name", "body"), _drawn(), ids=lambda each: each.split("\n")[0])
def test_a_drawn_class_is_the_codes_own(where: str, name: str, body: str) -> None:
    wrong = _wrong(DRAWABLE[name], body)
    assert not wrong, f"{where} no longer matches the code. Correct the diagram: {wrong}"


def test_the_diagrams_are_found() -> None:
    """The comparison would pass on nothing at all, were the documents or the pattern to change."""
    assert len(_drawn()) > 50
