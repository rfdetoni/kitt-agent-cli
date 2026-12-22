"""Transactional Model Selection Service ensuring atomic configuration, capability validation, and auth handling."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Coroutine, Optional

from kitt.domain.entities import ModelProfile
from kitt.adapters.providers.registry import ProviderRegistry
from kitt.router.router import TaskRouter


class SelectionTransactionStatus(Enum):
    IDLE = "IDLE"
    VALIDATING = "VALIDATING"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTHENTICATING = "AUTHENTICATING"
    REFRESHING = "REFRESHING"
    APPLYING = "APPLYING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class PendingModelSelection:
    role: str
    provider_id: str
    model_id: str
    base_url: Optional[str] = None


@dataclass
class ModelSelectionResult:
    success: bool
    status: SelectionTransactionStatus
    role: str
    provider_id: str
    model_id: str
    error_message: Optional[str] = None
    previous_profile: Optional[ModelProfile] = None


class ModelSelectionService:
    """Orchestrates transactional provider/model selection with capabilities pre-check and auth flow."""

    def __init__(
        self,
        workspace_path: str = ".",
        registry: Optional[ProviderRegistry] = None,
        router: Optional[TaskRouter] = None,
    ):
        self.workspace_path = workspace_path
        self.registry = registry or ProviderRegistry()
        self.router = router or TaskRouter(root_dir=workspace_path)
        self.pending_selection: Optional[PendingModelSelection] = None
        self._current_transaction_id: int = 0

    async def select(
        self,
        role: str,
        provider_id: str,
        model_id: str,
        base_url: Optional[str] = None,
        auth_interaction: Optional[Callable[[str], Coroutine[Any, Any, Optional[str]]]] = None,
    ) -> ModelSelectionResult:
        """Executes full transactional selection: pre-check -> auth -> validate -> commit/rollback."""
        self._current_transaction_id += 1
        tx_id = self._current_transaction_id
        pid = (provider_id or "").strip().lower()
        mid = (model_id or "").strip()

        profile_name = role if role in self.router.config.profiles else "execute"
        previous_profile = self.router.config.profiles.get(profile_name)

        # 1. Resolve Provider
        provider = self.registry.get_provider(pid)
        if not provider:
            return ModelSelectionResult(
                success=False,
                status=SelectionTransactionStatus.FAILED,
                role=role,
                provider_id=pid,
                model_id=mid,
                error_message=f"Provider '{pid}' not found in catalog or registry",
                previous_profile=previous_profile,
            )

        # 2. Check authentication status
        candidate_url = (base_url or provider.base_url or "").strip()
        if candidate_url and not candidate_url.startswith(("http://", "https://")):
            candidate_url = f"http://{candidate_url}"
        if pid == "neuralsplice":
            from kitt.adapters.providers.backends.neuralsplice import neuralsplice_origin
            try:
                candidate_url = neuralsplice_origin(candidate_url) + "/v1"
            except Exception as exc:
                return ModelSelectionResult(
                    success=False, status=SelectionTransactionStatus.FAILED,
                    role=role, provider_id=pid, model_id=mid,
                    error_message=str(exc), previous_profile=previous_profile,
                )
        if pid == "kitt-inference":
            from kitt.adapters.providers.endpoint_security import (
                inference_credential_ref,
                inference_endpoint_origin,
            )

            try:
                candidate_url = inference_endpoint_origin(candidate_url)
            except ValueError as exc:
                return ModelSelectionResult(
                    success=False,
                    status=SelectionTransactionStatus.FAILED,
                    role=role,
                    provider_id=pid,
                    model_id=mid,
                    error_message=str(exc),
                    previous_profile=previous_profile,
                )
            cred_ref = inference_credential_ref(candidate_url)
            has_secret = bool(self.registry.auth_service.resolve(cred_ref))
            is_local_endpoint = False
            is_authenticated = candidate_url.startswith("http://") or has_secret
        else:
            auth_state = self.registry.auth_service.state(pid)
            has_secret = bool(self.registry.auth_service.resolve(auth_state.credential_ref, pid))
            is_authenticated = (auth_state.auth_type == "none") or has_secret
            is_local_endpoint = (
                provider.local
                or pid in ("ollama", "lmstudio", "llamacpp", "llama.cpp", "rustingstrata", "strata", "kitt-reverse-proxy", "kitt-proxy")
                or (
                    bool(candidate_url)
                    and self.registry._is_local_discovery_endpoint(pid, candidate_url, local=provider.local)
                )
            )
            if is_local_endpoint:
                is_authenticated = True
            cred_ref = f"auth:{pid}" if not is_local_endpoint else None

        if not is_authenticated:
            self.pending_selection = PendingModelSelection(
                role=role,
                provider_id=pid,
                model_id=mid,
                base_url=base_url,
            )
            if auth_interaction:
                try:
                    secret = await auth_interaction(pid)
                    if not secret:
                        self.pending_selection = None
                        return ModelSelectionResult(
                            success=False,
                            status=SelectionTransactionStatus.CANCELLED,
                            role=role,
                            provider_id=pid,
                            model_id=mid,
                            error_message="Authentication cancelled by user",
                            previous_profile=previous_profile,
                        )
                    # Save credential
                    if pid == "kitt-inference":
                        self.registry.auth_service.login(
                            cred_ref.removeprefix("auth:"), secret, method="api_key"
                        )
                    else:
                        self.registry.auth_service.login(pid, secret, method="api_key")
                except Exception as exc:
                    self.pending_selection = None
                    return ModelSelectionResult(
                        success=False,
                        status=SelectionTransactionStatus.FAILED,
                        role=role,
                        provider_id=pid,
                        model_id=mid,
                        error_message=f"Authentication failed: {exc}",
                        previous_profile=previous_profile,
                    )
            else:
                return ModelSelectionResult(
                    success=False,
                    status=SelectionTransactionStatus.AUTH_REQUIRED,
                    role=role,
                    provider_id=pid,
                    model_id=mid,
                    error_message=f"Provider '{pid}' requires authentication",
                    previous_profile=previous_profile,
                )

        # 3. Race condition protection
        if tx_id != self._current_transaction_id:
            return ModelSelectionResult(
                success=False,
                status=SelectionTransactionStatus.CANCELLED,
                role=role,
                provider_id=pid,
                model_id=mid,
                error_message="Transaction superseded by newer selection",
                previous_profile=previous_profile,
            )

        # 4. Resolve Base URL
        resolved_base_url = candidate_url or "https://api.openai.com"

        # 5. Atomic Router Config update
        try:
            from kitt.adapters.providers.backends.openai_chat import resolve_openai_profile_defaults

            self.registry.endpoint_policy.trust(pid, resolved_base_url)
            current_profile = previous_profile or ModelProfile(backend=pid, model=mid)
            resolved_protocol = provider.protocol or current_profile.protocol
            openai_defaults = resolve_openai_profile_defaults(
                protocol=resolved_protocol,
                base_url=resolved_base_url,
                model_id=mid,
                role=role,
                current_context_window=current_profile.context_window,
                current_max_output_tokens=current_profile.max_output_tokens,
                current_timeout_seconds=getattr(current_profile, "request_timeout_seconds", 300),
                is_local=is_local_endpoint,
            )
            default_max_output = (
                max(current_profile.max_output_tokens, 2048)
                if role == "principal"
                else max(current_profile.max_output_tokens, 1024)
            )
            default_supports_json = pid in {
                "openai", "anthropic", "gemini", "deepseek", "groq", "together",
                "mistral", "openrouter", "antigravity", "ollama", "rustingstrata", "strata",
                "kitt-reverse-proxy", "kitt-proxy",
            }
            discovered = None
            if pid in {"ollama", "llamacpp", "llama.cpp", "lmstudio", "rustingstrata", "strata", "kitt-inference", "neuralsplice"}:
                # Same discovery interface for every local/inference server
                # (Ollama /api/show, llama.cpp /props, LM Studio native, KITT Inference /v1/models):
                # descriptor carries real window + capabilities.
                try:
                    _result = self.registry.discover_runtime_models(
                        pid, base_url=resolved_base_url, timeout=5.0)
                    discovered = next(
                        (m for m in _result.models if m.id == mid), None
                    )
                except Exception:
                    discovered = None
            same_binding = (
                current_profile.backend == pid and current_profile.model == mid
                and str(current_profile.base_url or "").rstrip("/") == str(resolved_base_url or "").rstrip("/")
                and current_profile.protocol == resolved_protocol
            )
            updated_profile = ModelProfile(
                tier=current_profile.tier if same_binding else None,
                think=current_profile.think if same_binding else None,
                action_rounds_think_off=current_profile.action_rounds_think_off if same_binding else None,
                trust_local_network=current_profile.trust_local_network if same_binding else False,
                backend=pid,
                model=mid,
                base_url=resolved_base_url,
                protocol=resolved_protocol,
                credential_ref=cred_ref if (pid != "kitt-inference" or resolved_base_url.startswith("https://") or has_secret) else None,
                context_window=(
                    # llama.cpp n_ctx / LM Studio loaded length are the
                    # runtime allocation: authoritative, may raise or
                    # lower the configured guess. Ollama keeps the
                    # historical cap at the configured window.
                    discovered.context_window
                    if discovered is not None and discovered.context_window
                    and pid in {"llamacpp", "llama.cpp", "lmstudio", "rustingstrata", "strata", "kitt-inference", "neuralsplice"}
                    else min(current_profile.context_window, discovered.context_window)
                    if discovered is not None and discovered.context_window
                    else openai_defaults.get("context_window", current_profile.context_window)
                ),
                discovered_context_window=(
                    discovered.context_window if discovered is not None else None
                ),
                max_output_tokens=openai_defaults.get("max_output_tokens", default_max_output),
                supports_tools=(
                    discovered.supports_tools
                    if discovered is not None
                    else False if pid == "neuralsplice"
                    else openai_defaults.get("supports_tools", current_profile.supports_tools)
                ),
                supports_json=(
                    discovered.supports_json
                    if discovered is not None
                    else openai_defaults.get("supports_json", default_supports_json)
                ),
                supports_grammar=(
                    discovered.supports_grammar
                    if discovered is not None
                    else bool(openai_defaults.get("supports_grammar", False))
                ),
                supports_thinking=(
                    discovered.supports_thinking if discovered is not None else False
                ),
                quantization=(
                    discovered.quantization if discovered is not None else None
                ),
                keep_alive=current_profile.keep_alive or ("10m" if pid == "ollama" else None),
                request_timeout_seconds=openai_defaults.get(
                    "request_timeout_seconds",
                    getattr(current_profile, "request_timeout_seconds", 300),
                ),
                wire_format=getattr(current_profile, "wire_format", "shell"),
            )
            self.router.config.profiles[profile_name] = updated_profile
            self.router.save_config(self.workspace_path)
            self.pending_selection = None

            return ModelSelectionResult(
                success=True,
                status=SelectionTransactionStatus.SUCCESS,
                role=role,
                provider_id=pid,
                model_id=mid,
                previous_profile=previous_profile,
            )
        except Exception as exc:
            # Rollback
            if previous_profile:
                self.router.config.profiles[profile_name] = previous_profile
            return ModelSelectionResult(
                success=False,
                status=SelectionTransactionStatus.FAILED,
                role=role,
                provider_id=pid,
                model_id=mid,
                error_message=f"Failed to persist model selection: {exc}",
                previous_profile=previous_profile,
            )
