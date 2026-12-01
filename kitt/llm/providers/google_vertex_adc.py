"""Direct Google Vertex inference with explicitly configured application credentials."""
from __future__ import annotations

import os
import re
import threading
from dataclasses import replace

from kitt.llm.domain import (
    ModelDiscoveryResult, ProviderDiscoveryStatus, ProviderHealth,
    ProviderAuthError, ProviderCapabilityError,
)
from kitt.llm.providers.openai_chat import OpenAIChatAdapter

_ORIGIN = "https://aiplatform.googleapis.com"
_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_LOCK = threading.Lock()
_credentials = None


def _endpoint(base, api_key):
    if base not in (None, "", _ORIGIN) or api_key:
        raise ProviderAuthError("Vertex ADC accepts only the official origin and its own ADC credentials")
    project = os.environ.get("KITT_VERTEX_PROJECT", "")
    location = os.environ.get("KITT_VERTEX_LOCATION", "")
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]{6,20}", project):
        raise ProviderAuthError("Configure a valid KITT_VERTEX_PROJECT locally")
    if not re.fullmatch(r"global|[a-z]+(?:-[a-z0-9]+)+[0-9]", location):
        raise ProviderAuthError("Configure KITT_VERTEX_LOCATION locally")
    return f"{_ORIGIN}/v1/projects/{project}/locations/{location}/endpoints/openapi/chat/completions"


def _access_token():
    global _credentials
    try:
        import google.auth
        from google.auth.transport.requests import Request
    except ImportError:
        raise ProviderAuthError("Install KITT with the vertex-adc optional dependency") from None
    with _LOCK:
        try:
            if _credentials is None:
                _credentials, _ = google.auth.default(scopes=[_SCOPE])
            if not _credentials.valid:
                _credentials.refresh(Request())
            token = _credentials.token
            if not isinstance(token, str) or not token:
                raise ValueError("missing access token")
            return token
        except Exception:
            raise ProviderAuthError("Google ADC authentication failed; check local Google Cloud credentials") from None


class GoogleVertexADCAdapter:
    """Text-only direct transport; provider access and billing follow Google Cloud IAM."""

    def stream(self, request):
        endpoint = _endpoint(request.base_url, request.api_key)
        if request.tool_definitions or request.response_format or request.context_envelope:
            raise ProviderCapabilityError("Vertex ADC preview accepts plain text only")
        if not isinstance(request.model, str) or not re.fullmatch(r"google/[A-Za-z0-9_.-]{1,200}", request.model):
            raise ProviderCapabilityError("Select an authorized Google model as google/model-id")
        for message in request.messages:
            if (not isinstance(message, dict) or message.get("role") not in {"system", "user", "assistant"}
                    or not isinstance(message.get("content"), str) or message.get("tool_calls")):
                raise ProviderCapabilityError("Vertex ADC preview accepts plain text messages only")
        # Reuse the bounded streaming parser, without forwarding arbitrary headers.
        yield from OpenAIChatAdapter().stream(replace(
            request, base_url=endpoint, api_key=_access_token(), extra_headers={},
        ))

    def list_models(self, base_url=None, api_key=None, timeout=5.0):
        # Do not invent model entitlements or send inference as a health probe.
        try:
            _endpoint(base_url, api_key)
        except ProviderAuthError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED)
        return ModelDiscoveryResult(ProviderDiscoveryStatus.UNSUPPORTED,
                                    message="Configure an authorized Vertex model ID manually")

    def health(self, base_url=None, api_key=None, timeout=5.0):
        try:
            _endpoint(base_url, api_key)
        except ProviderAuthError:
            return ProviderHealth(status="unhealthy", authenticated=False, error_code="CONFIG_REQUIRED")
        # ADC can use external credential providers; do not invoke them from a
        # nominally bounded passive health check.
        return ProviderHealth(status="degraded", authenticated=None, error_code="MODEL_ACCESS_UNVERIFIED")
