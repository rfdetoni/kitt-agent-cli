"""Lazy package exports: importing a submodule must not load siblings.

Optional subsystems (refiner, surfaces, backend IR, schedulers, ...) stay
out of the first-turn import path until their point of use.
"""
from importlib import import_module as _import_module

_EXPORTS = {
    "ChildSession": "models",
    "ChildRepository": "repository",
    "ChildAgentManager": "manager",
    "ChildProvider": "providers",
    "ChildProviderCapabilities": "providers",
    "ChildProviderRequest": "providers",
    "ChildProviderResult": "providers",
}

__all__ = ["ChildSession", "ChildRepository", "ChildAgentManager", "ChildProvider", "ChildProviderCapabilities", "ChildProviderRequest", "ChildProviderResult"]


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(_import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
