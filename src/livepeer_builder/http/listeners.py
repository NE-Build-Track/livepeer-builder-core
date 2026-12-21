"""Which routes an engine serves, and where: by its role and by its listeners (D84). This module is the
one place that decides both, and which credentials each listener takes.

**The role** (``LPB_ROLE``, #169) chooses the half. Every group of routes belongs to one half of the
engine, the work half or the clearinghouse half, and ``ROUTE_GROUPS`` says which:

| ``LPB_ROLE`` | Serves |
| --- | --- |
| ``both``, the default | The groups of both halves: self-hosted payments |
| ``work`` | The work half's groups, and no clearinghouse route (404) |
| ``clearinghouse`` | The clearinghouse half's groups, and no job route or other work route (404) |

**The listeners** (#167) choose within what the role serves. A clearinghouse admin onboards tenants and
tops up grants, so a leaked clearinghouse admin key could spend the wallet. A deployment that sets
``LPB_HTTP_PRIVATE_PORT`` therefore serves two listeners, each with an app of its own over the one
engine:

- the **public listener** (``LPB_HTTP_HOST``, ``LPB_HTTP_PORT``) serves the groups of ``EVERY_LISTENER``
  and of ``PUBLIC_ONLY``, and no route of ``PRIVATE_ONLY``: those are 404 there, as any path the engine
  does not know, before a credential is read. It refuses a clearinghouse admin credential with 403;
- the **private listener** (``LPB_HTTP_PRIVATE_HOST``, ``LPB_HTTP_PRIVATE_PORT``) serves the groups of
  ``EVERY_LISTENER`` and of ``PRIVATE_ONLY``, and no route of ``PUBLIC_ONLY``, to a clearinghouse admin
  only: any other credential is 403 there.

``PUBLIC_ONLY`` is a tenant's own routes, which name no tenant and take a tenant admin or auditor
credential; ``PRIVATE_ONLY`` holds the same routes at paths that name the tenant, which take a
clearinghouse admin only (D87 point 3, as amended on 19 November 2026). Each listener serves the form
the credentials it takes can call.

Without ``LPB_HTTP_PRIVATE_PORT`` the engine has **one listener**, which serves every group of its role
to every kind of credential the group takes, as it did before #167. An engine in its ``clearinghouse``
role always has two: its settings refuse to load without the private port, and ``mount_listener_routes``
refuses to build it the app of one listener.

**Who keeps each allocation's key** follows the role too (D85 point 1, D87 point 1), and
``delivers_allocation_keys`` is the one place that says so. An engine that runs jobs, in its ``both``
role, stores each key for its own jobs and returns none (``deliver_allocation_keys=False``). A
standalone clearinghouse, the ``clearinghouse`` role, hands each key to the caller once, at allotment
and at rotation, and stores none (``True``): the enterprise's engine keeps it and signs at the
clearinghouse's published signer itself. An engine in its ``work`` role mounts no route that allots.
``create_app`` asks that function and passes the answer to ``mount_listener_routes``, for the app of one
listener and for each app of two. It is one answer for both forms of a tenant's routes: on the public
listener the caller handed the key is the tenant admin whose credential names the tenant, and on the
private listener it is the clearinghouse admin who named the tenant in the path, who passes it on. A
clearinghouse stores no key, so an allotment answered without it would leave the key with nobody. No
listener serves a signer path: no engine signs for another.

To serve a new group of routes, add a ``RouteGroup`` to ``ROUTE_GROUPS`` with its half,
``served_on="private"`` when only a clearinghouse admin calls it or ``served_on="public"`` when only a
tenant's own credentials do, and ``allots=True`` when it allots or rotates. A group that is not in the
table is served by no role and on no listener (tests/unit/test_listeners.py).
``mount_clearinghouse_routes`` still adds the clearinghouse half's whole set to an app a caller builds
for itself; no listener's app is built from it.

The credential rule is applied where every route authenticates (``http/auth.py``), from the listener
this module puts on ``app.state``, so a route added later is covered without a check of its own.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import FastAPI
from fastapi.routing import APIRoute

from livepeer_builder.api import EngineApi
from livepeer_builder.contracts import ActorContext, Role
from livepeer_builder.errors import AccessDenied
from livepeer_builder.http.clearinghouse import (
    mount_clearinghouse_admin_routes,
    mount_named_tenant_routes,
    mount_runner_list_routes,
    mount_tenant_routes,
)
from livepeer_builder.http.work import mount_work_routes

ListenerName = Literal["only", "public", "private"]
ServedOn = Literal["every", "public", "private"]  # of two listeners, which serves a group
Half = Literal["work", "clearinghouse"]
# A group's mount function: each takes the app and the engine, typed against its own half of the facade
# (api.py, tests/structure/test_two_halves.py). A group that allots also takes
# ``deliver_allocation_keys``, which ``mount_listener_routes`` passes.
Mount = Callable[..., None]
WORK_HALF: Half = "work"
CLEARINGHOUSE_HALF: Half = "clearinghouse"


@dataclass(frozen=True)
class RouteGroup:
    """One group of routes: the function that mounts it, the half of the engine it belongs to, which of
    two listeners serves it (one listener serves every group), and whether it allots and rotates, so
    that its mount function takes ``deliver_allocation_keys``."""

    mount: Mount
    half: Half
    served_on: ServedOn = "every"
    allots: bool = False

    def served_by(self, listener: ListenerName) -> bool:
        return listener == "only" or self.served_on in ("every", listener)


ROUTE_GROUPS: tuple[RouteGroup, ...] = (
    # the work half: jobs, the catalog, runners, costs, the allowance read and the engine's own keys
    RouteGroup(mount_work_routes, WORK_HALF),
    # a tenant's own routes, which name no tenant: a tenant admin's or an auditor's, never on the private one
    RouteGroup(mount_tenant_routes, CLEARINGHOUSE_HALF, served_on="public", allots=True),
    # the same routes with the tenant in the path: a clearinghouse admin's, never on the public one
    RouteGroup(mount_named_tenant_routes, CLEARINGHOUSE_HALF, served_on="private", allots=True),
    # the runner list a clearinghouse publishes, which any credential of a tenant reads (#166)
    RouteGroup(mount_runner_list_routes, CLEARINGHOUSE_HALF),
    # what only a clearinghouse admin does: never served on the public listener
    RouteGroup(mount_clearinghouse_admin_routes, CLEARINGHOUSE_HALF, served_on="private"),
)
# The halves each role serves (D84): the guide's table, "The engine's two halves".
ROLE_HALVES: dict[Role, frozenset[Half]] = {
    "both": frozenset({WORK_HALF, CLEARINGHOUSE_HALF}),
    "work": frozenset({WORK_HALF}),
    "clearinghouse": frozenset({CLEARINGHOUSE_HALF}),
}
# Read from the table: served on every listener, never on the private one, and never on the public one.
EVERY_LISTENER: tuple[Mount, ...] = tuple(g.mount for g in ROUTE_GROUPS if g.served_on == "every")
PUBLIC_ONLY: tuple[Mount, ...] = tuple(g.mount for g in ROUTE_GROUPS if g.served_on == "public")
PRIVATE_ONLY: tuple[Mount, ...] = tuple(g.mount for g in ROUTE_GROUPS if g.served_on == "private")


def delivers_allocation_keys(role: Role) -> bool:
    """Whether an engine in ``role`` hands each allocation's key to the caller at allotment and rotation,
    and stores none. The one place that decides it (D85 point 1, D87 point 1).

    Only a role that runs no jobs does: the ``clearinghouse`` role. An engine that serves the work half
    runs jobs, so it stores each key for them and returns none; handing a key over there would leave
    that actor's jobs ``not_provisioned``."""
    return WORK_HALF not in ROLE_HALVES[role]


