from __future__ import annotations

from kitt.adapters.providers.call_contract import call_contract

import base64
import hashlib
import threading
import json
import re
import time
import uuid
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from kitt.domain.tokens import TokenCounter
from kitt.domain.local_model import is_local_profile
from kitt.application.project_budget import PromptBudget
from kitt.application.token_ledger import TokenLedger
from kitt.core.calibration_store import CalibrationStore, calibration_key
from kitt.core.turn_command import TurnCommand, execution_profile_id
from kitt.core.turn_helpers import _reverse_proxy_identity
from kitt.core.turn_events import (
    TextDelta,
    ThinkingCompleted,
    ThinkingDelta,
    ToolCallProposed,
)
from kitt.domain.entities import SemanticTask
from kitt.adapters.providers.attachments import attach_to_first_user_message
from kitt.adapters.providers.client import LLMClient
from kitt.metrics.cost_estimator import estimate_execution_cost
from kitt.router.features import TaskFeatureExtractor
from kitt.domain.routing import RoutingDecision
from kitt.domain.tool_protocol import TOOL_CALL_OPEN
from kitt.domain.providers import FinalResponse, ShellResponse, ProviderProtocolError
from kitt.domain.shell_facade import shell_wire_enabled
from kitt.tools.safe_python import PYTHON_TOOL_CALL_OPEN
from kitt.adapters.providers.http_security import TransportCancellation
from kitt_protocol import KittRequestMetadata


_PREFIX_OBSERVATIONS_LOCK = threading.Lock()


def _record_provider_prefix(host, scope, messages):
    """Compare exact ordered message digests without retaining user content."""
    current = tuple(hashlib.sha256(
        json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                   default=str).encode("utf-8")
    ).digest() for message in messages[:256])
    with _PREFIX_OBSERVATIONS_LOCK:
        observations = host.__dict__.setdefault("_provider_prefix_observations", {})
        previous = observations.pop(scope, None)
        if len(observations) >= 64:
            observations.pop(next(iter(observations)))
        observations[scope] = current
    if previous is None:
        return None
    for index, pair in enumerate(zip(previous, current, strict=False)):
        if pair[0] != pair[1]:
            return index
    return len(current) if len(current) < len(previous) else None


