"""What a job records of a result its caller was handed, and that the engine does not keep."""

import hashlib

from livepeer_builder.contracts import ResultRef, RunnerReply
from livepeer_builder.contracts.http import response_content_type


def inline_result(reply: RunnerReply) -> ResultRef:
    return ResultRef(
        storage="inline",
        content_type=response_content_type(reply.content_type),  # one rule (#158)
        size_bytes=len(reply.content),
        sha256=hashlib.sha256(reply.content).hexdigest(),
    )
