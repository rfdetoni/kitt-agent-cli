"""Lazy package exports: importing a submodule must not load siblings.

Optional subsystems (refiner, surfaces, backend IR, schedulers, ...) stay
out of the first-turn import path until their point of use.
"""
from importlib import import_module as _import_module

_EXPORTS = {
    "BackendPlan": "models",
    "RESOURCE_KINDS": "models",
    "ValidationIssue": "models",
    "BackendService": "service",
}

__all__ = ["BackendPlan", "RESOURCE_KINDS", "ValidationIssue", "BackendService"]


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(_import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
