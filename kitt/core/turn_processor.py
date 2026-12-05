from __future__ import annotations

import asyncio as _asyncio
import hashlib
import json
import logging
import re
import threading
import time
from kitt.llm.privacy import profile_processing_is_local

from dataclasses import replace
from pathlib import Path
from typing import List, Dict, Any, Optional, Callable, Iterator
from kitt.domain.entities import ModelProfile
from kitt.router.router import TaskRouter
from kitt.router.models import ModelCapabilities
from kitt.router.policy import RoutingPolicy
from kitt.memory.memory_manager import MemoryManager
from kitt.memory.shared_client import KittMemoryUnavailable
from kitt.skills.skill_manager import SkillManager
from kitt.skills.discovery import SkillDiscovery
from kitt.skills.loader import ProgressiveSkillLoader
from kitt.context_engine.engine import ContextEngine
from kitt.context.working_set import ConversationWorkingSetStore
from kitt.context_filter.context_resolver import ContextResolver
from kitt.context_filter.prompt_budget import PromptBudget, TokenCounter
from kitt.context.tool_receipts import (
    compact_consumed_tool_results as compact_tool_results,
    externalize_large_tool_results,
    mobile_context_under_pressure,
)
from kitt.context.token_ledger import TokenLedger
from kitt.context_filter.deterministic_extractor import DeterministicExtractor
from kitt.edit_format.parser import PatchParser
from kitt.edit_format.strategy import (
    EditStrategySelector,
    EditStrategyTracker,
    infer_edit_strategy_context,
)
from kitt.tools.build_detector import BuildDetector
from kitt.tools.log_reducer import LogReducer
from kitt.tools.registry import ToolRegistry
from kitt.tools.surface_selector import ToolSurfaceSelector
from kitt.llm.client import LLMClient
from kitt.llm.domain import ProviderRecoverableError
from kitt.llm.http_security import TransportCancelled
from kitt.core.session_state import SessionState
from kitt.core.turn_command import TurnCommand
from kitt.core.execution_budget import ExecutionBudgetExceeded
import uuid
from urllib.parse import urlsplit
from kitt.core.turn_events import (
    TurnEvent,
    TurnStarted,
    FilterCompleted,
    ContextResolved,
    BudgetApplied,
    ContextBuildCompleted,
    ModelSelected,
    EditApplied,
    TurnCompleted,
    TurnFailed,
    TurnCancelled,
    TurnBlocked,
)
from kitt.core.pending_action import PendingAction
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.logging import debug_event, trace_event
from kitt.core.turn_execution_guard import TurnExecutionGuard
from kitt.core.turn_helpers import (
    _attachment_retrieval_prompt as _attachment_retrieval_prompt,
    _reverse_proxy_identity,
    _same_reverse_proxy_endpoint as _same_reverse_proxy_endpoint,
    detect_chat_limit_message as detect_chat_limit_message,
)
from kitt.core.turn_tool_loop import TurnToolLoopMixin
from kitt.core.turn_finalization import TurnFinalizationMixin
from kitt.core.turn_context import TurnContextMixin
from kitt.core.turn_architect import TurnArchitectMixin
from kitt.core.turn_execution_slice import build_execution_slice
from kitt.core.turn_model import TurnModelMixin
from kitt.security.context import ExecutionSecurityContext
from kitt.security.capabilities import (
    capabilities_for_tools,
    READ_ONLY_CAPABILITIES,
    CAP_BROWSER_READ,
    CAP_BROWSER_WRITE,
    CAP_ARTIFACT_READ,
    CAP_ARTIFACT_WRITE,
)

logger = logging.getLogger(__name__)

_TURN_CONCURRENCY = 4
_TURN_THREAD_CAPACITY = _TURN_CONCURRENCY * 2
_TURN_SLOTS = threading.BoundedSemaphore(_TURN_CONCURRENCY)
_TURN_THREAD_SLOTS = threading.BoundedSemaphore(_TURN_THREAD_CAPACITY)


