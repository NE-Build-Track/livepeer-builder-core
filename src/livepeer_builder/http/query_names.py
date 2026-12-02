"""A query name a route does not declare is a 422, on every route the engine registers (#158).

A route read the query names it declares and ignored every other. ``GET /v1/keys`` with the tenant
under the name it had before #163 answered a clearinghouse admin every tenant's keys, and
``GET .../actors?provisioned=false`` the allotted actors too: a client that still sent an old name, or
misspelled one, was answered as if it had not sent it. A request body already refuses a field it does
not know (``http/bodies.py``, #163 review). A query is refused the same way, with the same answer.

**The check** is one class, ``EngineRoute``: the class of every route of the engine. It adds one
dependency to its route, a query parameter model with no field that forbids every other name (FastAPI's
own way to refuse an extra query parameter), less the names the route declares. Those are read from the
route itself: every query parameter of its handler and of its dependencies, under the name it has in a
query string (``Query(alias="app")`` is ``app``). No list of names is kept, here or beside a route.

**The answer** is FastAPI's 422 for such a name: one entry for each unknown name, ``extra_forbidden`` at
``["query", name]``, as an unknown body field is ``extra_forbidden`` at ``["body", name]``. A name sent
twice is one entry, whose ``input`` is the list of its values on every FastAPI this package allows: the
check takes them from the query itself. FastAPI reads the model with the route's other parameters and
its body, so one 422 says everything the request got wrong, and the handler is never called. What a
dependency raises still comes first, for a query as for a body: no credential is 401, and a credential
the listener or the route itself refuses is 403. A refusal the service makes (its access policy) comes
after the request is read.

**The cost.** The check runs before a credential's permission is asked, and on the routes that ask for
no credential, so a query is read once however many names it holds: a route of the engine is handed a
request whose query is indexed in one pass (``_IndexedQuery``). FastAPI asks for the values of each
distinct name, and Starlette walked the whole query for each (16,000 names: 4.9 s).

**Which routes.** ``engine_routes`` marks a function that adds the engine's routes to an app, and is
the engine's own: while it runs, the app's routes are made ``EngineRoute``s, and afterwards they are
what they were. An app that has a route class of its own keeps it on the engine's routes: they are a
class that is both, so what the application does in ``get_route_handler`` is done for them too. So the
routes an application adds to the same app (``extend``, or ``@app.get`` on what ``create_app`` answers)
are not the engine's: one that reads its query freely still does. FastAPI's own schema and docs pages
are not added by the engine either, and its sign-in redirect page reads a query of its own.
``tests/structure/test_request_names.py`` fails for a route of the engine that is no ``EngineRoute``, and
``tests/unit/test_query_name_sweep.py`` calls every route of every role with a name it does not declare.

**An application's own inputs.** The engine's routes are mounted on an app directly. The names are read
from the whole route when it is built, so a dependency the application declared on that app before the
mount (``FastAPI(dependencies=[...])``) is read too. A parameter is taken under the name it has in a
query string, a query parameter model (``Annotated[Filters, Query()]``) under each of its fields' names,
and an API key that ``APIKeyQuery`` reads from the query under the scheme's name. The engine's own
routes declare each query name as a parameter of its own.

**Not supported: a parent router that reads a query.** Including the engine's routes under another
router with ``include_router(..., dependencies=[...])`` adds a dependency after the route was built. A
query parameter of that dependency is published for the engine's route and refused by it. What the
route answers after the inclusion is kept by FastAPI where only a private name reaches it, so the check
does not read it (``tests/unit/test_query_names_host_app.py`` pins the limit).
"""

import functools
import inspect
import re
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Sequence
from contextvars import ContextVar
from types import NoneType, UnionType
from typing import Annotated, Any, ClassVar, Union, cast, get_args, get_origin

import fastapi
from fastapi import Depends, FastAPI, Query, Request, Response, params
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.security import APIKeyQuery
from pydantic import AliasChoices, BaseModel, ConfigDict, model_validator
from starlette.datastructures import QueryParams


class EngineRoute(APIRoute):
    """A route of the engine. It refuses a query name it does not declare: ``query_names`` are the names
    it declares, read from its handler and its dependencies."""

    query_names: frozenset[str]
    forwards_query: ClassVar[bool] = False  # a ``ForwardedQueryRoute``: every name is the runner's

    def __init__(
        self,
        path: str,
        endpoint: Callable[..., Any],
        *,
        dependencies: Sequence[params.Depends] | None = None,
        **rest: Any,
    ) -> None:
        declared: set[str] = set()  # filled below: the route's parameters are known once it is built
        check = _declared_names_only(declared, every_name=self.forwards_query)
        super().__init__(path, endpoint, dependencies=[*(dependencies or []), Depends(check)], **rest)
        declared.update(_query_names(self.dependant, check))
        self.query_names = frozenset(declared)

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """The route's handler, handed a request whose query is read once (``_IndexedQuery``)."""
        handler = super().get_route_handler()

        async def read_once(request: Request) -> Response:
            indexed = _EngineRequest(request.scope, request.receive)
            sent = _SENT.set(indexed.query_params.values_by_name)
            try:
                return await handler(indexed)
            finally:
                _SENT.reset(sent)

        return read_once


