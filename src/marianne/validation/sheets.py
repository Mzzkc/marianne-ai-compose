"""The sheet list for one validation, built once per distinct class snapshot (GH #642).

``build_sheets`` is the expensive step of validation: it grows with the
number of sheets, and eleven checks each rebuilt the whole list. Checks now
ask :func:`sheets_for`; while a :func:`sharing_sheets` scope is open for a
config, the first request builds and later requests for the same class
snapshot receive that same list.

The sharing is deliberately narrow:

* It lives only inside the ``with`` block, for the one config the block was
  opened for. Nothing is kept afterwards, and nothing is keyed on the config
  object outside the block, so a config edited between two validations is
  never served a stale list.
* A request for a different config object inside the block builds fresh.
* A build that raises is not remembered: the next request builds again, so
  each check keeps deciding for itself what an unbuildable score means.
* Lists are keyed by the snapshot's digest, which covers exactly the class
  state ``build_sheets`` reads. A request without a snapshot and a request
  with an empty one produce identical sheets and share one list.

The returned list and its sheets are shared: callers must treat them as
read-only, as the ``ValidationCheck`` protocol already requires.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from marianne.core.config import JobConfig
    from marianne.core.config.classes import ClassSnapshot
    from marianne.core.sheet import Sheet


@dataclass
class _Scope:
    config: JobConfig
    lists: dict[str | None, list[Sheet]] = field(default_factory=dict)


_scope: contextvars.ContextVar[_Scope | None] = contextvars.ContextVar(
    "marianne_validation_sheets", default=None
)


def _key(classes: ClassSnapshot | None) -> str | None:
    """No snapshot and an empty snapshot build the same sheets."""
    if classes is None or not classes.classes:
        return None
    return classes.digest


@contextmanager
def sharing_sheets(config: JobConfig) -> Iterator[None]:
    """Share built sheet lists for ``config`` until the block exits.

    Re-entering for the same config object joins the open scope, so the CLI
    can span the runner and the class summary while the runner opens its own.
    """
    open_scope = _scope.get()
    if open_scope is not None and open_scope.config is config:
        yield
        return
    token = _scope.set(_Scope(config))
    try:
        yield
    finally:
        _scope.reset(token)


def sheets_for(config: JobConfig, *, classes: ClassSnapshot | None = None) -> list[Sheet]:
    """``build_sheets(config, classes=classes)``, shared inside a ``sharing_sheets`` scope."""
    # Looked up at call time so a test that replaces the builder is honoured.
    from marianne.core import sheet as sheet_module

    scope = _scope.get()
    if scope is None or scope.config is not config:
        return sheet_module.build_sheets(config, classes=classes)
    key = _key(classes)
    built = scope.lists.get(key)
    if built is None:
        built = sheet_module.build_sheets(config, classes=classes)
        scope.lists[key] = built
    return built
