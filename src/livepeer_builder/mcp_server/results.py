"""Tool results: engine answers as ``CallToolResult``s, and engine errors as tool errors.

A model answer goes in ``structuredContent`` and, as JSON, in a text block for clients that read only text.
A job's result bytes map by content type: JSON and ``text/*`` as text, ``image/*`` and ``audio/*`` as image
or audio content, anything else as an embedded blob. Above ``LPB_MCP_MAX_RESULT_BYTES`` the bytes are left
out with a note that says where they are: an immediate job's are gone, since the engine keeps only an
async job's result (ISS-26), and a stored result is read over REST. A session app's answer is mapped the
same way, and one over the cap is asked for again over REST, while the session is open.

An engine error is a tool result with ``isError`` and a body ``{error, status, code, ...}``: REST's body
plus its status and a stable code, both from ``problems.describe``, so the two adapters cannot disagree.
"""

import base64
import json
from typing import Any
from uuid import UUID

from mcp_types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    ContentBlock,
    EmbeddedResource,
    ImageContent,
    TextContent,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from livepeer_builder.contracts import Job, JobResult
from livepeer_builder.errors import EngineError
from livepeer_builder.problems import describe


class JobOutput(Job):
    """A job, as a tool answers it. A tool's output schema is read in pydantic's validation mode, which
    leaves out computed fields, and the structured content is checked against it: a job's ``category`` and
    ``recovery`` (ISS-28) are computed, so its schema is the serialization one, which holds them."""

    model_config = ConfigDict(json_schema_mode_override="serialization")

    @classmethod
    def of(cls, job: Job) -> "JobOutput":
        return cls.model_validate(job.model_dump(mode="json"))


class RunJobOutput(BaseModel):
    """What ``run_job`` and ``get_job_result`` answer beside the result's own content blocks."""

    job: JobOutput
    status_code: int
    content_type: str
    size_bytes: int
    data: Any = None  # the parsed body when the runner answered JSON and it fits
    note: str | None = None  # why the bytes are missing, when they are


class AppAnswer(BaseModel):
    """What ``call_session`` answers beside the app's own content blocks."""

    session_id: UUID
    status_code: int = Field(description="The app's own HTTP status: an error of the app's is here")
    content_type: str
    size_bytes: int | None  # None when the answer is over the cap: it was not read to its end
    data: Any = None  # the parsed body when the app answered JSON and it fits
    note: str | None = None  # why the bytes are missing, when they are


def answer(model: BaseModel) -> CallToolResult:
    data = model.model_dump(mode="json")
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(data))], structured_content=data)


def problem_of(exc: EngineError) -> dict[str, Any]:
    """REST's problem body for ``exc`` with its status and code. An internal error is raised again: the SDK
    reports it as a generic tool failure."""
    problem = describe(exc)
    if problem.code == "internal":
        raise exc
    return {**problem.body, "status": problem.status, "code": problem.code}


def tool_error(exc: EngineError) -> CallToolResult:
    text = json.dumps(problem_of(exc))
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def invalid_arguments(exc: ValidationError) -> CallToolResult:
    """A request the contracts refuse: REST's 422 before any attempt or payment, without echoing values."""
    fields = sorted({".".join(str(part) for part in error["loc"]) or "request" for error in exc.errors()})
    body = {
        "error": "the request does not match the job contract",
        "fields": fields,
        "messages": [error["msg"] for error in exc.errors()],
        "status": 422,
        "code": "invalid_arguments",
    }
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(body))], is_error=True)


def job_result(result: JobResult, max_bytes: int, *, kept: bool) -> CallToolResult:
    """``kept`` says whether the engine holds the bytes: a stored result's, and not an immediate job's."""
    media = _media(result.content_type)
    size = len(result.content)
    output = RunJobOutput(
        job=JobOutput.of(result.job),
        status_code=result.status_code,
        content_type=result.content_type,
        size_bytes=size,
    )
    blocks: list[ContentBlock] = []
    if size > max_bytes:
        where = (
            f"read them over REST: GET /v1/jobs/{result.job.id}/result"
            if kept
            else 'the engine does not keep an immediate job\'s result: queue the job with mode="async" '
            "over REST, which stores it"
        )
        output.note = (
            f"the result is {size} bytes, over LPB_MCP_MAX_RESULT_BYTES ({max_bytes}): its bytes are not "
            f"returned over MCP; {where}"
        )
    else:
        output.data = _parsed(result) if _is_json(media) else None
        blocks = content_blocks(result.content, media, f"livepeer-job://{result.job.id}/result")
    return with_content(output, blocks)


def app_answer(
    session_id: UUID, status_code: int, content_type: str, content: bytes
) -> tuple[AppAnswer, list[ContentBlock]]:
    """What a session's app answered, as ``job_result`` shows a job's result."""
    media = _media(content_type)
    output = AppAnswer(
        session_id=session_id, status_code=status_code, content_type=content_type, size_bytes=len(content)
    )
    if _is_json(media):
        output.data = _json(content)
    return output, content_blocks(content, media, f"livepeer-session://{session_id}/answer")


def with_content(output: BaseModel, blocks: list[ContentBlock]) -> CallToolResult:
    """``output`` as the structured content and, less the parsed ``data``, as text before ``blocks``."""
    data = output.model_dump(mode="json")
    summary = {key: value for key, value in data.items() if key != "data"}
    text = TextContent(type="text", text=json.dumps(summary))
    return CallToolResult(content=[text, *blocks], structured_content=data)


def content_blocks(content: bytes, media: str, uri: str) -> list[ContentBlock]:
    """The bytes by content type; ``uri`` names them when they are an embedded blob."""
    if _is_json(media) or media.startswith("text/"):
        return [TextContent(type="text", text=content.decode("utf-8", errors="replace"))]
    if media.startswith("image/"):
        return [ImageContent(type="image", data=_b64(content), mime_type=media)]
    if media.startswith("audio/"):
        return [AudioContent(type="audio", data=_b64(content), mime_type=media)]
    if not content:
        return []
    blob = BlobResourceContents(uri=uri, mime_type=media, blob=_b64(content))
    return [EmbeddedResource(type="resource", resource=blob)]


def _media(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def _is_json(media: str) -> bool:
    return media == "application/json" or media.endswith("+json")


def _parsed(result: JobResult) -> Any:
    if result.data is not None:
        return result.data
    return _json(result.content)


def _json(content: bytes) -> Any:
    try:
        return json.loads(content)
    except (ValueError, RecursionError):  # not JSON, or nested past what the decoder reads
        return None


def _b64(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")