# The session proxy's two routes (ISS-27): the only routes of the engine whose query is not the engine's.
FORWARDED_QUERY_PATHS: frozenset[str] = frozenset(
    {"/v1/sessions/{session_id}/app", "/v1/sessions/{session_id}/app/{path:path}"}
)


class ForwardedQueryRoute(EngineRoute):
    """A route of the engine whose whole query belongs to the runner it forwards to: the session proxy
    (ISS-27). It declares no query name of its own, so it refuses none, and the proxy forwards the query
    unchanged: a runner's own names (``?language=en``) would otherwise be a 422. Only the paths in
    ``FORWARDED_QUERY_PATHS`` may be one: ``tests/structure/test_request_names.py`` and
    ``tests/unit/test_query_name_sweep.py`` hold every other route to the rule. The one exception to #158,
    pending Mike's acceptance."""

    forwards_query = True


_FORWARDED: dict[type[APIRoute], type[ForwardedQueryRoute]] = {}


def forwarded_route_class(engine_class: type[APIRoute]) -> type[ForwardedQueryRoute]:
    """The class of a forwarding route where the engine's routes are ``engine_class`` (the route class
    an ``@engine_routes`` function sees): an application's own route class still handles it."""
    if engine_class is EngineRoute or not issubclass(engine_class, EngineRoute):
        return ForwardedQueryRoute
    if engine_class not in _FORWARDED:
        _FORWARDED[engine_class] = type(
            f"Forwarded{engine_class.__name__}", (ForwardedQueryRoute, engine_class), {}
        )
    return _FORWARDED[engine_class]


# The values of each query name of the request being answered, in the order the names were first sent.
_SENT: ContextVar[dict[str, list[str]]] = ContextVar("livepeer_builder_query_sent")


class _IndexedQuery(QueryParams):
    """A query that finds every value of a name in one step. Starlette's ``getlist`` walks the whole
    query for one name, and FastAPI calls it for each distinct name a query parameter model is sent: n
    unknown names were n walks of n, before any credential was asked for. The values are indexed here
    in one pass, in the order they were sent."""

    @functools.cached_property
    def values_by_name(self) -> dict[str, list[str]]:
        index: dict[str, list[str]] = {}
        for name, value in self.multi_items():
            index.setdefault(name, []).append(value)
        return index

    def getlist(self, key: Any) -> list[str]:
        return list(self.values_by_name.get(key, ()))


class _EngineRequest(Request):
    """The request a route of the engine reads: its query is an ``_IndexedQuery``."""

    @functools.cached_property
    def query_params(self) -> _IndexedQuery:
        return _IndexedQuery(self.scope["query_string"])


def engine_routes[Mount: Callable[..., None]](mount: Mount) -> Mount:
    """Mark ``mount(app, ...)`` as a function that adds routes of the engine to ``app``, its first
    parameter: each route it adds is an ``EngineRoute``, and of the app's own route class too where it
    has set one. A route added to the app before or after is what its app makes it. The marked function
    is called as it is written, with the app by position or by keyword.

    The mark is the engine's own, and no application's. It reaches a route the function adds to the app
    itself (``@app.get``). A route added through an ``APIRouter`` and ``include_router`` is a plain
    route and is not checked: no function of the engine adds one so, and
    ``tests/structure/test_request_names.py`` fails if one does."""
    signature = inspect.signature(mount)
    first = next(iter(signature.parameters))

    @functools.wraps(mount)
    def mounting(*args: Any, **kwargs: Any) -> None:
        app: FastAPI = signature.bind(*args, **kwargs).arguments[first]  # a TypeError for a wrong call
        router = app.router
        before, router.route_class = router.route_class, _engine_class(router.route_class)
        try:
            mount(*args, **kwargs)
        finally:
            router.route_class = before

    return cast("Mount", mounting)


_BOTH: dict[type[APIRoute], type[APIRoute]] = {}  # an application's route class: the engine's class on it


def _engine_class(base: type[APIRoute]) -> type[APIRoute]:
    """The class of the engine's routes on an app whose routes are ``base``s. An application may have
    set a route class of its own, to audit each request in ``get_route_handler`` for one: the engine's
    routes there are both, ``EngineRoute`` first, so the check is added to what ``base`` builds and the
    application's handler still runs, around the route's own."""
    if issubclass(base, EngineRoute):
        return base
    if issubclass(EngineRoute, base):  # FastAPI's own class: nothing of the application's to keep
        return EngineRoute
    if base not in _BOTH:
        _BOTH[base] = type(f"Engine{base.__name__}", (EngineRoute, base), {})
    return _BOTH[base]