class TurnProcessor(
    TurnToolLoopMixin,
    TurnFinalizationMixin,
    TurnContextMixin,
    TurnArchitectMixin,
    TurnModelMixin,
):
    """Decoupled core turn coordinator for K.I.T.T."""
    reasoning_effort: int = 50

    def __init__(
        self,
        root_dir: str = ".",
        context_client: Optional[LLMClient] = None,
        execution_client: Optional[LLMClient] = None,
        event_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        history_service: Any = None,
        registry: Optional[ToolRegistry] = None,
        metrics_collector: Any = None,
        harness_service: Any = None,
        compaction_service: Any = None,
        memory_service: Any = None,
        skill_manager: Any = None,
        context_engine: Any = None,
        working_set: Any = None,
        config: Optional[RuntimeConfig] = None,
        workspace_id: Optional[str] = None,
        enable_context_summary: bool = False,
    ):
        self.root_path = Path(root_dir).resolve()
        self.config = config or RuntimeConfig()
        self.router = TaskRouter(root_dir=root_dir)
        self.routing_policy = RoutingPolicy()
        self.memory = memory_service or MemoryManager(
            root_dir=root_dir, persistence_enabled=self.config.persistence_enabled)
        self.skill_manager = skill_manager or SkillManager(
            root_dir=root_dir, persistence_enabled=self.config.persistence_enabled)
        self.context_engine = context_engine or ContextEngine(
            persistence_enabled=self.config.persistence_enabled
        )
        self.working_set = working_set or ConversationWorkingSetStore(
            root_dir=root_dir,
            persistence_enabled=self.config.persistence_enabled,
        )
        self.context_resolver = ContextResolver(root_dir=root_dir)
        self.deterministic_extractor = DeterministicExtractor()
        self.skill_discovery = SkillDiscovery(
            max_roots=self.config.skill_discovery_max_roots,
            max_depth=self.config.skill_discovery_max_depth,
            max_files=self.config.skill_discovery_max_files,
            max_file_bytes=self.config.skill_discovery_max_file_bytes,
            max_total_bytes=self.config.skill_discovery_max_total_bytes,
        )
        self.skill_loader = ProgressiveSkillLoader()
        self.diff_parser = PatchParser()
        self.edit_strategy_selector = EditStrategySelector()
        self.edit_strategy_tracker = EditStrategyTracker()
        self.build_detector = BuildDetector(root_dir=root_dir)
        self.log_reducer = LogReducer()
        self.registry = registry or ToolRegistry(root_dir=root_dir)
        self.diff_applier = self.registry.applier
        self.surface_selector = ToolSurfaceSelector(config=self.config)
        self.session_state = SessionState()
        self.pending_actions: Dict[str, PendingAction] = {}
        self.cancelled_turns: set[str] = set()
        self.turn_guard = TurnExecutionGuard(self.cancelled_turns)
        self.reasoning_effort: int = 50
        # Browser-session namespace for this Agent CLI window. The actual
        # reverse-proxy session is also scoped by KITT conversation_id so two
        # logical conversations can never queue incompatible cumulative
        # histories into the same browser chat.
        self._proxy_session_key = f"agent-window:{uuid.uuid4().hex}"
        self._closed = False

        self.context_client = context_client
        self.execution_client = execution_client
        self.event_callback = event_callback
        self.history_service = history_service
        if self.history_service is not None and hasattr(self.history_service, "repo"):
            self.edit_strategy_tracker.bind_repository(self.history_service.repo)
        self.metrics_collector = metrics_collector
        self.harness_service = harness_service
        self.compaction_service = compaction_service
        self._workspace_id = workspace_id
        self.enable_context_summary = enable_context_summary
        self._context_summary_cache: Dict[str, str] = {}
        self._cache_lock = threading.Lock()
        self._agent_trace_context: Optional[tuple[str, str]] = None
        self._adaptive_retrieval_ratio_fn: Optional[Callable[[Any, Any, TurnCommand], float]] = None
        self._routing_feedback_snapshot_fn: Optional[Callable[[Any], Dict[str, Dict[str, Any]]]] = None
        self._attachment_paths_by_turn: Dict[str, tuple[str, ...]] = {}
        self._attachment_wire_sent: set[str] = set()
        self._token_ledger = TokenLedger()
        self._active_conversations: set[str] = set()
        self._active_conversations_lock = threading.Lock()

    def set_proxy_session_scope(self, scope: str) -> None:
        """Override the reverse-proxy session namespace for a dedicated runtime.

        Child workers are short-lived processes, but retained children must keep
        the same browser conversation across task reassignments. A stable scope
        lets those workers reuse one named proxy session while sibling children
        remain isolated.
        """
        normalized = str(scope or "").strip()
        if not normalized:
            raise ValueError("Proxy session scope must be non-empty")
        self._proxy_session_key = normalized

    def _provider_session_key(
        self,
        profile,
        conversation_id: str,
        *,
        isolated_turn_id: str | None = None,
    ) -> str:
        if isolated_turn_id:
            return f"{self._proxy_session_key}:isolated:{conversation_id}:{isolated_turn_id}"
        if _reverse_proxy_identity(profile):
            return f"{self._proxy_session_key}:conversation:{conversation_id}"
        return conversation_id

    @staticmethod
    def _agent_route_for_task(task, mode: str = "", prompt: str = "") -> str:
        """Route only from explicit KITT task state; natural-language intent belongs to the LLM."""
        if mode == "plan":
            return "context-gather"
        raw_intent = getattr(task, "intent", "")
        intent = str(getattr(raw_intent, "value", raw_intent) or "").upper()
        if intent == "IMPLEMENT":
            return "code-generation"
        if intent in {"DEBUG", "REFACTOR"}:
            return "code-edit"
        if intent == "TEST":
            return "validate-diff"
        return "chat"

    @property
    def workspace_id(self) -> str:
        if self._workspace_id:
            return self._workspace_id
        if self.history_service and hasattr(self.history_service, "workspace"):
            return self.history_service.workspace_id
        return "local"

    def __enter__(self) -> "TurnProcessor":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def close(self):
        self._closed = True
        if hasattr(self, "context_engine") and self.context_engine:
            try:
                self.context_engine.close()
            except Exception:
                pass
        if hasattr(self, "working_set") and self.working_set:
            try:
                self.working_set.close()
            except Exception:
                pass

    def _cancel_requested(self, turn_id: str) -> bool:
        guard = getattr(self, "turn_guard", None)
        return bool(guard and guard.is_cancelled(turn_id))

    def _mark_cancelled(self, turn_id: str) -> bool:
        cancellation = getattr(self, "_transport_cancellations", {}).get(turn_id)
        if cancellation is not None: cancellation.cancel()
        guard = getattr(self, "turn_guard", None)
        if guard is None:
            cancelled = getattr(self, "cancelled_turns", None)
            if cancelled is not None:
                cancelled.add(turn_id)
            return False
        return guard.cancel(turn_id)

    def _emit(self, event_name: str, payload: Dict[str, Any]):
        callback = getattr(self, "event_callback", None)
        if not callback or getattr(self, "_closed", False):
            return
        data = payload
        context = self._agent_trace_context
        if context and isinstance(payload, dict):
            data = dict(payload)
            data.setdefault("turn_id", context[0])
            data.setdefault("conversation_id", context[1])
        callback(event_name, data)

    def _record_latency(
        self,
        turn_id: str,
        phase: str,
        duration_ms: float,
        *,
        elapsed_ms: float = 0.0,
        detail: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload = {
            "turn_id": turn_id,
            "phase": phase,
            "duration_ms": round(max(0.0, float(duration_ms)), 2),
            "elapsed_ms": round(max(0.0, float(elapsed_ms)), 2),
            "detail": dict(detail or {}),
        }
        logger.info(
            "latency turn=%s phase=%s duration_ms=%.2f elapsed_ms=%.2f detail=%s",
            turn_id, phase, payload["duration_ms"], payload["elapsed_ms"], payload["detail"],
        )
        try:
            self._emit("LatencyRecorded", payload)
        except Exception:
            # Observability is strictly fail-open: a broken metrics consumer
            # must never alter tool, approval, cancellation or response flow.
            logger.debug("latency callback failed", exc_info=True)
        return payload

    @staticmethod
    def _paths_from_tool(tool_name: str, tool_args: Dict[str, Any], tool_result: Any = None) -> List[str]:
        if tool_name in {"read_file", "write_file"}:
            path = tool_args.get("path") or tool_args.get("file")
            return [path] if path else []
        if tool_name == "apply_patch":
            edit_result = getattr(tool_result, "metadata", {}).get("edit_result") if tool_result else None
            if edit_result:
                return list(edit_result.applied_files + edit_result.created_files)
        return []

    def _compact_consumed_tool_results(
        self,
        messages: List[Dict[str, str]],
        profile,
        conversation_id: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> int:
        """Replace already-consumed host payloads with compact receipts.

        Browser-backed reverse-proxy sessions retain the original message history
        as part of their conversation identity, so their messages stay untouched.
        Stateless/local providers can safely reclaim those tokens after the model
        has already consumed the result and proposed its next action.
        """
        if _reverse_proxy_identity(profile) is not None:
            return 0
        artifact_store = getattr(self, "artifact_store", None)
        if (artifact_store is not None and conversation_id
                and not getattr(self.config, "workspace_file_tools_only", False)):
            externalize_large_tool_results(
                messages,
                store=artifact_store,
                workspace_id=self.workspace_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                min_tokens=max(32, int(self.config.tool_receipt_min_tokens)),
            )
        return compact_tool_results(
            messages,
            min_tokens=max(32, int(self.config.tool_receipt_min_tokens)),
            max_excerpt_chars=max(80, int(self.config.tool_receipt_excerpt_chars)),
        )

    def _mobile_context_pressure(self, messages, system_prompt, profile):
        if (_reverse_proxy_identity(profile) is not None
                or not getattr(self.config, "workspace_file_tools_only", False)):
            return False
        available = PromptBudget(profile.context_window, profile.max_output_tokens).max_input_tokens
        used = self._token_ledger_instance().total_input_tokens(system_prompt, messages)
        return mobile_context_under_pressure(used, available)

    def _mobile_context_fits(self, messages, system_prompt, profile):
        if (_reverse_proxy_identity(profile) is not None
                or not getattr(self.config, "workspace_file_tools_only", False)):
            return True
        available = PromptBudget(profile.context_window, profile.max_output_tokens).max_input_tokens
        return self._token_ledger_instance().total_input_tokens(system_prompt, messages) <= available

    def _fit_tool_output(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
        output: str,
        profile,
        wrapper_prefix: str = "",
        wrapper_suffix: str = "",
    ) -> str:
        if _reverse_proxy_identity(profile) is not None:
            return output

        prompt_budget = PromptBudget(profile.context_window, profile.max_output_tokens)

        max_allowed = prompt_budget.max_input_tokens
        used = (
            self._token_ledger_instance().total_input_tokens(system_prompt, messages)
            + self._token_ledger_instance().count_text(wrapper_prefix + wrapper_suffix)
        )
        remaining = max(0, max_allowed - used - 80)
        if remaining <= 0:
            return ""
        if TokenCounter.count_tokens(output) <= remaining:
            return output
        return prompt_budget._truncate_to_tokens(output, remaining)

    def _rebudget_execution_messages(
        self, messages: List[Dict[str, str]], system_prompt: str, profile
    ) -> None:
        """Keep each follow-up request inside provider input budget."""
        if _reverse_proxy_identity(profile) is not None:
            return
        available = PromptBudget(
            profile.context_window, profile.max_output_tokens
        ).max_input_tokens
        used = self._token_ledger_instance().total_input_tokens(system_prompt, messages)
        if used <= available:
            return
        if getattr(self.config, "workspace_file_tools_only", False):
            # The live loop has already compacted consumed results. Never truncate
            # the original user request, native call envelopes or unconsumed output.
            # The restricted dispatch guard stops rather than sending an oversized prompt.
            return
        excess = used - available
        for index in range(1, len(messages)):
            if excess <= 0:
                break
            message = messages[index]
            current = message.get("content", "")
            # The browser proxy uses user history to identify conversation resets.
            # Keep that identity stable across follow-up tool requests.
            if _reverse_proxy_identity(profile) is not None and message.get("role") == "user":
                continue
            # Preserve structural tool envelopes: truncating bridge tags or tool result
            # envelopes corrupts JSON/tool protocol and causes reverse-proxy session resets.
            if message.get("role") == "assistant" and ("<kitt-tool>" in current or "</kitt-tool>" in current):
                continue
            if message.get("role") == "user" and ("result from the host" in current[:512].lower()
                    or current.startswith("[KITT TOOL RECEIPT]")):
                continue
            current_tokens = TokenCounter.count_tokens(current)
            if current_tokens <= 64:
                continue
            target = max(64, current_tokens - excess)
            trimmed = PromptBudget(profile.context_window, profile.max_output_tokens)._truncate_to_tokens(current, target)
            message["content"] = trimmed
            excess -= max(0, current_tokens - TokenCounter.count_tokens(trimmed))
        # Synchronize once after in-place mutations so subsequent tool-loop passes
        # reuse estimates for every unchanged message.
        self._token_ledger_instance().total_input_tokens(system_prompt, messages)

    def _token_ledger_instance(self) -> TokenLedger:
        ledger = getattr(self, "_token_ledger", None)
        if ledger is None:
            ledger = TokenLedger()
            self._token_ledger = ledger
        return ledger

    def _routing_capabilities(self) -> Dict[str, ModelCapabilities]:
        caps: Dict[str, ModelCapabilities] = {}
        for name, profile in self.router.config.profiles.items():
            is_local = profile_processing_is_local(profile)
            tier = "small" if name == "context" or profile.context_window <= 8192 else "large"
            caps[name] = ModelCapabilities(
                profile_name=name,
                tier=tier,
                input_context_limit=profile.context_window,
                max_output_tokens=profile.max_output_tokens,
                supports_json=profile.supports_json,
                supports_native_tools=True,
                tool_call_reliability=0.8 if profile.supports_tools else 0.6,
                code_edit_score=0.75 if tier == "small" else 0.9,
                reasoning_score=0.75 if tier == "small" else 0.9,
                languages=(),
                is_local=is_local,
                privacy_class="local" if is_local else "cloud",
            )

        feedback_fn = self._routing_feedback_snapshot_fn
        if feedback_fn is None:
            return caps
        try:
            snapshot = feedback_fn(self)
        except Exception:
            return caps
        for name, cap in tuple(caps.items()):
            feedback = snapshot.get(name) or {}
            samples = int(feedback.get("samples", 0))
            if samples < 3:
                continue
            rate = max(0.0, min(float(feedback.get("success_rate", 0.5)), 1.0))
            weight = min(0.40, samples / 50.0)
            def blend(old: float) -> float:
                return max(0.05, min(1.0, float(old) * (1.0 - weight) + rate * weight))
            caps[name] = replace(
                cap,
                tool_call_reliability=blend(cap.tool_call_reliability),
                code_edit_score=blend(cap.code_edit_score),
                reasoning_score=blend(cap.reasoning_score),
            )
        return caps

    def arun_turn_with_approval(self, cmd: TurnCommand, approval_handler):
        """Keep the restricted ACP turn alive across operator decisions."""
        return self.arun_turn(cmd, approval_handler=approval_handler)

    async def arun_turn(self, cmd: TurnCommand, *, approval_handler=None):
        """Stream the blocking synchronous turn loop without blocking asyncio.

        Providers and host tools are intentionally synchronous today. Run the
        iterator on a producer thread and bridge events through a bounded async
        queue so TUI/daemon heartbeats, cancellation and other tasks continue
        to make progress while a model/tool call is blocked.
        """

        loop = _asyncio.get_running_loop()
        queue: _asyncio.Queue = _asyncio.Queue(maxsize=128)
        sentinel = object()
        stop = threading.Event()
        from queue import Queue, Empty
        decisions = Queue(maxsize=1)

        def await_approval():
            while not stop.is_set() and not self._cancel_requested(cmd.turn_id):
                try:
                    return decisions.get(timeout=0.1)
                except Empty:
                    continue
            return None

        def put(item, timeout: float = 30.0) -> bool:
            if stop.is_set():
                return False
            future = _asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            try:
                future.result(timeout=timeout)
                return True
            except Exception:
                future.cancel()
                return False

        def produce() -> None:
            iterator = None
            try:
                if approval_handler is not None:
                    cmd._inline_approval = await_approval
                iterator = self.run_turn(cmd)
                for event in iterator:
                    if stop.is_set() or not put(event):
                        break
            except BaseException as exc:
                if not stop.is_set():
                    put(TurnFailed(error=str(exc)), timeout=5.0)
            finally:
                if iterator is not None and hasattr(iterator, "close"):
                    try:
                        iterator.close()
                    except Exception:
                        pass
                if approval_handler is not None:
                    cmd.__dict__.pop("_inline_approval", None)
                if not stop.is_set():
                    put(sentinel, timeout=5.0)

        slot_lock = threading.Lock()
        slot_held = False

        def release_slot() -> None:
            nonlocal slot_held
            with slot_lock:
                if not slot_held:
                    return
                slot_held = False
            _TURN_SLOTS.release()

        def bounded_produce() -> None:
            try:
                produce()
            finally:
                _TURN_THREAD_SLOTS.release()

        producer: threading.Thread | None = None
        stream_completed = False
        thread_slot_held = False
        conversation_claimed = False

        def release_conversation() -> None:
            nonlocal conversation_claimed
            if not conversation_claimed:
                return
            with self._active_conversations_lock:
                self._active_conversations.discard(cmd.conversation_id)
            conversation_claimed = False

        try:
            while True:
                with self._active_conversations_lock:
                    if cmd.conversation_id not in self._active_conversations:
                        self._active_conversations.add(cmd.conversation_id)
                        conversation_claimed = True
                        break
                await _asyncio.sleep(0.01)

            while True:
                if not _TURN_SLOTS.acquire(blocking=False):
                    await _asyncio.sleep(0.01)
                    continue
                slot_held = True
                if _TURN_THREAD_SLOTS.acquire(blocking=False):
                    thread_slot_held = True
                    break
                release_slot()
                await _asyncio.sleep(0.01)

            producer = threading.Thread(
                target=bounded_produce,
                name=f"kitt-turn-{cmd.turn_id[:12]}",
                daemon=True,
            )
            try:
                producer.start()
                thread_slot_held = False
            except Exception:
                if thread_slot_held:
                    _TURN_THREAD_SLOTS.release()
                    thread_slot_held = False
                raise

            while True:
                item = await queue.get()
                if item is sentinel:
                    stream_completed = True
                    break
                yield item
                if approval_handler is not None:
                    from kitt.core.turn_events import ApprovalRequired
                    if isinstance(item, ApprovalRequired):
                        grant = None
                        try:
                            if not self._cancel_requested(cmd.turn_id):
                                grant = await approval_handler(item)
                        except Exception:
                            logger.exception("Inline approval handler failed for turn %s", cmd.turn_id)
                        finally:
                            decisions.put_nowait(grant)
        finally:
            # A cancelled producer may remain blocked in synchronous provider
            # code. Release logical turn capacity immediately, but keep its
            # producer-thread permit until the thread actually exits. This
            # preserves prompt recovery without allowing unbounded orphan
            # thread growth.
            if not stream_completed:
                self._mark_cancelled(cmd.turn_id)
            stop.set()
            release_slot()
            release_conversation()
            if thread_slot_held:
                _TURN_THREAD_SLOTS.release()
                thread_slot_held = False
            if producer is not None and producer.is_alive():
                deadline = loop.time() + 2.0
                while producer.is_alive() and loop.time() < deadline:
                    await _asyncio.sleep(0.02)

    def _history_context(self, conversation_id: str, max_messages: int = 12,
                         exclude_prompt: Optional[str] = None) -> str:
        if not self.history_service:
            return ""
        if hasattr(self.history_service, "tree"):
            from kitt.history.context_builder import HistoryContextBuilder
            return HistoryContextBuilder(self.history_service.tree).build(conversation_id, max_tokens=1200)
        repo = self.history_service.repo
        if hasattr(repo, "get_recent_messages_for_conversation"):
            selected = repo.get_recent_messages_for_conversation(
                conversation_id,
                max_messages,
            )
        else:
            messages = repo.get_messages_for_conversation(conversation_id)
            selected = messages[-max_messages:]
        if exclude_prompt and selected and selected[-1]["role"] == "user" and selected[-1]["content"] == exclude_prompt:
            selected = selected[:-1]
        return "\n".join(f"{m['role']}: {m['content']}" for m in selected)

    @staticmethod
    def _args_digest(args: Dict[str, Any]) -> str:
        raw = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _runtime_operations_for_tools(
        planned_tools,
        edit_strategy: str = "",
    ) -> tuple[str, ...]:
        """Expose authorized operations, optionally prioritizing an edit strategy."""
        from kitt.runtime.safe_runtime import OPERATION_SPECS

        capabilities = capabilities_for_tools(planned_tools or [])
        default_edits = (
            "repo.edit_symbol", "repo.write_file", "repo.create_directory", "patch.apply",
        )
        edit_orders = {
            "architect_editor": (
                "repo.edit_symbol", "patch.apply", "repo.write_file", "repo.create_directory",
            ),
            "structured_symbol": (
                "repo.edit_symbol", "patch.apply", "repo.write_file", "repo.create_directory",
            ),
            "unified_diff": (
                "patch.apply", "repo.edit_symbol", "repo.write_file", "repo.create_directory",
            ),
            "search_replace": (
                "patch.apply", "repo.edit_symbol", "repo.write_file", "repo.create_directory",
            ),
            "whole_file": (
                "repo.create_directory", "repo.write_file", "patch.apply", "repo.edit_symbol",
            ),
        }
        edits = edit_orders.get(str(edit_strategy or ""), default_edits)
        preferred_order = (
            "repo.read", "repo.list", "repo.graph", "repo.batch_read", "repo.search", "vfs.catalog",
            "mcp.discover", "mcp.describe", "mcp.call", "repo.inspect_symbol",
            "repo.read_symbol", "repo.references",
            "flow.execute", "program.execute",
            "plan.submit", "plan.inspect", "plan.next", "plan.dispatch", "plan.dispatch_ready", "plan.verify", "plan.checkpoint",
            *edits,
            "process.run", "computer.status", "computer.run", "artifacts.store", "artifacts.read",
            "children.spawn", "children.send", "children.inspect",
            "goal.inspect", "goal.update", "memory.query", "memory.correct",
            "memory.concept", "memory.link",
            "browser.open", "browser.inspect", "browser.screenshot",
            "browser.click", "browser.type", "browser.close",
            "state.get", "state.set", "state.list", "handles.resolve",
        )
        allowed = []
        for name in preferred_order:
            spec = OPERATION_SPECS.get(name)
            if spec is None:
                continue
            if spec.required_capability is None or spec.required_capability in capabilities:
                allowed.append(name)
        return tuple(allowed)

    def _tool_definitions(self, enabled_tools, planned_tools=None) -> list[dict]:
        """Return the exact model-visible tool schemas for this execution turn."""
        if not enabled_tools:
            return []

        definitions = [
            dict(item)
            for item in self.registry.get_tool_definitions(enabled_tools)
        ]
        if "kitt_runtime" not in enabled_tools or len(enabled_tools) != 1:
            return definitions

        edit_strategy = str(
            getattr(self.session_state, "edit_strategy", "search_replace")
            or "search_replace"
        )
        operations = self._runtime_operations_for_tools(
            planned_tools or enabled_tools,
            edit_strategy=edit_strategy,
        )
        from kitt.security.workspace_file_surface import enabled, OPERATIONS
        if enabled(self.config):
            operations = tuple(op for op in operations if op in OPERATIONS)
        runtime_definition = dict(definitions[0])
        runtime_args = dict(runtime_definition.get("args") or {})
        runtime_args["operation"] = {
            "type": "string",
            "enum": list(operations),
        }
        runtime_definition["args"] = runtime_args
        if enabled(self.config):
            runtime_definition["description"] = (
                "Read and list workspace files, or write complete UTF-8 file content "
                "with approval. repo.graph queries dependencies. repo.batch_read {calls:[{id,operation,arguments}]} groups up to 4 independent reads. vfs.catalog {action:list/search/read,prefix?,query?,paths?,limit?,offset?} discovers skills/tools. No shell, deletion or hidden/external paths."
            )
        return [runtime_definition]

    def _tool_instructions(
        self, enabled_tools, planned_tools=None, *,
        agent_envelope: bool = False, capability_snapshot: str = "",
    ) -> str:
        if not enabled_tools:
            return "No host tools are enabled. Answer directly."
        from kitt.security.workspace_file_surface import enabled
        if enabled(self.config):
            return (
                "Use only declared host tools with workspace-relative paths. "
                "Call the tools structurally, never print tool syntax or pretend to execute. "
                "For file creation or editing, use the write operation instead of printing code. "
                "If no filename is specified, choose one suitable for the requested artifact. "
                "Use repo.list only if needed, repo.read for missing evidence, and repo.write_file "
                "with path and complete content for an approved write. Reuse prior results. "
                "For architecture/impact use repo.graph; verify inferred edges. Batch independent reads. Use vfs.catalog for skills and tool metadata. Report only verified effects. "
                "Commands and other operations are unavailable in this profile."
            )

        if agent_envelope and "kitt_runtime" in enabled_tools and len(enabled_tools) == 1:
            # The gateway already receives the exact tool schema separately.
            # Do not teach its model the legacy <kitt-tool> response format.
            plan_operations = self._runtime_operations_for_tools(
                planned_tools or enabled_tools,
                edit_strategy=str(getattr(self.session_state, "edit_strategy", "search_replace") or "search_replace"),
            )
            plan_hint = (
                "For plan.submit use arguments.proposal={schema_version:1,objective:'...',"
                "tasks:[{local_id:'t01',title:'...',role:'IMPLEMENT',depends_on:[],"
                "paths:['relative/file.ext'],check_ids:[]}]}. "
                "Do not put tasks at arguments root. "
                "plan.verify requires a previously submitted plan and task_id. "
                if "plan.submit" in plan_operations else ""
            )
            return (
                "Host tool: kitt_runtime. Use ONLY the operations enumerated in "
                "the host-provided tool schema. For WebChat use one JSON object "
                "with action=use_tool, tool=kitt_runtime, "
                "tool_input={operation,arguments}, content=null, "
                "reasoning_summary and loop=null. When provider-native function calling "
                "is offered, use exactly one declared native host function call instead. "
                "Do not use XML tool tags. "
                + ("Prefer repo.batch_read for up to eight independent reads, each with "
                   "its own id, operation and arguments. " if "repo.batch_read" in plan_operations else "")
                +
                "repo.write_file creates files; patch.apply edits files; "
                "process.run takes argv arrays, not shell strings, and cannot "
                "create workspace files using shell redirection. "
                "For public Git source checkout, use one direct git clone argv "
                "per repository with network=true and workspace-relative cwd; "
                "create directories separately with repo.create_directory and "
                "initialize Git with direct argv ['git','init']. Never bundle "
                "Git setup or clones into bash -c, sh -c or &&. "
                "Do not read or list .git with repo.read, repo.list or read_file; "
                "when process.run is available, inspect Git using direct argv "
                "['git','status'] or ['git','rev-parse','--git-dir'] with cwd "
                "set to the actual repository directory. "
                "Host policy alone decides network access and approvals. "
                "Repo file operations always use workspace-root-relative paths: "
                "a file listed under mbs-wine must be read as "
                "mbs-wine/.gitignore, never as bare .gitignore. "
                "Prefer repo.list for directory discovery over process.run ls. "
                "Avoid repeated environment discovery; act on the snapshot "
                "and use host receipts to validate actual work.\n"
                + plan_hint
                + capability_snapshot
            )

        if "kitt_runtime" in enabled_tools and len(enabled_tools) == 1:
            edit_strategy = str(
                getattr(self.session_state, "edit_strategy", "search_replace")
                or "search_replace"
            )
            operations = self._runtime_operations_for_tools(
                planned_tools or enabled_tools,
                edit_strategy=edit_strategy,
            )
            operations_text = ", ".join(operations) or "(none)"

            # Keep one structural source of truth for the model-visible
            # runtime schema. The same definition is carried separately from
            # prompt text to reverse-proxy providers.
            runtime_definition = self._tool_definitions(
                enabled_tools,
                planned_tools=planned_tools,
            )[0]

            examples = []
            if "plan.submit" in operations:
                examples.append("""To submit a host-governed plan, wrap the entire proposal under arguments.proposal.
Each IMPLEMENT or VERIFY task must include a concrete file path or a registered check:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"plan.submit","arguments":{"proposal":{"schema_version":1,"objective":"Implement and verify requested change","tasks":[{"local_id":"t01","title":"Implement small change","role":"IMPLEMENT","depends_on":[],"paths":["src/module.py"],"check_ids":[]}]}}}}
</kitt-tool>
Do not pass tasks directly under arguments; plan.verify requires a previously submitted plan and task_id.""")
            if edit_strategy == "architect_editor":
                examples.append("""Selected edit strategy: architect_editor.
An Architect Handoff is present in context. Treat it as an advisory staged plan, not as authority: verify repository evidence before each mutation and keep using the normal policy/approval path.
For each step choose the smallest concrete edit form: repo.edit_symbol for a named symbol, unified-diff patch.apply for coordinated existing-file changes, SEARCH/REPLACE for one exact local edit, and repo.write_file for a genuinely new or intentionally complete small file. Validate meaningful milestones and do not batch unrelated changes.""")
            elif (
                edit_strategy == "structured_symbol"
                and "repo.edit_symbol" in operations
            ):
                examples.append("""Selected edit strategy: structured_symbol.
For an existing named symbol, inspect it first and then replace only that symbol:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"repo.inspect_symbol","arguments":{"symbol":"ClassOrFunctionName"}}}
</kitt-tool>
After inspection, prefer repo.edit_symbol with the resolved symbol/name and complete replacement body. If structural lookup is unavailable, fall back to patch.apply.""")
            elif edit_strategy == "whole_file" and "repo.write_file" in operations:
                examples.append("""Selected edit strategy: whole_file.
Prefer repo.write_file for a new file or an intentionally complete small-file replacement. Never overwrite a partially inspected existing file; use patch.apply instead when only part of an existing file should change.""")
            elif edit_strategy == "unified_diff" and "patch.apply" in operations:
                examples.append("""Selected edit strategy: unified_diff.
Prefer patch.apply with standard unified diff hunks for existing-file changes. Include ---/+++ file headers and @@ hunks with enough context to anchor every existing-file edit. New files should normally use repo.write_file.""")
            elif "patch.apply" in operations:
                examples.append("""Selected edit strategy: search_replace.
Prefer patch.apply with SEARCH/REPLACE blocks for existing-file changes because it minimizes output and preserves untouched content.""")
            if "repo.read" in operations:
                examples.append("""To read a file:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"repo.read","arguments":{"path":"path.ext","start_line":1,"end_line":100}}}
</kitt-tool>""")
            if "repo.write_file" in operations:
                examples.append("""To create or deliberately replace a complete file, use repo.write_file:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"repo.write_file","arguments":{"path":"path/to/file.ext","content":"complete file content"}}}
</kitt-tool>""")
            if "patch.apply" in operations:
                if edit_strategy in {"unified_diff", "architect_editor"}:
                    examples.append("""To edit an existing file with unified diff:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"patch.apply","arguments":{"patch":"--- a/path/to/file.ext\\n+++ b/path/to/file.ext\\n@@ -1,2 +1,2 @@\\n context line\\n-old line\\n+new line"}}}
</kitt-tool>""")
                else:
                    examples.append("""To edit an existing file, patch.apply uses SEARCH/REPLACE blocks:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"patch.apply","arguments":{"patch":"path/to/file.ext\\n<<<<<<< SEARCH\\nexact original text\\n=======\\nreplacement content\\n>>>>>>> REPLACE"}}}
</kitt-tool>""")
            if "process.run" in operations:
                examples.append("""To inspect Git metadata, do not use repo.read/repo.list/read_file on .git; it is protected. Run Git itself using process.run with argv ['git','status'] or ['git','rev-parse','--git-dir'] and cwd at the repository directory.
To run a build/test/validation command, process.run is argv-only and never invokes a shell:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"process.run","arguments":{"argv":["npm","run","build"],"cwd":"frontend","timeout_seconds":120}}}
</kitt-tool>
Do not use command, cmd, args, sh -c, bash -c, cmd.exe /c, PowerShell, redirection, pipes, or &&.""")
            if "browser.open" in operations:
                examples.append("""Browser automation uses a separate reverse-proxy tab.
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"browser.open","arguments":{"url":"http://localhost:4200"}}}
</kitt-tool>
Use browser.inspect for bounded DOM/text and browser.screenshot for visual validation. Screenshots are attached only to the next model request; never request or reproduce base64.""")
            if "browser.click" in operations:
                examples.append("""Interactive browser actions require browser.write and may require approval:
<kitt-tool>
{"name":"kitt_runtime","arguments":{"operation":"browser.click","arguments":{"selector":"#submit"}}}
</kitt-tool>""")
            examples_text = "\n".join(examples)

            return f"""
Available host tool: {[runtime_definition]}
CORE RULES:
- Never use process.run, shell redirection, printf, cat, echo, heredocs, or mkdir to create/edit workspace files. Use repo.write_file, repo.create_directory, or patch.apply instead.
1. Focus strictly on user request.
2. Do not expose chain-of-thought. Emit the tool call directly when action is needed.
3. Once fulfilled, STOP calling tools and answer directly.

TURN TOOL POLICY:
Supported operations for this turn: {operations_text}.
{examples_text}
""".strip()

        instructions = f"""
Available host tools: {self._tool_definitions(enabled_tools, planned_tools=planned_tools)}
For a host tool, respond with exactly:
<kitt-tool>
{{"name":"read_file","arguments":{{"path":"relative/path.py","start_line":1,"end_line":200}}}}
</kitt-tool>
RULES:
1. Focus strictly on the user's explicit request. Do not make unrequested changes or edits to other files.
2. Exact Path Adherence: When the user references a file (e.g. `@apresentacao.html` or `apresentacao.html`) or when files are provided in context, you MUST use the EXACT relative file path specified. NEVER invent new directory structures (such as `src/`, `src/html/`, `html/`, `app/`) and NEVER duplicate the file under a new directory.
3. Reason internally. Never emit chain-of-thought or <think>/<thought> blocks.
4. Once the requested task is fulfilled, STOP calling tools and answer directly with a concise summary.
4a. The .git directory is protected from read_file/list_files; use git_status, git_diff or policy-controlled Git commands to inspect repository state. Do not retry direct .git reads.
5. ACTION MANDATE: If the user asks to edit, update, modify, fix, or create a file, you MUST emit a tool call (`write_file` or `apply_patch`). NEVER output the updated file content as plain chat text or markdown without a tool call; call the tool directly so K.I.T.T. writes the changes to disk.
"""
        if "write_file" in enabled_tools:
            instructions += """
To create or overwrite a file, use write_file:
<kitt-tool>
{"name":"write_file","arguments":{"path":"relative/path.ext","content":"file content here"}}
</kitt-tool>
"""
        if "apply_patch" in enabled_tools:
            instructions += """
To edit an existing file, apply_patch accepts SEARCH/REPLACE blocks or standard unified diff.
SEARCH/REPLACE example:
<kitt-tool>
{"name":"apply_patch","arguments":{"patch":"path/to/file.ext\\n<<<<<<< SEARCH\\nexact original lines to find\\n=======\\nreplacement lines\\n>>>>>>> REPLACE"}}
</kitt-tool>
Unified diff example:
<kitt-tool>
{"name":"apply_patch","arguments":{"patch":"--- a/path/to/file.ext\\n+++ b/path/to/file.ext\\n@@ -1,2 +1,2 @@\\n context line\\n-old line\\n+new line"}}
</kitt-tool>
For an existing file, unified-diff insertion hunks must include context/deleted lines so the edit remains content-anchored. You may also emit SEARCH/REPLACE blocks directly:
path/to/file.ext
<<<<<<< SEARCH
exact original lines to find
=======
replacement lines
>>>>>>> REPLACE
"""
        if "python_compute" in enabled_tools:
            instructions += """
Safe computation tool: python_compute
Use it only when deterministic calculation or JSON transformation is useful.
To call it, your entire response must be exactly:
<kitt-python-compute>
{{"code":"Python-subset source; assign final value to _result","inputs":{{}},"result_var":"_result"}}
</kitt-python-compute>
Do not add markdown or prose around a tool call. Wait for the tool result before answering.
The tool has no imports, files, network, shell, reflection, functions, classes, threads, or external packages.
Available modules are math, statistics, and json; Decimal and Fraction are also available.
Use read_file/search/repository_map for project data and pass only selected JSON values through inputs.
"""
        return instructions.strip()


    @staticmethod
    def _browser_origin_scope(prompt: str) -> tuple[str, ...]:
        text = str(prompt or "")
        scope: list[str] = []
        explicit_url_matches = re.findall(
            r"https?://[^\s<>'\"\]\)]+",
            text,
            flags=re.IGNORECASE,
        )

        def add_origin(candidate: str) -> None:
            try:
                parsed = urlsplit(candidate.rstrip(".,;:!?"))
                host = parsed.hostname
                if (
                    not host
                    or parsed.username
                    or parsed.password
                    or parsed.scheme.lower() not in {"http", "https"}
                ):
                    return
                host_ascii = host.encode("idna").decode("ascii").lower()
                display_host = (
                    f"[{host_ascii}]"
                    if ":" in host_ascii and not host_ascii.startswith("[")
                    else host_ascii
                )
                port = parsed.port
                scheme = parsed.scheme.lower()
                default_port = 80 if scheme == "http" else 443
                origin = f"{scheme}://{display_host}"
                if port is not None and port != default_port:
                    origin += f":{port}"
                scope.append(origin)
            except (UnicodeError, ValueError):
                return

        residual = text
        for match in explicit_url_matches:
            add_origin(match)
            residual = residual.replace(match, " ")

        bare_local = re.compile(
            r"(?<![\w.])(?:localhost|127\.0\.0\.1)(?::\d{1,5})?"
            r"|\[::1\](?::\d{1,5})?",
            flags=re.IGNORECASE,
        )
        for match in bare_local.finditer(residual):
            add_origin(f"http://{match.group(0)}")

        return tuple(dict.fromkeys(scope))

    def _browser_authorities_for_turn(
        self,
        cmd: TurnCommand,
        exe_client: LLMClient,
        exe_profile: ModelProfile,
    ) -> tuple[str, ...]:
        origin_scope = self._browser_origin_scope(cmd.prompt)
        if not origin_scope or _reverse_proxy_identity(exe_profile) is None:
            return ()
        session_key = self._provider_session_key(exe_profile, cmd.conversation_id)
        try:
            gateway = exe_client.create_kitt_proxy_browser_gateway(
                session_key,
                origin_scope=origin_scope,
            )
        except Exception as exc:
            logger.debug("browser gateway discovery failed: %s", exc)
            return ()
        if gateway is None:
            return ()
        self.registry.bind_browser_gateway(cmd.conversation_id, gateway)
        authorities = [CAP_BROWSER_READ]
        if cmd.mode not in {"plan", "ask"}:
            authorities.append(CAP_BROWSER_WRITE)
        return tuple(authorities)

    def _security_context_for_turn(self, cmd: TurnCommand, planned_tools) -> ExecutionSecurityContext:
        if cmd.security_context is not None:
            ctx = cmd.security_context
            if isinstance(ctx, dict):
                ctx = ExecutionSecurityContext.from_dict(ctx)
            ctx.assert_scope(self.workspace_id, cmd.conversation_id)
            return ctx.with_turn(cmd.turn_id)
        caps = capabilities_for_tools(planned_tools)
        caps.add(CAP_ARTIFACT_READ)
        if cmd.mode not in {"plan", "ask"}:
            caps.add(CAP_ARTIFACT_WRITE)
        if cmd.mode in {"plan", "ask"}:
            caps &= set(READ_ONLY_CAPABILITIES)
        return ExecutionSecurityContext.create_user_context(
            workspace_id=self.workspace_id,
            conversation_id=cmd.conversation_id,
            turn_id=cmd.turn_id,
            capabilities=caps,
        )

    def run_turn(self, cmd: TurnCommand) -> Iterator[TurnEvent]:
        """Run a turn through the single native lifecycle and execution path."""
        journal = getattr(self, "turn_journal", None)
        if journal is None:
            yield from self._run_turn_core(cmd)
            return

        journal.begin(cmd)
        terminal = False
        previous_context = getattr(self, "_agent_trace_context", None)
        self._agent_trace_context = (cmd.turn_id, cmd.conversation_id)
        try:
            for event in self._run_turn_core(cmd):
                journal.observe(cmd, event)
                if isinstance(
                    event,
                    (TurnCompleted, TurnFailed, TurnBlocked, TurnCancelled),
                ):
                    terminal = True
                yield event
        except BaseException as exc:
            if journal.run_coordinator is not None:
                try:
                    journal.run_coordinator.transition(
                        cmd.conversation_id,
                        cmd.turn_id,
                        "FAILED",
                        reason=type(exc).__name__,
                    )
                except Exception:
                    pass
            journal.state(cmd, "FAILED", str(exc))
            raise
        finally:
            self._agent_trace_context = previous_context
            if not terminal:
                row = journal.turn_record(cmd.turn_id) or {}
                current = str(row.get("state") or "")
                if current not in {
                    "WAITING_APPROVAL",
                    "COMPLETED",
                    "FAILED",
                    "BLOCKED",
                    "CANCELLED",
                }:
                    if journal.run_coordinator is not None:
                        try:
                            journal.run_coordinator.transition(
                                cmd.conversation_id,
                                cmd.turn_id,
                                "PAUSED",
                                reason="interrupted",
                            )
                        except Exception:
                            pass
                    journal.state(cmd, "INTERRUPTED")

    def _run_turn_core(self, cmd: TurnCommand) -> Iterator[TurnEvent]:
        if cmd.attachments:
            self._attachment_paths_by_turn[cmd.turn_id] = tuple(sorted(cmd.attachments))

        turn_started_at = time.time()
        start_ev = TurnStarted(turn_id=cmd.turn_id, conversation_id=cmd.conversation_id, prompt=cmd.prompt)
        self._emit("TurnStarted", {"turn_id": cmd.turn_id})
        yield start_ev

        # Check steering queue items
        if self.registry.queue_service:
            try:
                steering_items = self.registry.queue_service.repo.pending(cmd.conversation_id, kind="STEERING")
                for st in steering_items:
                    self.registry.queue_service.repo.deliver(st.id)
                    cmd.prompt += f"\n\n[STEERING PRIORITY INPUT]: {st.content}"
            except Exception:
                pass

        workspace_id = self.workspace_id

        try:
            self.session_state.current_prompt = cmd.prompt

            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled before processing")
                return

            # 1. Semantic Filter
            semantic_started_at = time.perf_counter()
            task, plan, filter_res, sf_client, ctx_profile, agent_addressed = self._run_semantic_filter(cmd)
            self._record_latency(
                cmd.turn_id,
                "semantic",
                (time.perf_counter() - semantic_started_at) * 1000,
                elapsed_ms=(time.time() - turn_started_at) * 1000,
                detail={"source": str(getattr(filter_res, "source", ""))},
            )
            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled after semantic filter")
                return
            self._emit("FilterCompleted", {"filter_res": filter_res})
            yield FilterCompleted(filter_res=filter_res)

            # 2. Execution Profile Resolution
            exe_profile_name, exe_profile, routing_decision, block_reason = self._resolve_execution_profile(cmd, task)
            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled during profile resolution")
                return
            if block_reason or not exe_profile:
                self._emit("TurnBlocked", {"reason": block_reason})
                yield TurnBlocked(reason=block_reason or "Blocked")
                return

            self._emit("ModelSelected", {"profile_name": exe_profile_name, "model": exe_profile.model})
            yield ModelSelected(profile_name=exe_profile_name, model=exe_profile.model)

            budget = PromptBudget(
                window_size=exe_profile.context_window,
                reserved_output=exe_profile.max_output_tokens,
                enforce_limits=_reverse_proxy_identity(exe_profile) is None,
            )

            # 3. Context Engine & Retrieval
            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled before context building")
                return
            context_started_at = time.perf_counter()
            context_map_str, explicit_str, agents_str, skills_str, context_blocks, explicit_items, build_stats, needs_project_context = self._build_context(
                cmd, task, plan, exe_profile, sf_client
            )
            self._record_latency(
                cmd.turn_id,
                "context_retrieval",
                (time.perf_counter() - context_started_at) * 1000,
                elapsed_ms=(time.time() - turn_started_at) * 1000,
                detail={"selected": len(context_blocks), "explicit": len(explicit_items)},
            )
            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled after context building")
                return
            if build_stats:
                self._emit("ContextBuildCompleted", build_stats)
                yield ContextBuildCompleted(
                    index_generation=int(build_stats.get("generation", 0)),
                    index_state=str(build_stats.get("state", "")),
                    selected_count=int(build_stats.get("selected", 0)),
                    rejected_count=int(build_stats.get("rejected", 0)),
                    total_tokens=int(build_stats.get("tokens", 0)),
                    coverage=float(build_stats.get("coverage", 1.0)),
                    degraded=bool(build_stats.get("degraded", False)),
                    duration_ms=int(build_stats.get("duration_ms", 0)),
                    index_scanned=int(build_stats.get("scanned", 0)),
                    index_updated=int(build_stats.get("updated", 0)),
                    index_deleted=int(build_stats.get("deleted", 0)),
                    freshness=str(build_stats.get("freshness", "")),
                    partial_reason=str(build_stats.get("partial_reason", "")),
                    schema_version=str(build_stats.get("schema_version", "")),
                )
            yield ContextResolved(resolved_count=len(context_blocks) + len(explicit_items))

            llm_first_proxy = _reverse_proxy_identity(exe_profile) is not None
            contract_planning = str(getattr(cmd.security_context, "principal_type", "")).upper() == "CONTRACT_PLANNER"
            execution_slice = None
            architect_handoff = None
            if llm_first_proxy or contract_planning or getattr(self.config, "workspace_file_tools_only", False) or getattr(self.config, "economy_mode", False):
                trace_event(
                    logger,
                    "architect.skipped",
                    turn_id=cmd.turn_id,
                    reason="contract_decomposition" if contract_planning else "llm_first_reverse_proxy_loop",
                )
            else:
                execution_slice = build_execution_slice(cmd, task, plan)
                if execution_slice is None:
                    architect_handoff = self._maybe_architect_handoff(
                        cmd,
                        task,
                        context_map_str,
                        explicit_str,
                    )
                    if architect_handoff is not None:
                        context_map_str = (
                            f"{architect_handoff.render()}\n\n{context_map_str}"
                        ).strip()
                else:
                    trace_event(
                        logger,
                        "architect.skipped",
                        turn_id=cmd.turn_id,
                        reason="discovery_first_execution_slice",
                        slice_reason=execution_slice.reason,
                    )

            # 4. System Prompt and Budgeting
            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled before prompt budgeting")
                return

            client_factory = getattr(self, "provider_client_factory", None)
            exe_client = self.execution_client or (
                client_factory(exe_profile)
                if client_factory is not None
                else LLMClient(exe_profile)
            )
            edit_context = infer_edit_strategy_context(
                workspace_id=workspace_id,
                provider=str(getattr(exe_profile, "backend", "") or ""),
                model=str(getattr(exe_profile, "model", "") or ""),
                task=task,
                explicit_files=cmd.explicit_files,
                root_path=self.root_path,
            )
            edit_decision = self.edit_strategy_selector.select(
                model_capabilities=getattr(exe_client, "capabilities", None),
                task=task,
                prompt="" if llm_first_proxy else cmd.prompt,
                explicit_files=cmd.explicit_files,
                root_path=self.root_path,
                history=self.edit_strategy_tracker.snapshot(edit_context),
                architect_used=architect_handoff is not None,
                architect_files=(
                    architect_handoff.files if architect_handoff is not None else ()
                ),
            )
            self.session_state.edit_strategy = edit_decision.strategy
            self.session_state.edit_strategy_reason = "; ".join(edit_decision.reasons)
            self.session_state.edit_strategy_context = edit_context
            trace_event(
                logger,
                "edit_strategy.selected",
                turn_id=cmd.turn_id,
                strategy=edit_decision.strategy,
                scores=dict(edit_decision.scores),
                reasons=list(edit_decision.reasons),
                feedback_context={
                    "provider": edit_context.provider,
                    "model": edit_context.model,
                    "language": edit_context.language,
                    "project_type": edit_context.project_type,
                },
            )
            browser_authorities = [] if contract_planning else self._browser_authorities_for_turn(
                cmd, exe_client, exe_profile
            )
            planned_authorities = list(plan.enabled_tools)
            for authority in browser_authorities:
                if authority not in planned_authorities:
                    planned_authorities.append(authority)
            exposed_tools = self.surface_selector.select_tools(
                plan,
                model_capabilities=getattr(exe_client, "capabilities", None),
            )
            if browser_authorities:
                exposed_tools = ["kitt_runtime"]
            if getattr(self.config, "workspace_file_tools_only", False):
                planned_authorities = list(plan.enabled_tools)
                exposed_tools = ["kitt_runtime"] if planned_authorities else []
            if contract_planning:
                planned_authorities = []
                exposed_tools = []
            security_context = self._security_context_for_turn(cmd, planned_authorities)
            prompt_plan = replace(plan, enabled_tools=planned_authorities)

            prompt_build_started_at = time.perf_counter()
            prompt_built = False
            try:
                sys_prompt, base_sys, allocated, request = self._build_system_prompt(
                    cmd, task, prompt_plan, exe_profile, context_map_str, explicit_str, agents_str,
                    skills_str, agent_addressed, workspace_id, budget, exposed_tools=exposed_tools,
                    execution_slice=execution_slice,
                )
                prompt_built = True
            finally:
                self._record_latency(
                    cmd.turn_id,
                    "prompt_build",
                    (time.perf_counter() - prompt_build_started_at) * 1000,
                    elapsed_ms=(time.time() - turn_started_at) * 1000,
                    detail={"status": "ok" if prompt_built else "failed"},
                )
            self._emit("BudgetApplied", {"allocated": allocated})
            yield BudgetApplied(
                total_input_tokens=allocated["total_input_tokens"],
                reserved_output_tokens=allocated["reserved_output_tokens"],
                window_size=budget.window_size
            )

            if cmd.dry_run:
                yield TurnCompleted(response="[Dry Run Completed]", edit_result=None)
                return

            # 5. Tool execution loop
            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled before tool loop")
                return
            full_response = ""
            execution_messages = []
            agent_route = (
                "agent-loop"
                if llm_first_proxy
                else self._agent_route_for_task(task, cmd.mode, cmd.prompt)
            )
            if getattr(self.config, "workspace_file_tools_only", False):
                from kitt.core.completion_guard import requires_workspace_mutation
                # Do not route restricted native file turns through the
                # browser-only agent-contract completion bypass.
                agent_route = "code-generation" if requires_workspace_mutation(self, cmd) else "chat"
            request = replace(request, agent_route=agent_route)
            for ev, resp, msgs in self._execute_tool_loop(
                cmd, request, exe_profile, exe_client, workspace_id, security_context,
            ):
                if cmd.turn_id in self.cancelled_turns:
                    self.cancelled_turns.discard(cmd.turn_id)
                    yield TurnCancelled(reason="Turn cancelled during tool loop")
                    return
                if ev is not None:
                    yield ev
                if resp is not None:
                    full_response = resp
                if msgs is not None:
                    execution_messages = msgs

            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                yield TurnCancelled(reason="Turn cancelled after tool loop")
                return

            if not full_response and not execution_messages:
                return

            # 6. Finalize turn (edits, metrics, compaction, goals, completion)
            for ev in self._finalize_turn(
                cmd, full_response, execution_messages, request, exe_profile,
                ctx_profile, allocated, base_sys, context_map_str, explicit_str,
                workspace_id, turn_started_at, security_context
            ):
                if cmd.turn_id in self.cancelled_turns:
                    self.cancelled_turns.discard(cmd.turn_id)
                    yield TurnCancelled(reason="Turn cancelled during finalize")
                    return
                yield ev

        except TransportCancelled:
            # The transport is explicitly cancelled by the operator/turn guard.
            # This is not a provider crash and must not emit a traceback or
            # leave the turn in FAILED state when the user pressed Cancel.
            self.cancelled_turns.discard(cmd.turn_id)
            debug_event(
                logger, "turn.cancelled", turn_id=cmd.turn_id,
                conversation_id=cmd.conversation_id, reason="transport_cancelled",
            )
            yield TurnCancelled(reason="Provider request cancelled")
        except ExecutionBudgetExceeded as e:
            yield TurnBlocked(reason=(
                f"Execution budget checkpoint: {e}. "
                "Host work already completed is preserved; continue the pending "
                "contract item in a new authorized turn within the Goal budget."
            ))
        except KittMemoryUnavailable as e:
            yield TurnFailed(error=f"Memory service unavailable: {e}", turn_id=cmd.turn_id,
                             conversation_id=cmd.conversation_id, recoverable=True, recovery_action="retry")
        except ProviderRecoverableError as e:
            trace_event(
                logger,
                "turn.recoverable_failure",
                turn_id=cmd.turn_id,
                conversation_id=cmd.conversation_id,
                error_code=getattr(e, "code", "provider_recoverable_error"),
                recovery_action=getattr(e, "recovery_action", "continue"),
            )
            yield TurnFailed(
                error=str(e),
                turn_id=cmd.turn_id,
                conversation_id=cmd.conversation_id,
                recoverable=True,
                recovery_action=getattr(e, "recovery_action", "continue"),
            )
        except Exception as e:
            debug_event(
                logger, "turn.failure", turn_id=cmd.turn_id,
                conversation_id=cmd.conversation_id, error_type=type(e).__name__,
            )
            logger.exception(
                "Uncaught turn failure turn=%s conversation=%s",
                cmd.turn_id, cmd.conversation_id,
            )
            yield TurnFailed(
                error=str(e) or f"{type(e).__name__} (see agent log for traceback)",
                turn_id=cmd.turn_id,
                conversation_id=cmd.conversation_id,
            )
        finally:
            self._attachment_paths_by_turn.pop(cmd.turn_id, None)
            self._attachment_wire_sent.discard(cmd.turn_id)

    def continue_turn(self, turn_id: str, grant: Any) -> Iterator[TurnEvent]:
        """Resume an approval through the same native lifecycle observer."""
        journal = getattr(self, "turn_journal", None)
        if journal is None:
            yield from self._continue_turn_core(turn_id, grant)
            return

        row = journal.turn_record(turn_id) or {}
        conversation_id = str(
            row.get("conversation_id")
            or getattr(grant, "conversation_id", "")
            or ""
        )
        cmd = TurnCommand(
            conversation_id=conversation_id,
            prompt="",
            turn_id=turn_id,
        )
        previous_context = getattr(self, "_agent_trace_context", None)
        self._agent_trace_context = (cmd.turn_id, cmd.conversation_id)
        if journal.run_coordinator is not None and cmd.conversation_id:
            journal.run_coordinator.transition(
                cmd.conversation_id,
                cmd.turn_id,
                "RUNNING",
                reason="approval-resume",
            )
        budget = getattr(self, "execution_budgets", {}).get(turn_id)
        if budget is not None:
            budget.resume()
        journal.state(cmd, "EXECUTING")
        try:
            for event in self._continue_turn_core(turn_id, grant):
                journal.observe(cmd, event)
                yield event
        finally:
            self._agent_trace_context = previous_context

    def _continue_turn_core(
        self,
        turn_id: str,
        grant: Any,
        *,
        inline: bool = False,
    ) -> Iterator[TurnEvent]:
        if grant is None:
            yield TurnFailed(error="No valid approval grant provided; tool requires explicit user confirmation (ASK policy).")
            return

        # 1. First, check memory cache, but prefer DB if history service exists
        pa: Optional[PendingAction] = self.pending_actions.get(turn_id)
        hist_svc = getattr(self, "history_service", None)
        grant_ws = getattr(grant, "workspace_id", "local")
        if hist_svc:
            db_pa = hist_svc.repo.get_valid_pending_action(f"pa_{turn_id}", grant_ws)
            if db_pa:
                pa = db_pa

        if not pa or pa.state != "pending":
            if pa and hist_svc:
                hist_svc.repo.cancel_pending_action(pa.id)
            self.pending_actions.pop(turn_id, None)
            yield TurnFailed(error="No valid pending action; tool requires explicit user confirmation (ASK policy).")
            return

        if grant is None or grant.approval_id != pa.approval_request_id:
            yield TurnFailed(
                error=(
                    "Approval grant does not match the pending request; "
                    "tool requires explicit user confirmation (ASK policy)."
                )
            )
            return
        if (grant.turn_id != pa.turn_id or grant.conversation_id != pa.conversation_id
                or grant.workspace_id != pa.workspace_id or grant.action_hash != pa.action_hash
                or time.time() > grant.expires_at
                or self.registry.approval_manager.is_nonce_used(grant.nonce)):
            yield TurnFailed(error="Tool requires explicit user confirmation (ASK policy); grant is invalid.")
            return
        if self._args_digest(pa.normalized_args) != pa.source_response_sha256:
            yield TurnFailed(error="Pending action source integrity check failed.")
            return

        # Cancellation is an execution boundary. Do not perform filesystem
        # preflight or inspect current policy/authority after the user has
        # cancelled the waiting turn.
        if self._cancel_requested(turn_id):
            yield TurnCancelled(reason="Turn cancelled before approved action execution")
            return

        from kitt.security.mutation_preconditions import validate_preconditions
        valid, prec_error = validate_preconditions(self.root_path, pa.get_preconditions())
        if not valid:
            yield TurnFailed(error=prec_error or "Approval precondition verification failed.")
            return

        # Execute exactly the approved action by delegating to registry.
        # Acquire the cancellation barrier BEFORE consuming the pending action,
        # otherwise cancellation can make a valid approval disappear without
        # ever executing it.
        if not pa.security_context:
            yield TurnFailed(
                error=(
                    "Pending action has no persisted security context; "
                    "refusing fail-open resume."
                )
            )
            return
        sec_ctx = ExecutionSecurityContext.from_dict(pa.security_context)
        sec_ctx.assert_scope(pa.workspace_id, pa.conversation_id)
        try:
            from kitt.security.authority_snapshot import validate_authority_snapshot

            sandbox = getattr(
                getattr(self.registry, "process_runner", None),
                "sandbox",
                None,
            )
            validate_authority_snapshot(
                pa.security_context.get("authority_snapshot"),
                sec_ctx,
                policy=self.registry.policy,
                autonomy=self.registry.policy.autonomy,
                approval_manager=self.registry.approval_manager,
                # Only this explicit, action-bound approval resume may accept
                # new allow rules (the modal's "always allow" choice). Leases
                # and all other authority changes retain strict validation.
                allow_added_permissions=True,
                sandbox_profile=str(
                    getattr(sandbox, "default_profile", "workspace-write")
                ),
            )
        except PermissionError as exc:
            if hist_svc:
                hist_svc.repo.cancel_pending_action(pa.id)
            self.pending_actions.pop(turn_id, None)
            self.registry.approval_manager.deny(
                pa.approval_request_id, f"Execution authority changed: {exc}"
            )
            yield TurnFailed(
                error=f"Execution authority changed since approval: {exc}"
            )
            return

        if not self.turn_guard.begin(turn_id):
            yield TurnCancelled(reason="Turn cancelled before approved action execution")
            return

        pending_created_at = getattr(pa, "created_at", None)
        if isinstance(pending_created_at, (int, float)):
            self._record_latency(
                turn_id,
                "approval_wait",
                max(0.0, (time.time() - pending_created_at) * 1000),
                detail={"tool": str(getattr(pa, "tool_name", ""))},
            )

        consume_failed = False
        edit_result = None
        approved_tool_started_at = time.perf_counter()
        try:
            if hist_svc and not hist_svc.repo.consume_pending_action(pa.id):
                consume_failed = True
                res = None
            else:
                res = self.registry.execute_tool(
                    pa.tool_name,
                    pa.normalized_args,
                    turn_id=turn_id,
                    conversation_id=pa.conversation_id,
                    workspace_id=pa.workspace_id,
                    grant=grant,
                    expected_approval_id=pa.approval_request_id,
                    security_context=sec_ctx.with_turn(turn_id),
                )
                if res.success:
                    self.working_set.touch_paths(
                        pa.conversation_id,
                        self._paths_from_tool(pa.tool_name, pa.normalized_args, res),
                        turn_id,
                        weight=2.0,
                        kind=pa.tool_name,
                        content_hash=str(res.metadata.get("content_hash", "")),
                    )
                    if pa.tool_name == "apply_patch":
                        edit_result = res.metadata.get("edit_result")
                        if edit_result:
                            self.session_state.last_changeset = edit_result.changeset
                            self._emit(
                                "EditApplied",
                                {
                                    "applied": edit_result.applied_files,
                                    "created": edit_result.created_files,
                                },
                            )
        finally:
            self.turn_guard.end(turn_id)

        self._record_latency(
            turn_id,
            "tool_execution",
            (time.perf_counter() - approved_tool_started_at) * 1000,
            detail={"tool": pa.tool_name, "approved": True},
        )

        if consume_failed:
            yield TurnFailed(error="Pending action was already consumed or cancelled.")
            return

        if res is not None and res.success:
            from kitt.security.workspace_file_surface import enabled, verify_write
            if enabled(self.config) and pa.tool_name == "write_file":
                from kitt.core.turn_events import ToolCompleted
                try:
                    receipt = {**dict((res.metadata or {}).get("workspace_write") or {}),
                               **verify_write(self.root_path, pa.normalized_args)}
                except (ValueError, OSError) as exc:
                    self.pending_actions.pop(turn_id, None)
                    yield TurnFailed(error=f"Write verification failed: {exc}")
                    return
                self.pending_actions.pop(turn_id, None)
                if hasattr(self.context_engine, "mark_dirty"):
                    self.context_engine.mark_dirty([receipt["path"]])
                if inline:
                    res.metadata = {**(res.metadata or {}), "workspace_write": receipt}
                    res.output = f"Verified workspace write: {receipt['path']} ({receipt['bytes']} bytes)."
                    return res
                yield ToolCompleted(tool_name="write_file", success=True,
                    output="Verified workspace write", call_id=pa.approval_request_id,
                    metadata={"workspace_write": receipt})
                yield TurnCompleted(
                    response=f"Arquivo gravado e verificado: {receipt['path']} ({receipt['bytes']} bytes).",
                    edit_result=None)
                return
            if pa.tool_name == "apply_patch":
                if edit_result:
                    yield EditApplied(
                        applied_files=edit_result.applied_files,
                        created_files=edit_result.created_files,
                    )
                yield TurnCompleted(
                    response="[Patch applied successfully]",
                    edit_result=edit_result,
                )
            else:
                yield TurnCompleted(
                    response=f"[{pa.tool_name} applied successfully]",
                    edit_result=None,
                )
        elif res is not None:
            yield TurnFailed(error=f"Execution failed: {res.error or res.output}")

        self.pending_actions.pop(turn_id, None)

    def _resume_inline_approval(self, cmd, grant):
        """Re-enter execution without starting a new journal or model budget."""
        journal = getattr(self, "turn_journal", None)
        budget = getattr(self, "execution_budgets", {}).get(cmd.turn_id)
        if budget is not None:
            budget.resume()
        if journal is not None:
            if journal.run_coordinator is not None:
                journal.run_coordinator.transition(
                    cmd.conversation_id, cmd.turn_id, "RUNNING", reason="approval-resume",
                )
            journal.state(cmd, "EXECUTING")
        try:
            return (yield from self._continue_turn_core(cmd.turn_id, grant, inline=True))
        finally:
            # Failure paths must not leave a live approval behind.
            pending = self.pending_actions.pop(cmd.turn_id, None)
            if pending is not None:
                if self.history_service is not None:
                    self.history_service.repo.cancel_pending_action(pending.id)
                self.registry.approval_manager.deny(
                    pending.approval_request_id, "Inline approval did not complete",
                )

    def resume_turn(
        self,
        turn_id: str,
        grant: Any = None,
    ) -> Iterator[TurnEvent]:
        """Resume a persisted turn through the canonical TurnProcessor entrypoints."""
        from kitt.core.agent_runtime import resume_turn as resume_durable_turn

        yield from resume_durable_turn(self, turn_id, grant)

    def cancel_turn(
        self,
        turn_id: str,
        reason: str,
        conversation_id: Optional[str] = None,
    ) -> Iterator[TurnEvent]:
        cancellation = getattr(self, "cancellation_registry", None)
        if cancellation is not None:
            cancellation.cancel(turn_id)
        had_inflight = self._mark_cancelled(turn_id)
        # Do not tear down a pending action that already crossed the execution
        # barrier. Its in-flight path owns consumption/cleanup. Waiting
        # approvals (no in-flight operation) are cancelled immediately.
        pa = (
            self.pending_actions.get(turn_id)
            if had_inflight
            else self.pending_actions.pop(turn_id, None)
        )
        if (
            pa
            and not had_inflight
            and self.history_service
            and hasattr(pa, "id")
        ):
            self.history_service.repo.cancel_pending_action(pa.id)
        if pa and not had_inflight:
            manager = getattr(getattr(self, "registry", None), "approval_manager", None)
            if manager is not None:
                manager.deny(pa.approval_request_id, reason)
        owning_conversation = conversation_id or (getattr(pa, "conversation_id", None) if pa else None)
        if owning_conversation and hasattr(self, "child_manager") and self.child_manager:
            try:
                self.child_manager.cancel_for_turn(
                    owning_conversation,
                    turn_id,
                    workspace_id=self.workspace_id,
                )
            except Exception:
                logger.exception("Child cancellation cleanup failed for turn %s", turn_id)
        yield TurnCancelled(reason=reason)
