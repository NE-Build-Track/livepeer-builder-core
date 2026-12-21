"""Errors that lead to no credential (#168 review).

A request that carries a credential, and an answer that hands one over, are locals of the function that
sends the request and reads the answer. An error raised there keeps both within reach of anything that
walks its traceback's frames, and one raised while the HTTP client's own error is being handled chains
that error, which holds the request. So such a function builds its error and *returns* it, and the
caller passes the outcome to ``raised``, a frame whose only local is the error itself. ``bare`` makes
the error to return from one the HTTP client raised: its kind and its words, and nothing it held.

Used by the wire to a payment clearinghouse and by the discovery reader, which both send the tenant
admin key.
"""


def raised[T](outcome: T | Exception) -> T:
    """``outcome``, unless it is the error a request or an answer came to, which is raised here: from a
    frame whose only local is the error itself."""
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


# The kinds whose words may quote what the request carried: h11 refuses a header value that holds a control
# character with "Illegal header value b'...'", the whole value in it, and httpx passes those words on as its
# own ``LocalProtocolError`` (review of #106). A credential read with a stray line break would be logged.
_QUOTES_THE_REQUEST = ("LocalProtocolError",)
_LEFT_OUT = "the request could not be sent as written; its words are left out, as they may quote a credential"


def bare(error: BaseException) -> Exception:
    """A new error of ``error``'s kind with its words and nothing else of it: no request, no answer, no
    traceback and no chain. A kind that cannot be built from its words alone is a ``RuntimeError`` that
    names it. A kind whose words may quote the request keeps its kind and loses its words."""
    words = _LEFT_OUT if type(error).__name__ in _QUOTES_THE_REQUEST else str(error)
    try:
        fresh = type(error)(words)
    except Exception:  # a kind whose constructor takes more than its words
        fresh = None
    return fresh if isinstance(fresh, Exception) else RuntimeError(f"{type(error).__name__}: {words}")
