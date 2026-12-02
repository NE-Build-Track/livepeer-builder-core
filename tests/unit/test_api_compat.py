"""ISS-29, D72 point 5: ``scripts/check_api_compat.py`` reports every breaking change to the REST API since a
release, on small specs: a removed operation, a removed field of a success answer, a new required request
field or parameter. An added operation, an added optional field and a new error answer are not breaks. A
break listed in ``rest.md`` passes.
"""

import importlib.util
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_api_compat.py"
_spec = importlib.util.spec_from_file_location("check_api_compat", SCRIPT)
assert _spec is not None and _spec.loader is not None
compat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compat)


def spec(
    job: dict[str, Any], body: dict[str, Any], *, extra_paths: dict[str, Any] | None = None
) -> dict[str, Any]:
    """A spec with one read (an answer of ``Job``, nullable through ``anyOf``) and one write (a body)."""
    return {
        "paths": {
            "/v1/jobs/{job_id}": {
                "get": {
                    "parameters": [{"name": "job_id", "in": "path", "required": True}],
                    "responses": {"200": {"content": {"application/json": {"schema": {"anyOf": [{"$ref": "#/components/schemas/Job"}, {"type": "null"}]}}}}},
                }
            },
            "/v1/jobs": {
                "post": {
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Body"}}}},
                    "responses": {"200": {"content": {"application/json": {"schema": {"type": "array", "items": {"$ref": "#/components/schemas/Job"}}}}}},
                }
            },
            **(extra_paths or {}),
        },
        "components": {"schemas": {"Job": job, "Body": body}},
    }  # fmt: skip


JOB = {"type": "object", "properties": {"id": {}, "state": {}}, "required": ["id"]}
BODY = {"type": "object", "properties": {"app": {}, "note": {}}, "required": ["app"]}


def test_nothing_changed_is_no_break_and_additions_are_none() -> None:
    assert compat.breaks(spec(JOB, BODY), spec(JOB, BODY)) == []
    grown_job = {**JOB, "properties": {**JOB["properties"], "category": {}}}
    grown_body = {**BODY, "properties": {**BODY["properties"], "optional": {}}}
    extra = {"/v1/me": {"get": {"responses": {"200": {}}}}}
    assert compat.breaks(spec(JOB, BODY), spec(grown_job, grown_body, extra_paths=extra)) == []


def test_a_removed_operation_or_answer_field_is_a_break() -> None:
    shrunk = {**JOB, "properties": {"id": {}}}
    new = spec(shrunk, BODY)
    del new["paths"]["/v1/jobs"]
    assert compat.breaks(spec(JOB, BODY), new) == [  # by operation, in order
        "removed response field state from GET /v1/jobs/{job_id} 200",
        "removed operation POST /v1/jobs",
    ]


def test_a_new_required_request_field_or_parameter_is_a_break() -> None:
    stricter = {**BODY, "required": ["app", "note"]}
    new = spec(JOB, stricter)
    new["paths"]["/v1/jobs"]["post"]["parameters"] = [{"name": "tenant", "in": "query", "required": True}]
    assert compat.breaks(spec(JOB, BODY), new) == [
        "new required request field note in POST /v1/jobs",
        "new required parameter query tenant in POST /v1/jobs",
    ]


def test_rest_md_lists_the_breaks_it_allows() -> None:
    listed = compat.allowed(
        "## Breaking changes\n\n### Upgrading: the breaks the compatibility check allows\n\n"
        "- `removed operation POST /v1/jobs`: D84\n- prose that is no break\n\n## Next section\n"
        "- `removed operation GET /v1/other`: not under the heading\n"
    )
    assert listed == {"removed operation POST /v1/jobs"}
    assert compat.allowed("no such heading") == set()


def test_the_repository_spec_is_compatible_with_its_newest_release() -> None:
    assert compat.main([]) == 0
