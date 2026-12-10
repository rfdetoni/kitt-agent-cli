"""Composition of explicitly enabled telemetry adapters."""

import os
from typing import Any

from kitt.observability.event_observer import OpenTelemetryEventObserver

_TRUE = {"1", "true", "yes", "on", "enabled"}


def build_default_observer():
    """Build all explicitly enabled telemetry sinks as one fail-open observer."""
    otel_enabled = os.getenv("KITT_OTEL_ENABLED", "").strip().lower() in _TRUE
    langfuse_enabled = os.getenv("KITT_LANGFUSE_ENABLED", "").strip().lower() in _TRUE
    if not otel_enabled and not langfuse_enabled:
        return None
    try:
        from opentelemetry import trace
    except ImportError, ModuleNotFoundError:
        return None

    observers: list[Any] = []
    try:
        if otel_enabled:
            observers.append(OpenTelemetryEventObserver(trace.get_tracer("kitt.runtime.events")))
        if langfuse_enabled:
            from kitt.observability.langfuse import LangfuseEventObserver

            observers.append(LangfuseEventObserver(trace.get_tracer("kitt.langfuse.events")))
    except Exception:
        pass

    if not observers:
        return None
    if len(observers) == 1:
        return observers[0]
    from kitt.observability.composite import CompositeEventObserver

    return CompositeEventObserver(observers)
