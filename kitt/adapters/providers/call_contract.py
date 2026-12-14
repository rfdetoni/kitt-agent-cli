"""Bounded reflection cache for injected provider callables."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import inspect
import threading
from typing import Any, Callable
import weakref


@dataclass(frozen=True)
class CallContract:
    keywords: frozenset[str] | None

    def accepts_keyword(self, name: str) -> bool:
        return self.keywords is None or name in self.keywords

    def filter_kwargs(self, values: dict[str, Any]) -> dict[str, Any]:
        if self.keywords is None:
            return values
        return {name: value for name, value in values.items() if name in self.keywords}


_CACHE_LIMIT = 128
_contracts: OrderedDict[tuple[int, bool], tuple[weakref.ReferenceType, CallContract]] = OrderedDict()
_lock = threading.RLock()


def call_contract(target: Callable[..., Any]) -> CallContract:
    # Bound-method objects are recreated on every access. Cache their function,
    # never their owner, so sessions and injected clients remain collectable.
    function = getattr(target, "__func__", target)
    key = (id(function), function is not target)
    with _lock:
        prior = _contracts.get(key)
        if prior is not None and prior[0]() is function:
            _contracts.move_to_end(key)
            return prior[1]
        try:
            parameters = inspect.signature(target).parameters.values()
            keywords = None if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters) else frozenset(
                p.name for p in parameters
                if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            )
        except (TypeError, ValueError):
            # Some native callables and test doubles cannot expose a signature.
            # Preserve the existing invocation/error path rather than dropping
            # safety callbacks on an assumption about their implementation.
            keywords = None
        contract = CallContract(keywords)
        try:
            reference = weakref.ref(function)
        except TypeError:
            return contract
        _contracts[key] = (reference, contract)
        _contracts.move_to_end(key)
        while len(_contracts) > _CACHE_LIMIT:
            _contracts.popitem(last=False)
        return contract
