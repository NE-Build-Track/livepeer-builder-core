"""The PostgreSQL override for the Compose projects (deploy/postgres). It is not started in CI, so this
holds what a start would show too late. Read as text, as tests/structure/test_dev_stack.py reads the
dev stack's."""

import re
from pathlib import Path

import pytest

from livepeer_builder import EngineSettings

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
OVERLAY = (DEPLOY / "postgres" / "compose.yaml").read_text()


def test_the_engine_is_given_a_database_url_it_reads() -> None:
    (url,) = re.findall(r"LPB_DATABASE_URL: (\S+)", OVERLAY)
    url = url.replace("${LPB_POSTGRES_PASSWORD}", "0123abcd")
    assert "$" not in url
    settings = EngineSettings.from_env({"LPB_DATABASE_URL": url, "LPB_DISCOVERY_URL": "http://d:1/discovery"})
    assert settings.database_url == url
    assert url == "postgresql+asyncpg://lpb:0123abcd@postgres:5432/lpb"


def test_the_password_has_no_default_and_the_database_is_not_published() -> None:
    assert "POSTGRES_PASSWORD: ${LPB_POSTGRES_PASSWORD:?" in OVERLAY
    assert not re.search(r"^\s*ports:", OVERLAY, re.MULTILINE)


@pytest.mark.parametrize("project", ["dev-stack", "clearinghouse", "enterprise"])
def test_each_project_has_the_engine_the_override_changes(project: str) -> None:
    compose = (DEPLOY / project / "compose.yaml").read_text()
    assert re.search(r"^  engine:$", compose, re.MULTILINE)
    assert not re.search(r"^  postgres:$", compose, re.MULTILINE)  # it would be merged with the override's
