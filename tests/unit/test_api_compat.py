"""ISS-29, D72 point 5: ``scripts/check_api_compat.py`` reports every breaking change to the REST API since a
release, on small specs: a removed operation, a removed success answer or a field of one at any depth, a
new required request field (at any depth a client must send) or parameter. An added operation, an added
optional field and a new error answer are not breaks. A break listed in ``rest.md`` under the newest
release's heading passes; the newest release is by PEP 440.
"""

import importlib.util
from pathlib import Path
from typing import Any

import pytest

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
    rest = (
        "## Breaking changes\n\n### Upgrading: the breaks the compatibility check allows since v0.3.0rc1\n\n"
        "- `removed operation POST /v1/jobs`: D84\n- prose that is no break\n\n## Next section\n"
        "- `removed operation GET /v1/other`: not under the heading\n"
    )
    assert compat.allowed(rest, "v0.3.0rc1") == {"removed operation POST /v1/jobs"}
    assert compat.allowed(rest, "v0.3.0") == set()  # an older release's list exempts nothing (Cursor, #232)
    assert compat.allowed("no such heading", "v0.3.0rc1") == set()


def page(event: dict[str, Any], status: str = "200") -> dict[str, Any]:
    """A spec whose answer is an object that wraps an array: GET /v1/events' page of EngineEvent."""
    events = {"type": "array", "items": {"$ref": "#/components/schemas/Event"}}
    answer = {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Page"}}}}
    return {
        "paths": {"/v1/events": {"get": {"responses": {status: answer}}}},
        "components": {"schemas": {
            "Page": {"type": "object", "properties": {"events": events, "next_cursor": {}}},
            "Event": event,
        }},
    }  # fmt: skip


def test_a_field_removed_inside_a_page_or_with_its_status_is_a_break() -> None:
    """The fields are walked at any depth, through arrays and references; a success status the release
    answered and this one does not removes its every field (Cursor, #232)."""
    event = {"type": "object", "properties": {"id": {}, "application_id": {}}}
    renamed = {"type": "object", "properties": {"id": {}, "tenant_id": {}}}
    assert compat.breaks(page(event), page(renamed)) == [
        "removed response field events.application_id from GET /v1/events 200"
    ]
    assert compat.breaks(page(event), page(event, "202")) == [
        "removed success answer 200 from GET /v1/events",
        *[f"removed response field {f} from GET /v1/events 200" for f in sorted(compat.fields(page(event), {"$ref": "#/components/schemas/Page"}))],
    ]  # fmt: skip


def test_a_new_required_field_a_client_must_send_is_a_break_at_any_depth() -> None:
    nested = {"type": "object", "properties": {"name": {}}, "required": []}
    body = {
        "type": "object",
        "properties": {"app": {}, "spec": nested, "extra": nested},
        "required": ["app", "spec"],
    }
    stricter = {**nested, "required": ["name"]}
    new_body = {**body, "properties": {**body["properties"], "spec": stricter, "extra": stricter}}
    # spec is required, so its new required name is a break; extra is optional, so its own is not
    assert compat.breaks(spec(JOB, body), spec(JOB, new_body)) == [
        "new required request field spec.name in POST /v1/jobs"
    ]


def test_the_newest_release_is_by_pep_440() -> None:
    """``v0.3.0rc1`` comes before ``v0.3.0``, as hatch versions the package; git's ``v:refname`` puts it
    after, and a pre-release would stay the baseline once its final release is out (Cursor, #232)."""
    assert compat.newest_release(["v0.3.0rc1", "v0.3.0", "v0.2.1", "notes-v1", "v0.3.0rc2"]) == "v0.3.0"
    assert compat.newest_release(["v0.3.0rc1", "v0.3.0rc2", "v0.2.1"]) == "v0.3.0rc2"
    assert compat.newest_release(["v0.3.0", "v0.4.0a1", "v0.3.1"]) == "v0.4.0a1"
    assert compat.newest_release(["v0.10.0", "v0.9.0"]) == "v0.10.0"
    assert compat.newest_release(["vnext"]) is None and compat.newest_release([]) is None


def test_the_repository_lists_the_field_inside_the_events_page() -> None:
    if compat.newest_release() != "v0.3.0rc1":
        pytest.skip("the allowed list is v0.3.0rc1's; this checkout has another newest release, or none")
    current = compat.json.loads((compat.ROOT / compat.SPEC).read_text())
    found = compat.breaks(compat.released_spec("v0.3.0rc1"), current)
    assert "removed response field events.application_id from GET /v1/events 200" in found


def test_the_repository_spec_is_compatible_with_its_newest_release() -> None:
    assert compat.main([]) == 0


def summary(fees: dict[str, Any], classes: list[str]) -> dict[str, Any]:
    """A spec whose answer has maps: ``by_class`` (a class to its Fees) and ``by_app`` (an app to such a map)."""
    by_class = {
        "type": "object",
        "propertyNames": {"enum": classes},
        "additionalProperties": {"$ref": "#/components/schemas/Fees"},
    }
    answer = {
        "type": "object",
        "properties": {"by_class": by_class, "by_app": {"type": "object", "additionalProperties": by_class}},
    }
    return {
        "paths": {"/v1/costs/summary": {"get": {"responses": {"200": {"content": {"application/json": {"schema": answer}}}}}}},
        "components": {"schemas": {"Fees": fees}},
    }  # fmt: skip


def test_a_field_removed_from_a_maps_values_or_a_named_key_is_a_break() -> None:
    """A map's values are walked as an array's items are, their fields on the map's own path, and the keys
    its ``propertyNames`` names count as fields: ``by_class`` is ``additionalProperties: Fees`` (Cursor,
    #232)."""
    fees = {"type": "object", "properties": {"fee_eth": {}, "fee_usd": {}}}
    fewer = {"type": "object", "properties": {"fee_usd": {}}}
    classes = ["delivered", "pending"]
    assert compat.breaks(summary(fees, classes), summary(fewer, classes)) == [
        "removed response field by_app.fee_eth from GET /v1/costs/summary 200",
        "removed response field by_class.fee_eth from GET /v1/costs/summary 200",
    ]
    assert compat.breaks(summary(fees, classes), summary(fees, ["delivered"])) == [
        "removed response field by_app.pending from GET /v1/costs/summary 200",
        "removed response field by_class.pending from GET /v1/costs/summary 200",
    ]
    assert compat.breaks(summary(fees, classes), summary(fees, [*classes, "uncertain"])) == []  # a new key