class TurnModelMixin:
    """Execution-model routing, streaming and visible-response phase."""

    @staticmethod
    def _calibration_key(profile) -> str:
        # Model + quantization when discovery reported it; degrades to
        # model-only. Same identity keys the event type and the
        # persisted cross-session store.
        return calibration_key(
            getattr(profile, "backend", ""),
            getattr(profile, "base_url", ""),
            getattr(profile, "model", ""),
            getattr(profile, "quantization", None),
        )

    @classmethod
    def _calibration_event_type(cls, profile) -> str:
        return "ModelCalibration:" + cls._calibration_key(profile)[:24]

    def _calibration_store(self) -> CalibrationStore:
        store = self.__dict__.get("_calibration_store_instance")
        if store is None:
            explicit_path = getattr(self, "_calibration_store_path", None)
            store = CalibrationStore(
                explicit_path,
                persistence_enabled=bool(
                    explicit_path
                    or getattr(
                        getattr(self, "config", None),
                        "persistence_enabled",
                        True,
                    )
                ),
            )
            self.__dict__["_calibration_store_instance"] = store
        return store

    def _calibrated_token_ledger(self, profile, conversation_id: str | None) -> TokenLedger:
        # Conversations have independent transcripts; never share measured anchors.
        event_type = self._calibration_event_type(profile)
        scope = (conversation_id, event_type)
        lock = self.__dict__.setdefault("_calibration_lock", threading.Lock())
        with lock:
            ledgers = self.__dict__.setdefault("_calibration_ledgers", {})
            if scope not in ledgers:
                # A new session/conversation starts from the persisted
                # rolling median for this model+quantization; the
                # per-conversation event remains the fallback for
                # stores that have not earned trust yet.
                factor = self._calibration_store().trusted_factor(
                    self._calibration_key(profile)
                )
                if factor is None:
                    persisted = getattr(self, "event_ledger", None)
                    previous = persisted.latest_event(conversation_id, event_type) if persisted is not None and conversation_id else None
                    try:
                        factor = float(previous.payload.get("factor", 1.0)) if previous else 1.0
                    except (TypeError, ValueError):
                        factor = 1.0
                ledger = TokenLedger()
                try:
                    ledger.configure(factor)
                except ValueError:
                    ledger.configure(1.0)
                # Measured usage calibrates the ledger after generation. Avoid
                # a separate tokenizer HTTP request for every changing prefix.
                if len(ledgers) >= 16:
                    ledgers.pop(next(iter(ledgers)))
                ledgers[scope] = ledger
            return ledgers[scope]

    @staticmethod
    def _cached_prompt_tokens(usage: Dict[str, object]) -> Optional[int]:
        for key in (
            "cached_tokens",
            "cache_read_input_tokens",
            "prompt_cache_hit_tokens",
        ):
            value = usage.get(key)
            if type(value) is int and 0 <= value <= 1_000_000_000:
                return value
        for key in ("prompt_tokens_details", "input_tokens_details"):
            details = usage.get(key)
            if isinstance(details, dict):
                value = details.get("cached_tokens")
                if type(value) is int and 0 <= value <= 1_000_000_000:
                    return value
        return None

    # Composition contract supplied by TurnProcessor. These annotations create
    # no runtime attributes; they make the mixin's dependencies explicit.
    root_path: Any
    config: Any
    router: Any
    routing_policy: Any
    execution_client: Any
    execution_budgets: dict[str, Any]
    _attachment_paths_by_turn: dict[str, Any]
    _attachment_wire_sent: set[str]
    _record_latency: Callable[..., Any]
    _cancel_requested: Callable[..., bool]
    _routing_capabilities: Callable[..., Any]

    @staticmethod
    def _attach_browser_images(messages, images):
        if not images:
            return messages
        normalized = []
        for message in messages:
            copy = dict(message)
            if isinstance(copy.get("content"), list):
                copy["content"] = list(copy["content"])
            normalized.append(copy)
        for message in normalized:
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                parts: list[dict[str, Any]] = [
                    {"type": "text", "text": content}
                ]
            elif isinstance(content, list):
                parts = list(content)
            else:
                continue
            for image in list(images)[:8]:
                mime = str(getattr(image, "mime_type", "") or "").lower()
                data = getattr(image, "data", b"")
                if mime not in {"image/png", "image/jpeg"} or not isinstance(data, bytes):
                    continue
                encoded = base64.b64encode(data).decode("ascii")
                parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{encoded}"},
                })
            message["content"] = parts
            return normalized
        return normalized

    @staticmethod
    def _without_thinking(response: str) -> str:
        if "</think>" in response:
            response = response.rsplit("</think>", 1)[-1]
        return re.sub(r"<think>.*?(?:</think>|$)\s*", "", response, flags=re.DOTALL).strip()

    @classmethod
    def _visible_lfm_response(cls, response: str) -> str:
        visible = cls._without_thinking(response)
        if visible:
            return visible
        marker = re.search(
            r"(?:resposta\s+final|final\s+answer|resposta|answer)\s*[:：]\s*(.+)\Z",
            response,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if marker and marker.group(1).strip():
            return marker.group(1).strip()
        if "<think" in response.lower():
            return (
                "Não recebi uma resposta final do modelo; ele retornou apenas "
                "raciocínio interno sem fechamento. Tente novamente ou selecione "
                "um modelo que finalize a resposta."
            )
        return ""

    @staticmethod
    def _clean_visible_text(text: str) -> str:
        """Strip internal tags (<think>, </think>, <kitt-tool>, etc.) from user-visible stream deltas."""
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
        text = re.sub(r"<think>.*$", "", text, flags=re.DOTALL)
        text = re.sub(r"<thought>.*?</thought>", "", text, flags=re.DOTALL)
        text = re.sub(r"<thought>.*$", "", text, flags=re.DOTALL)
        text = re.sub(r"<kitt-tool>.*?</kitt-tool>", "", text, flags=re.DOTALL)
        text = re.sub(r"<kitt-python-compute>.*?</kitt-python-compute>", "", text, flags=re.DOTALL)
        for tag in ("<think>", "</think>", "<thought>", "</thought>", "<kitt-tool>", "</kitt-tool>", "<kitt-python-compute>", "</kitt-python-compute>"):
            text = text.replace(tag, "")
        return text

    def _stream_execution_response(
        self,
        client: LLMClient,
        messages: List[Dict[str, str]],
        system_prompt: str,
        *,
        conversation_id: str,
        turn_id: str,
        route: str,
        started_at: float = 0.0,
        session_key: str = "",
        tool_definitions: Optional[List[Dict[str, object]]] = None,
        loop_action_budget: int = 4,
        context_envelope: Optional[Dict[str, object]] = None,
        shell_response_type: str | None = None,
    ):
        """Stream normal text while capturing <think>...</think> blocks and hiding exact tool-call envelopes."""
        conversation_id = str(conversation_id or "").strip()
        turn_id = str(turn_id or "").strip()
        route = str(route or "").strip()
        if not conversation_id:
            raise ValueError("conversation_id is required")
        if not turn_id:
            raise ValueError("turn_id is required")
        if not route:
            raise ValueError("route is required")

        profile = getattr(client, "profile", None)
        wire_messages = messages
        attachment_paths = getattr(self, "_attachment_paths_by_turn", {}).get(turn_id)
        attachment_wire_sent = getattr(self, "_attachment_wire_sent", None)
        if attachment_wire_sent is None:
            attachment_wire_sent = set()
            self._attachment_wire_sent = attachment_wire_sent
        if attachment_paths and turn_id not in attachment_wire_sent:
            wire_messages = attach_to_first_user_message(
                self.root_path,
                list(messages),
                attachment_paths,
            )
            attachment_wire_sent.add(turn_id)
        registry = getattr(self, "registry", None)
        if conversation_id and registry is not None and hasattr(registry, "drain_browser_images"):
            browser_images = registry.drain_browser_images(conversation_id)
            if browser_images:
                wire_messages = self._attach_browser_images(
                    list(wire_messages), browser_images
                )
        recorder = getattr(self, "_record_model_request", None)
        if recorder is not None and conversation_id and turn_id:
            try:
                recorder(
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    system_prompt=system_prompt,
                    messages=list(wire_messages),
                    route=str(route or ""),
                    profile=str(getattr(profile, "name", "") or ""),
                    model=str(getattr(profile, "model", "") or ""),
                    tool_definitions=tool_definitions,
                    context_envelope=context_envelope,
                )
            except Exception:
                pass

        request_id = ""
        provider_usage: Dict[str, object] = {}
        cache_observation_recorded = False
        calibration_recorded = False
        is_proxy = _reverse_proxy_identity(profile) is not None
        divergent_message = None
        if not is_proxy and is_local_profile(profile) and (session_key or conversation_id):
            divergent_message = _record_provider_prefix(
                self, (session_key or conversation_id, self._calibration_key(profile)),
                ([{"role": "system", "content": system_prompt.strip()}] if system_prompt else [])
                + list(wire_messages),
            )
        token_ledger = None if is_proxy else self._calibrated_token_ledger(profile, conversation_id)
        schema_text = (
            ""
            if shell_wire_enabled(profile)
            else (
                tool_definitions.serialized_tool_definitions()
                if hasattr(tool_definitions, "serialized_tool_definitions")
                else json.dumps(list(tool_definitions or ()), ensure_ascii=False)
            )
        )
        attempt_grant = 1
        attempt_settled = False

        def _observe_usage(usage: Dict[str, object]) -> None:
            nonlocal attempt_settled, cache_observation_recorded, calibration_recorded
            measured = usage.get("prompt_tokens", usage.get("input_tokens", usage.get("prompt_eval_count")))
            if not is_proxy and not calibration_recorded and isinstance(measured, int) and not isinstance(measured, bool) and 0 < measured <= 1_000_000_000:
                calibration_recorded = True
                factor = token_ledger.observe_request(system_prompt or "", wire_messages, schema_text, measured)
                # Persist only the factor sample (median-bounded in the
                # store); never prompt content.
                self._calibration_store().record(
                    self._calibration_key(profile), factor
                )
                ledger = getattr(self, "event_ledger", None)
                if ledger is not None:
                    ledger.append_event(conversation_id, self._calibration_event_type(profile), {
                        "factor": factor, "measured_input": measured,
                        "provider": str(getattr(profile, "backend", "")),
                        "model": str(getattr(profile, "model", "")),
                        "quantization": str(
                            getattr(profile, "quantization", "") or ""
                        ),
                    }, turn_id=turn_id, source="model-usage")
            provider_usage.update(dict(usage))
            measured = provider_usage.get("prompt_tokens", measured)
            cached_tokens = self._cached_prompt_tokens(provider_usage)
            reused_messages = provider_usage.get("inference_reused_messages")
            reused_messages = reused_messages if type(reused_messages) is int and 0 <= reused_messages <= 4096 else None
            timings = provider_usage.get("timings", {})
            timings = timings if isinstance(timings, dict) else {}
            if (cached_tokens is not None or reused_messages is not None or timings) and not cache_observation_recorded:
                cache_observation_recorded = True
                prefix_tokens = 0
                segments = (context_envelope or {}).get("segments")
                if isinstance(segments, list):
                    for segment in segments:
                        if not isinstance(segment, dict):
                            continue
                        region = str(segment.get("cache_region") or "").casefold()
                        if "prefix" not in region:
                            continue
                        try:
                            prefix_tokens += max(
                                0, int(segment.get("token_cost") or 0)
                            )
                        except (TypeError, ValueError):
                            continue
                ledger = getattr(self, "event_ledger", None)
                if ledger is not None:
                    ledger.append_event(
                        conversation_id,
                        "ContextCacheObserved",
                        {
                            "cached_tokens": cached_tokens,
                            "inference_reused_messages": reused_messages,
                            "prompt_tokens": measured,
                            "completion_tokens": provider_usage.get("completion_tokens"),
                            "new_prefill_tokens": (measured - cached_tokens
                                if type(measured) is int and cached_tokens is not None
                                and 0 <= cached_tokens <= measured else None),
                            "prompt_n": timings.get("prompt_n"),
                            "cache_n": timings.get("cache_n"),
                            "prompt_ms": timings.get("prompt_ms"),
                            "ttft_ms": provider_usage.get("ttft_ms"),
                            "first_divergent_message_index": divergent_message,
                            "timings": timings,
                            "request_id": request_id,
                            "prefix_tokens": prefix_tokens,
                            "route": route,
                            "provider": str(
                                getattr(profile, "backend", "") or ""
                            ),
                            "model": str(getattr(profile, "model", "") or ""),
                        },
                        turn_id=turn_id,
                        source="model-usage",
                        durability="DURABLE",
                        replayable=True,
                    )
            if is_proxy and execution_budget is not None and not attempt_settled:
                attempts = usage.get("upstream_attempts")
                if isinstance(attempts, int) and not isinstance(attempts, bool):
                    execution_budget.settle_model_attempts(granted=attempt_grant, used=attempts, stage=budget_stage)
                    attempt_settled = True

        execution_budget = getattr(self, "execution_budgets", {}).get(turn_id)
        estimated_input = 0
        estimated_input_cost = 0.0
        budget_stage = str(route or "execution")
        if not is_proxy:
            # The turn's own calibrated input projection reserves budget
            # when a wallet exists and is
            # passed to the client so Ollama num_ctx can be sized on
            # demand from this same estimate, not a second one.
            estimated_input = token_ledger.estimate_request(
                system_prompt or "", wire_messages, schema_text
            )
        if execution_budget is not None:
            if is_proxy:
                estimated_input = TokenCounter.count_tokens(system_prompt or "") + sum(TokenCounter.count_tokens(str(m.get("content") or "")) for m in wire_messages)
            if is_proxy:
                execution_budget.delegate_token_limits_to_provider()
            estimated_input_cost = estimate_execution_cost(
                str(getattr(profile, "model", "") or ""),
                estimated_input,
                0,
                backend=str(getattr(profile, "backend", "") or ""),
                workspace_root=str(self.root_path),
            ).estimated_usd
            # The first attempt is reserved here so injected/fake clients that
            # do not expose the retry hook remain covered. LLMClient invokes the
            # callback for every provider attempt; attempts > 0 are retries.
            if is_proxy:
                attempt_grant = execution_budget.reserve_model_attempts(max_attempts=3, input_tokens=estimated_input, cost=estimated_input_cost, stage=budget_stage)
            else:
                execution_budget.reserve_model_call(input_tokens=estimated_input, cost=estimated_input_cost, stage=budget_stage)

        def _reserve_retry_attempt(attempt: int) -> None:
            if execution_budget is not None and not is_proxy and int(attempt) > 0:
                execution_budget.reserve_model_call(
                    input_tokens=estimated_input,
                    cost=estimated_input_cost,
                    stage=budget_stage,
                )

        def _invoke_chat_stream(msgs, sys_prompt):
            nonlocal request_id
            request_id = uuid.uuid4().hex
            logical_ids = getattr(self, "_logical_request_ids", None)
            if logical_ids is not None:
                logical_ids[turn_id] = request_id
            kwargs = {
                "system_prompt": sys_prompt,
                "session_key": session_key or None,
                "reasoning_effort": getattr(self, "reasoning_effort", 50),
                "route": route,
                "tool_definitions": list(tool_definitions or ()),
                "loop_action_budget": loop_action_budget,
                "context_envelope": context_envelope,
                "request_metadata": KittRequestMetadata(
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    request_id=request_id,
                    route=route,
                    parent_request_id=getattr(self, "_request_parent_ids", {}).get(turn_id),
                    task_id=getattr(self, "_request_task_ids", {}).get(turn_id),
                    agent_role=str(getattr(getattr(self, "_agent_role_policies", {}).get(turn_id), "role", "IMPLEMENT")),
                ).to_mapping(),
                "usage_callback": _observe_usage,
                "projected_input_tokens": estimated_input or None,
                "attempt_callback": _reserve_retry_attempt,
            }
            if shell_response_type in ("shell", "replace") and not is_proxy:
                kwargs["request_metadata"]["shell_response_type"] = shell_response_type
            if is_proxy:
                kwargs["request_metadata"].update({
                    "max_upstream_attempts": attempt_grant,
                    **(
                        {
                            "deadline_ms": min(
                                900_000,
                                execution_budget.remaining_duration_ms(),
                            ),
                        }
                        if execution_budget is not None
                        else {}
                    ),
                })
            cancellation = TransportCancellation()
            cancellations = getattr(self, "_transport_cancellations", None)
            if cancellations is None:
                cancellations = {}; self._transport_cancellations = cancellations
            cancellations[turn_id] = cancellation
            if getattr(self, "_cancel_requested", lambda _: False)(turn_id): cancellation.cancel()
            kwargs["transport_cancellation"] = cancellation
            kwargs = call_contract(client.chat_stream).filter_kwargs(kwargs)
            def stream():
                observe = getattr(getattr(self, "turn_journal", None), "observe_route_model", None)
                start = time.perf_counter() if callable(observe) else 0.0
                completed = False
                try:
                    yield from client.chat_stream(msgs, **kwargs)
                    completed = True
                finally:
                    if callable(observe):
                        try:
                            # A failover client reports the actual producing profile.
                            actual = getattr(client, "last_response_profile", profile) if completed else None
                            observe(conversation_id, turn_id, actual, (time.perf_counter() - start) * 1000)
                        except Exception:
                            pass
                    if cancellations.get(turn_id) is cancellation: cancellations.pop(turn_id, None)
                    cancellation.cancel()
            return stream()

        if "lfm" in getattr(profile, "model", "").lower():
            raw_text = "".join(_invoke_chat_stream(wire_messages, system_prompt))
            if execution_budget is not None:
                actual_input = provider_usage.get("prompt_tokens")
                actual_output = provider_usage.get("completion_tokens")
                actual_input_tokens = (
                    int(actual_input)
                    if isinstance(actual_input, (int, float))
                    and not isinstance(actual_input, bool)
                    else estimated_input
                )
                actual_output_tokens = (
                    int(actual_output)
                    if isinstance(actual_output, (int, float))
                    and not isinstance(actual_output, bool)
                    else TokenCounter.count_tokens(raw_text)
                )
                actual_input_cost = estimate_execution_cost(
                    str(getattr(profile, "model", "") or ""),
                    actual_input_tokens,
                    0,
                    backend=str(getattr(profile, "backend", "") or ""),
                    workspace_root=str(self.root_path),
                ).estimated_usd
                output_cost = estimate_execution_cost(
                    str(getattr(profile, "model", "") or ""),
                    0,
                    actual_output_tokens,
                    backend=str(getattr(profile, "backend", "") or ""),
                    workspace_root=str(self.root_path),
                ).estimated_usd
                execution_budget.reconcile_model_input(
                    estimated_tokens=estimated_input,
                    actual_tokens=actual_input_tokens,
                    estimated_cost=estimated_input_cost,
                    actual_cost=actual_input_cost,
                    stage=budget_stage,
                )
                execution_budget.record_model_output(
                    output_tokens=actual_output_tokens,
                    cost=output_cost,
                    stage=budget_stage,
                )
            thought_match = re.search(r"<think>(.*?)(?:</think>|$)", raw_text, re.DOTALL)
            thought_text = thought_match.group(1).strip() if thought_match else ""
            dur_ms = int((time.time() - (started_at or time.time())) * 1000)
            if thought_text:
                yield raw_text, ThinkingDelta(delta=thought_text)
            yield raw_text, ThinkingCompleted(duration_ms=dur_ms, tokens=TokenCounter.count_tokens(thought_text))
            full_response = self._visible_lfm_response(raw_text)
            if full_response:
                yield full_response, TextDelta(delta=full_response)
            yield full_response, None
            return

        full_response = ""
        thinking_completed = False
        thought_text = ""
        thought_emitted = 0
        tool_detected = False
        buffer = ""

        TAG_OPENERS = ("<kitt-python-compute>", "<kitt-tool>", "<think>", "<thought>", "</think>", "</thought>", "</kitt-tool>", "</kitt-python-compute>")

        model_request_started_at = time.perf_counter()
        first_model_chunk = True
        for chunk in _invoke_chat_stream(wire_messages, system_prompt):
            if first_model_chunk:
                first_model_chunk = False
                self._record_latency(
                    turn_id,
                    "model_ttft",
                    (time.perf_counter() - model_request_started_at) * 1000,
                    detail={"session": "named" if session_key else "default"},
                )
            if turn_id and self._cancel_requested(turn_id):
                break
            if isinstance(full_response, (FinalResponse, ShellResponse)):
                if chunk:
                    raise ProviderProtocolError("Provider emitted content after its typed response")
                continue
            if isinstance(chunk, (FinalResponse, ShellResponse)):
                full_response = chunk
                buffer = ""
                if not thinking_completed:
                    thinking_completed = True
                    yield full_response, ThinkingCompleted(
                        duration_ms=int((time.time() - (started_at or time.time())) * 1000),
                        tokens=TokenCounter.count_tokens(thought_text),
                    )
                if isinstance(chunk, FinalResponse):
                    yield full_response, TextDelta(delta=str(chunk))
                yield full_response, None
                continue
            full_response += chunk

            # 1. Handle reasoning inside <think>...</think> or <thought>...</thought>
            if not thinking_completed:
                clean_lstrip = full_response.lstrip()
                if clean_lstrip.startswith("<think>") or clean_lstrip.startswith("<thought>"):
                    close_tag = "</think>" if clean_lstrip.startswith("<think>") else "</thought>"
                    if close_tag in full_response:
                        parts = full_response.split(close_tag, 1)
                        m = re.search(r"<(?:think|thought)>(.*)", parts[0], re.DOTALL)
                        raw_thought = m.group(1) if m else re.sub(r"<(?:think|thought)>", "", parts[0])
                        thought_text = raw_thought.strip()
                        if len(raw_thought) > thought_emitted:
                            yield full_response, ThinkingDelta(
                                delta=raw_thought[thought_emitted:]
                            )
                            thought_emitted = len(raw_thought)
                        dur_ms = int((time.time() - (started_at or time.time())) * 1000)
                        thinking_completed = True
                        yield full_response, ThinkingCompleted(
                            duration_ms=dur_ms,
                            tokens=TokenCounter.count_tokens(thought_text),
                        )
                        buffer = parts[1]
                    else:
                        # Still inside the think block: stream the new
                        # reasoning suffix to the local UI (display only).
                        m = re.search(r"<(?:think|thought)>(.*)", full_response, re.DOTALL)
                        raw_thought = m.group(1) if m else ""
                        # Hold back a possible partial close tag at the tail.
                        hold = 0
                        for length in range(1, len(close_tag)):
                            if raw_thought.endswith(close_tag[:length]):
                                hold = length
                        available = len(raw_thought) - hold
                        if available > thought_emitted:
                            yield full_response, ThinkingDelta(
                                delta=raw_thought[thought_emitted:available]
                            )
                            thought_emitted = available
                        continue
                elif any(tag.startswith(clean_lstrip) for tag in ("<think>", "<thought>")):
                    # Still forming opening think tag
                    continue
                else:
                    thinking_completed = True
                    dur_ms = int((time.time() - (started_at or time.time())) * 1000)
                    yield full_response, ThinkingCompleted(duration_ms=dur_ms, tokens=0)
                    buffer = full_response
            else:
                buffer += chunk

            # 2. Process buffer for tool envelopes vs visible assistant text
            if buffer:
                if tool_detected or any(tag in full_response for tag in (PYTHON_TOOL_CALL_OPEN, TOOL_CALL_OPEN, "<tool>")):
                    tool_detected = True
                    buffer = ""
                    tool_match = re.search(r'"name"\s*:\s*"([a-zA-Z0-9_-]+)"', full_response)
                    tool_name = tool_match.group(1) if tool_match else "código"
                    path_match = re.search(r'"path"\s*:\s*"([^"]+)"', full_response)
                    target_path = path_match.group(1) if path_match else ""
                    yield full_response, ToolCallProposed(tool_name=tool_name, args={"path": target_path, "bytes": len(full_response)})
                    continue

                if "<<<<<<< SEARCH" in full_response:
                    tool_detected = True
                    buffer = ""
                    path_match = re.search(r'([a-zA-Z0-9_\-./]+\.[a-zA-Z0-9]+)\s*\n<<<<<<< SEARCH', full_response)
                    target_path = path_match.group(1) if path_match else ""
                    yield full_response, ToolCallProposed(tool_name="apply_patch", args={"path": target_path, "bytes": len(full_response)})
                    continue

                buf_lstrip = buffer.lstrip()
                if any(buf_lstrip.startswith(tag) for tag in (PYTHON_TOOL_CALL_OPEN, TOOL_CALL_OPEN, "<tool>")):
                    tool_detected = True
                    buffer = ""
                    tool_match = re.search(r'"name"\s*:\s*"([a-zA-Z0-9_-]+)"', full_response)
                    tool_name = tool_match.group(1) if tool_match else "código"
                    path_match = re.search(r'"path"\s*:\s*"([^"]+)"', full_response)
                    target_path = path_match.group(1) if path_match else ""
                    yield full_response, ToolCallProposed(tool_name=tool_name, args={"path": target_path, "bytes": len(full_response)})
                    continue

                if any(tag.startswith(buf_lstrip) for tag in (PYTHON_TOOL_CALL_OPEN, TOOL_CALL_OPEN, "<tool>")):
                    # Buffer is actively forming <kitt-tool>
                    continue

                # Check if buffer ends with a partial tag prefix (e.g. "<", "<kitt", "</think")
                partial_tag = None
                for tag_candidate in TAG_OPENERS:
                    for length in range(1, len(tag_candidate)):
                        prefix = tag_candidate[:length]
                        if buffer.endswith(prefix):
                            partial_tag = prefix
                            break
                    if partial_tag:
                        break

                if partial_tag:
                    safe_part = buffer[:-len(partial_tag)]
                    clean_safe = self._clean_visible_text(safe_part)
                    if clean_safe:
                        yield full_response, TextDelta(delta=clean_safe)
                    buffer = partial_tag
                else:
                    clean = self._clean_visible_text(buffer)
                    if clean:
                        yield full_response, TextDelta(delta=clean)
                    buffer = ""

        if not thinking_completed:
            dur_ms = int((time.time() - (started_at or time.time())) * 1000)
            thought_text = ""
            m = re.search(r"<(?:think|thought)>(.*?)(?:</(?:think|thought)>|$)", full_response, re.DOTALL)
            if m:
                thought_text = m.group(1).strip()
                raw_thought = m.group(1)
                if len(raw_thought) > thought_emitted:
                    yield full_response, ThinkingDelta(delta=raw_thought[thought_emitted:])
            yield full_response, ThinkingCompleted(duration_ms=dur_ms, tokens=TokenCounter.count_tokens(thought_text))

        if not tool_detected and buffer:
            clean = self._clean_visible_text(buffer)
            if clean:
                yield full_response, TextDelta(delta=clean)
        if execution_budget is not None:
            actual_input = provider_usage.get("prompt_tokens")
            actual_output = provider_usage.get("completion_tokens")
            actual_input_tokens = (
                int(actual_input)
                if isinstance(actual_input, (int, float))
                and not isinstance(actual_input, bool)
                else estimated_input
            )
            actual_output_tokens = (
                int(actual_output)
                if isinstance(actual_output, (int, float))
                and not isinstance(actual_output, bool)
                else TokenCounter.count_tokens(full_response)
            )
            actual_input_cost = estimate_execution_cost(
                str(getattr(profile, "model", "") or ""),
                actual_input_tokens,
                0,
                backend=str(getattr(profile, "backend", "") or ""),
                workspace_root=str(self.root_path),
            ).estimated_usd
            output_cost = estimate_execution_cost(
                str(getattr(profile, "model", "") or ""),
                0,
                actual_output_tokens,
                backend=str(getattr(profile, "backend", "") or ""),
                workspace_root=str(self.root_path),
            ).estimated_usd
            execution_budget.reconcile_model_input(
                estimated_tokens=estimated_input,
                actual_tokens=actual_input_tokens,
                estimated_cost=estimated_input_cost,
                actual_cost=actual_input_cost,
                stage=budget_stage,
            )
            execution_budget.record_model_output(
                output_tokens=actual_output_tokens,
                cost=output_cost,
                stage=budget_stage,
            )
        yield full_response, None

    def _provider_manages_tokens(self) -> bool:
        specialist = getattr(self, "_specialist_execution", None)
        if specialist is not None:
            return _reverse_proxy_identity(specialist[1]) is not None
        explicit = getattr(self.execution_client, "profile", None)
        if _reverse_proxy_identity(explicit) is not None:
            return True
        _, configured = self.router.resolve_profile_for_task("code-generation")
        return _reverse_proxy_identity(configured) is not None

    def _resolve_execution_profile(self, cmd: TurnCommand, task: Optional[SemanticTask] = None) -> tuple:
        retry_pin = cmd.rescue_retry_profile
        if retry_pin:
            name, profile_id = retry_pin
            profile = self.router.config.profiles.get(name)
            context = cmd.security_context
            if (
                getattr(context, "principal_type", "") != "GOAL"
                or not getattr(context, "fencing_token", None)
                or profile is None or execution_profile_id(profile) != profile_id
                or _reverse_proxy_identity(profile) is not None
            ):
                return None, None, None, "The original execution profile is no longer eligible for the bounded retry."
            from kitt.context.query_plan import task_retrieval_text

            retrieval = task_retrieval_text(cmd.prompt)
            features = (
                TaskFeatureExtractor.from_task(task, prompt=retrieval, explicit_files=tuple(cmd.explicit_files))
                if task else TaskFeatureExtractor.extract(retrieval, explicit_files=tuple(cmd.explicit_files))
            )
            caps = self._routing_capabilities()
            decision = self.routing_policy.select_route(
                features, {name: caps[name]} if name in caps else {},
                privacy_mode=getattr(self.config, "privacy_mode", "hybrid_redacted"),
                user_override_profile=name,
            )
            if decision.selected_profile != name:
                return None, None, decision, "; ".join(decision.reasons)
            return name, profile, decision, None

        specialist = getattr(self, "_specialist_execution", None)
        if specialist is not None:
            name, selected = specialist
            from kitt.adapters.providers.privacy import profile_processing_is_local
            privacy = str(getattr(self.config, "privacy_mode", "hybrid_redacted"))
            if privacy in {"offline", "local_only"} and not profile_processing_is_local(selected):
                raise PermissionError("Remote specialist model forbidden by privacy policy")
            ledger = getattr(self, "execution_budgets", {}).get(cmd.turn_id)
            if ledger is not None and _reverse_proxy_identity(selected) is not None:
                ledger.delegate_token_limits_to_provider()
            decision = RoutingDecision(
                route_id=f"specialist-{cmd.turn_id[:12]}", selected_profile=name,
                selected_tier="large" if selected.context_window > 8192 else "small",
                context_profile=None,
                reasons=("Per-specialist model profile selected at child admission.",),
                component_scores={name: 1.0},
                escalation_conditions=("provider_unavailable",),
                privacy_mode=privacy, privacy_decision="ALLOWED",
                policy_version="specialist-model-v1", created_at=str(time.time()),
            )
            return name, selected, decision, None
        principal_type = str(getattr(cmd.security_context, "principal_type", "") or "").upper()
        if task is not None:
            task_route = self._agent_route_for_task(
                task, cmd.mode, cmd.prompt, principal_type=principal_type
            )
        elif principal_type == "CONTRACT_PLANNER":
            task_route = "code-generation"
        elif principal_type == "CONTRACT_VALIDATOR":
            task_route = "validate-diff"
        else:
            task_route = "context-gather" if cmd.mode == "plan" else "code-generation"
        routed_name, routed_profile = self.router.resolve_profile_for_task(task_route)
        configured_exe_name, configured_exe = self.router.resolve_profile_for_task("code-generation")
        explicit_client_profile = getattr(self.execution_client, "profile", None)
        local_lan_route = any(
            getattr(profile, "trust_local_network", False) is True
            for profile in (routed_profile, configured_exe, explicit_client_profile)
        )
        llm_first_profile = (
            explicit_client_profile
            if _reverse_proxy_identity(explicit_client_profile) is not None
            else routed_profile
            if _reverse_proxy_identity(routed_profile) is not None
            else configured_exe
            if _reverse_proxy_identity(configured_exe) is not None
            else None
        )
        if llm_first_profile is not None and not local_lan_route:
            policy_mode = str(getattr(getattr(self, "egress_policy", None), "mode", "") or getattr(self.config, "privacy_mode", "hybrid_redacted"))
            if policy_mode in {"offline", "local_only"}:
                raise PermissionError("Reverse proxy performs remote processing and is blocked by the privacy policy")
            profile_name = (
                routed_name
                if llm_first_profile is routed_profile
                else configured_exe_name
                if llm_first_profile is configured_exe
                else str(getattr(llm_first_profile, "model", "") or "reverse-proxy")
            )
            ledger = getattr(self, "execution_budgets", {}).get(cmd.turn_id)
            if ledger is not None:
                ledger.delegate_token_limits_to_provider()
            decision = RoutingDecision(
                route_id=f"llm-first-{cmd.turn_id[:12]}",
                selected_profile=profile_name,
                selected_tier="large" if llm_first_profile.context_window > 8192 else "small",
                context_profile=None,
                reasons=("Reverse-proxy execution profile is explicitly configured; natural-language model routing is bypassed.",),
                component_scores={profile_name: 1.0},
                escalation_conditions=("validation_failed", "provider_unavailable"),
                privacy_mode=getattr(self.config, "privacy_mode", "hybrid_redacted"),
                privacy_decision="ALLOWED",
                policy_version="llm-first-v2",
                created_at=str(time.time()),
            )
            return profile_name, llm_first_profile, decision, None

        from kitt.context.query_plan import task_retrieval_text

        retrieval_prompt = task_retrieval_text(cmd.prompt)
        features = (
            TaskFeatureExtractor.from_task(task, prompt=retrieval_prompt, explicit_files=tuple(cmd.explicit_files))
            if task
            else TaskFeatureExtractor.extract(retrieval_prompt, explicit_files=tuple(cmd.explicit_files))
        )
        caps = self._routing_capabilities()
        privacy_mode = getattr(self.config, "privacy_mode", "hybrid_redacted")
        if local_lan_route:
            # Protect the selected LAN binding from generative routing to
            # a cloud profile before (and separately from) provider retry.
            privacy_mode = "local_only"
            caps = {name: cap for name, cap in caps.items() if cap.is_local}
            if explicit_client_profile is not None and not is_local_profile(explicit_client_profile):
                return None, None, None, "Explicit remote execution client conflicts with LAN-local routing."
        # Advisor-only models are never generative candidates.
        route_settings = getattr(self.router.config, "routing", {})
        caps.pop("decision", None)
        advisor_name = route_settings.get("decision")
        if advisor_name not in {routed_name, configured_exe_name}:
            caps.pop(advisor_name, None)
        from kitt.router.escalation import eligible_escalation
        journal = getattr(self, "turn_journal", None)
        cohort = None
        if (journal is not None and explicit_client_profile is None and self.execution_client is None
                and getattr(self.config, "decision_mode", "auto") != "off" and advisor_name != "off"):
            from kitt.router.evidence import comparable_profiles, prefer_challenger, profile_key, task_cohort

            cohort = task_cohort(cmd, features)
        routing_decision = None
        alternative = eligible_escalation(self, cmd, routed_profile, features=features, caps=caps)
        if alternative:
            escalation_name, escalation_profile = alternative
            # Rank only expressly configured execution candidates. Never
            # silently select a context/validation/provider profile.
            choices = {name: caps[name] for name in (routed_name, escalation_name) if name in caps}
            if choices:
                routing_decision = self.routing_policy.select_route(
                    features, choices, privacy_mode=privacy_mode,
                    user_override_profile=escalation_name if (
                        features.complexity == "HIGH" or features.risk in {"HIGH", "CRITICAL"}
                        or features.cross_module
                    ) else None,
                )
                if not routing_decision.selected_profile:
                    routing_decision = None
                elif cohort and len(choices) == 2 and comparable_profiles(routed_profile, escalation_profile):
                    identities = {routed_name: profile_key(routed_profile), escalation_name: profile_key(escalation_profile)}
                    preferred = routing_decision.selected_profile
                    challenger = escalation_name if preferred == routed_name else routed_name
                    evidence = journal.routing_evidence.summarize(cohort, tuple(identities.values()))
                    reason = prefer_challenger(evidence.get(identities[preferred]), evidence.get(identities[challenger]))
                    if reason:
                        checked = self.routing_policy.select_route(
                            features, choices, privacy_mode=privacy_mode, user_override_profile=challenger,
                        )
                        if checked.selected_profile == challenger:
                            routing_decision = replace(checked, reasons=(
                                *checked.reasons, f"Observed same-task routing evidence: {reason}.",
                            ))
        routing_decision = routing_decision or self.routing_policy.select_route(
            features,
            caps,
            privacy_mode=privacy_mode,
            user_override_profile=routed_name,
        )
        if not routing_decision.selected_profile and routed_name != configured_exe_name:
            routing_decision = self.routing_policy.select_route(
                features,
                caps,
                privacy_mode=privacy_mode,
                user_override_profile=configured_exe_name,
            )
        if not routing_decision.selected_profile:
            reason = "; ".join(routing_decision.reasons) or "No eligible execution profile"
            return None, None, routing_decision, reason
        exe_profile_name = routing_decision.selected_profile
        fallback_profile = routed_profile if exe_profile_name == routed_name else configured_exe
        exe_profile = self.router.config.profiles.get(exe_profile_name, fallback_profile)
        if exe_profile:
            from kitt.domain.local_model import effective_max_output_tokens, effective_context_window, uses_local_model_budget

            desired_output = (
                effective_max_output_tokens(exe_profile)
                if uses_local_model_budget(exe_profile) or getattr(exe_profile, "tier", None) in ("tiny", "small", "medium")
                else max(exe_profile.max_output_tokens,
                         min(4096, max(1024, exe_profile.context_window // 2)))
            )
            safe_output = min(
                desired_output,
                (effective_context_window(exe_profile) or exe_profile.context_window) - PromptBudget.MIN_INPUT_TOKENS,
            )
            exe_profile = replace(exe_profile, max_output_tokens=max(64, safe_output))
        if cohort:
            journal.begin_route_trial(cmd, cohort, exe_profile_name, exe_profile)
        return exe_profile_name, exe_profile, routing_decision, None