def serves_the_work_half(role: Role, name: ListenerName) -> bool:
    """Whether the app of the listener ``name``, on an engine in ``role``, serves a group of the work
    half. The MCP endpoint is mounted where it does and nowhere else (ISS-30; D73 as amended on 18
    November 2026): it is the work half's journey over another transport, so it is served where the job
    routes are, to the credentials that listener takes, and an engine in its ``clearinghouse`` role
    serves none."""
    served = WORK_HALF in ROLE_HALVES[role]
    return served and any(group.half == WORK_HALF and group.served_by(name) for group in ROUTE_GROUPS)


PRIVATE_TAG = "private listener"
"""The OpenAPI tag on every route of ``PRIVATE_ONLY``, so a published schema says where it is served."""
PUBLIC_TAG = "public listener"
"""The OpenAPI tag on every route of ``PUBLIC_ONLY``."""
SIDE_TAGS: dict[ServedOn, str] = {"public": PUBLIC_TAG, "private": PRIVATE_TAG}
HALF_TAGS: dict[Half, str] = {WORK_HALF: "work half", CLEARINGHOUSE_HALF: "clearinghouse half"}
"""The OpenAPI tag on every route of a half, so a published schema says which roles serve it."""
_TAGS = [
    {
        "name": HALF_TAGS[WORK_HALF],
        "description": "Served by an engine in its `both` or its `work` role (`LPB_ROLE`): these routes "
        "are 404 on an engine in its `clearinghouse` role, which never runs jobs.",
    },
    {
        "name": HALF_TAGS[CLEARINGHOUSE_HALF],
        "description": "Served by an engine in its `both` or its `clearinghouse` role (`LPB_ROLE`): "
        "these routes are 404 on an engine in its `work` role, which uses a payment clearinghouse "
        "and is not one.",
    },
    {
        "name": PUBLIC_TAG,
        "description": "Served on the public listener only, when the deployment has a private one "
        "(`LPB_HTTP_PRIVATE_PORT`): these routes are 404 on the private listener. A deployment with one "
        "listener serves them there. They are a tenant's own routes: they name no tenant, act on the "
        "tenant of the credential, and take a tenant admin or auditor credential only.",
    },
    {
        "name": PRIVATE_TAG,
        "description": "Served on the private listener only, when the deployment has one "
        "(`LPB_HTTP_PRIVATE_PORT`): these routes are 404 on the public listener. A deployment with one "
        "listener serves them there. An engine in its `clearinghouse` role always has a private "
        "listener.",
    },
]


