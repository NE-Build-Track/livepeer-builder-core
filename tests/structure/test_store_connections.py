"""What the store writes on its one-statement connections is one statement (``store/connections.py``)."""

import ast
from pathlib import Path

import pytest

STORE = Path(__file__).resolve().parents[2] / "src" / "livepeer_builder" / "store"
LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.comprehension)


def alone(tree: ast.AST) -> list[ast.AsyncWith]:
    """Each ``async with self.single.begin()``."""
    blocks = [node for node in ast.walk(tree) if isinstance(node, ast.AsyncWith)]
    return [
        block
        for block in blocks
        if any(ast.unparse(item.context_expr) == "self.single.begin()" for item in block.items)
    ]


def one_statement(block: ast.AsyncWith) -> bool:
    inside = [node for statement in block.body for node in ast.walk(statement)]
    awaited = [node for node in inside if isinstance(node, ast.Await)]
    return len(awaited) == 1 and not any(isinstance(node, LOOPS) for node in inside)


def test_the_store_writes_on_its_one_statement_connections() -> None:
    """The rule below reads the source: it would pass if the name it looks for had changed."""
    assert sum(len(alone(ast.parse(path.read_text()))) for path in STORE.glob("*.py")) >= 10


@pytest.mark.parametrize("path", sorted(STORE.glob("*.py")), ids=lambda path: path.name)
def test_a_write_on_a_one_statement_connection_is_one_statement(path: Path) -> None:
    for block in alone(ast.parse(path.read_text())):
        assert one_statement(block), (
            f"store/{path.name}:{block.lineno} runs more than one statement in self.single.begin(). On "
            "PostgreSQL each one commits by itself there, so a failure between two leaves the first. Use "
            "self.engine.begin(), which is one transaction."
        )


@pytest.mark.parametrize(
    "body",
    ["await conn.execute(a)\n    await conn.execute(b)", "for row in rows:\n        await conn.execute(row)"],
    ids=["two statements", "a loop"],
)
def test_the_rule_finds_more_than_one_statement(body: str) -> None:
    source = f"async def write(self):\n  async with self.single.begin() as conn:\n    {body}\n"
    [block] = alone(ast.parse(source))
    assert not one_statement(block)