def _declared_names_only(declared: set[str], *, every_name: bool = False) -> Callable[..., Awaitable[None]]:
    """A dependency that refuses every query name but those in ``declared``. FastAPI validates a query
    parameter model with the route's other inputs, and the model forbids each name it has no field for:
    it has no field, and is shown the request's query without the declared names. The values are the
    query's own (``_SENT``) and not what FastAPI collected for the model: 0.115 to 0.123.1 collect the
    last value of a name sent twice, and the contract answers them all."""

    class DeclaredNamesOnly(BaseModel):
        model_config = ConfigDict(extra="forbid")

        @model_validator(mode="before")
        @classmethod
        def _undeclared(cls, _: object) -> dict[str, str | list[str]]:
            return {
                name: values[0] if len(values) == 1 else values
                for name, values in _SENT.get().items()
                if name not in declared and not every_name
            }

    async def check(_: Annotated[DeclaredNamesOnly, Query(include_in_schema=False)]) -> None:
        """Nothing to do: a request that reaches here sent no unknown name. It is ``async`` so that
        FastAPI calls it where it is, and a health probe waits for no worker thread. The parameter is
        the check's own and no input of the route, so it is hidden from the schema: FastAPI before
        0.157 published it, a required ``_``, on every operation that declares another query parameter."""

    return check


def _query_names(dependant: Dependant, check: Callable[..., Awaitable[None]]) -> Iterator[str]:
    """Every query name ``dependant`` and its dependencies read, but for the check's own parameter: a
    parameter under the name it has in a query string, a query parameter model under each of its
    fields' names, and an API key a security scheme reads from the query under the scheme's name."""
    if dependant.call is check:
        return
    if isinstance(dependant.call, APIKeyQuery):  # it reads the request itself, and declares no parameter
        yield dependant.call.model.name
    for field in dependant.query_params:
        model = _query_model(field.field_info.annotation)
        if model is not None:
            yield from _model_names(model)
        else:
            yield from _parameter_names(field)
    for dependency in dependant.dependencies:
        yield from _query_names(dependency, check)


def reads_choices(version: str) -> bool:
    """Whether the FastAPI of this ``version`` reads a query parameter by a choice of names
    (``AliasChoices``). 0.156.3 is the first that does. Before it FastAPI reads and publishes such a
    parameter under its own name (run on 0.115.14, 0.156.1 and 0.156.2; and 0.156.3 and 0.157.0 for the
    other side). The patch number counts, and a part that is no number ends the version."""
    numbered = re.match(r"\d+(?:\.\d+){0,2}", version)
    numbers = tuple(int(part) for part in numbered[0].split(".")) if numbered else ()
    return numbers >= (0, 156, 3)


_READS_CHOICES = reads_choices(fastapi.__version__)


def _parameter_names(field: Any) -> Iterator[str]:
    """The names the installed FastAPI reads a query parameter by. One whose validation alias is a
    choice of names is read by each of them and not by its own, where FastAPI reads such a choice
    (``_READS_CHOICES``) and every choice is a name: with a path among them FastAPI reads the
    parameter's own name. Any other parameter is read by its validation alias where the installed
    FastAPI knows one, and by its alias, which is its own name when it has none."""
    choices = getattr(field.field_info, "validation_alias", None)
    names = choices.choices if _READS_CHOICES and isinstance(choices, AliasChoices) else []
    if names and all(isinstance(name, str) for name in names):
        yield from cast("list[str]", names)
    else:
        yield getattr(field, "validation_alias", None) or field.alias


def _query_model(annotation: Any) -> type[BaseModel] | None:
    """The model a query parameter is declared as, ``Filters`` or ``Filters | None``, where it is one."""
    if get_origin(annotation) in (Union, UnionType):
        options = [option for option in get_args(annotation) if option is not NoneType]
        annotation = options[0] if len(options) == 1 else None
    return annotation if isinstance(annotation, type) and issubclass(annotation, BaseModel) else None


def _model_names(model: type[BaseModel]) -> Iterator[str]:
    """The names a query parameter model is read by: each field's aliases, and the field's own name
    where it has no alias or the model is also read by name."""
    config = model.model_config
    by_name = config.get("validate_by_name", config.get("populate_by_name", False))
    for name, info in model.model_fields.items():
        choices = info.validation_alias
        aliases = choices.choices if isinstance(choices, AliasChoices) else [choices, info.alias]
        named = [alias for alias in aliases if isinstance(alias, str)]
        yield from named
        if by_name or not named:
            yield name
