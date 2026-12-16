"""Faults for tests, put around the real store's methods: its SQL and its transactions stay the real ones, so a
method that returned has committed and one that did not start has written nothing."""

import functools
import inspect
from collections.abc import Callable

from livepeer_builder.store import SqlStore

Fault = Callable[[str], None]


class Killed(BaseException):
    """The process died here. Not an ``Exception``: no handler of the engine's may run as if it lived on."""


def watch(store: SqlStore, *, before: Fault | None = None, after: Fault | None = None) -> SqlStore:
    """``store``, calling ``before(name)`` as each of its async methods is called and ``after(name)`` once it
    has returned. Either may raise."""

    def around(name: str, method: Callable[..., object]) -> Callable[..., object]:
        @functools.wraps(method)
        async def watched(*args: object, **kwargs: object) -> object:
            if before is not None:
                before(name)
            answer = await method(*args, **kwargs)  # type: ignore[misc]
            if after is not None:
                after(name)
            return answer

        return watched

    for name in dir(type(store)):
        if not name.startswith("_") and inspect.iscoroutinefunction(getattr(type(store), name)):
            setattr(store, name, around(name, getattr(store, name)))
    return store


class Death:
    """The process dies at the ``number``-th call (from 0) of any of ``names``, and writes nothing more."""

    def __init__(self, *names: str, number: int = 0) -> None:
        self._names, self._left = frozenset(names), number
        self.came = False

    def __call__(self, name: str) -> None:
        if not self.came and name in self._names:
            self.came = self._left == 0
            self._left -= 1
        self.gone(name)

    def gone(self, _: str) -> None:
        """For ``before``, beside a death that comes ``after`` a write: nothing is written once it came."""
        if self.came:
            raise Killed


def once(name: str, error: Exception) -> Fault:
    """Raise ``error`` at the first call of ``name``, and never again."""
    raised: list[str] = []

    def fault(called: str) -> None:
        if called == name and not raised:
            raised.append(called)
            raise error

    return fault