@dataclass(frozen=True)
class Listener:
    """One listener's rule about the credentials it takes."""

    name: ListenerName

    def check(self, actor: ActorContext) -> None:
        """Refuse a credential this listener does not take: ``AccessDenied``, which is 403."""
        admin = actor.credential_kind == "clearinghouse_admin"
        if self.name == "public" and admin:
            raise AccessDenied("a clearinghouse admin credential is not accepted on the public listener")
        if self.name == "private" and not admin:
            raise AccessDenied("the private listener accepts a clearinghouse admin credential only")


LISTENERS: dict[ListenerName, Listener] = {
    "only": Listener("only"),
    "public": Listener("public"),
    "private": Listener("private"),
}


def mount_listener_routes(
    app: FastAPI, engine: EngineApi, name: ListenerName = "only", *, deliver_allocation_keys: bool
) -> None:
    """Add to ``app`` the groups of routes the engine's role serves on the listener ``name``, and put the
    listener on ``app.state.listener``, where authentication reads the credentials it takes.

    ``deliver_allocation_keys`` is required, as for each group that allots, which is handed it: whoever
    mounts the routes says who keeps the keys. ``delivers_allocation_keys(engine.role)`` is the answer,
    ``create_app`` passes it, and any other value raises ``ValueError``: an engine that runs jobs would
    hand each key over and leave that actor's jobs ``not_provisioned``, and a clearinghouse would keep
    keys its tenants' engines sign with."""
    halves = ROLE_HALVES[engine.role]
    _require_the_app_of_the_role(engine.role, name, deliver_allocation_keys)
    app.state.listener = LISTENERS[name]
    tagged: set[str] = set()
    for group in ROUTE_GROUPS:
        if group.half in halves and group.served_by(name):
            tagged.update(_mounted(app, engine, group, deliver_allocation_keys))
    app.openapi_tags = [*(app.openapi_tags or []), *(tag for tag in _TAGS if tag["name"] in tagged)]


def _require_the_app_of_the_role(role: Role, name: ListenerName, deliver_allocation_keys: bool) -> None:
    """Refuse an app the role does not have, before anything is mounted: one listener for a
    clearinghouse, or allocation keys kept by another party than the role says."""
    if WORK_HALF not in ROLE_HALVES[role] and name == "only":  # the clearinghouse role
        raise ValueError(
            "an engine in its clearinghouse role serves two listeners, never one: what only a "
            "clearinghouse admin does is on the private listener alone. Run serve(), or build each app "
            'with create_app(engine, listener="public") and create_app(engine, listener="private")'
        )
    if deliver_allocation_keys != delivers_allocation_keys(role):
        raise ValueError(
            "deliver_allocation_keys does not agree with the engine's role: an engine in its "
            "clearinghouse role hands each allocation's key to the caller and stores none, and any other "
            "stores each key for its own jobs. Pass delivers_allocation_keys(engine.role)"
        )


def _mounted(app: FastAPI, engine: EngineApi, group: RouteGroup, deliver_allocation_keys: bool) -> list[str]:
    """Mount one group on ``app`` and tag its routes with its half, and with the tag of the one listener
    that serves it when it is not served on every listener. The tags given, or none when the group
    added no route."""
    before = len(app.routes)
    if group.allots:  # a tenant's routes, in either form: the same answer for both
        group.mount(app, engine, deliver_allocation_keys=deliver_allocation_keys)
    else:
        group.mount(app, engine)
    # Tagged here, from the table, and not on each route: a route added to a group is tagged too.
    side = SIDE_TAGS.get(group.served_on)
    tags = [HALF_TAGS[group.half], *([side] if side else [])]
    added = [route for route in app.routes[before:] if isinstance(route, APIRoute)]
    for route in added:
        route.tags = [*route.tags, *tags]
    return tags if added else []
