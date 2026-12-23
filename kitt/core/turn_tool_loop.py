from __future__ import annotations

from kitt.adapters.providers.call_contract import call_contract

import json
import logging
import re
import time

from typing import Iterator, Optional

from kitt.application.evict_payloads import select_economy_tool_receipts
from kitt.domain.ports import ExecutionJournalUnavailable, ToolExecutionJournal
from kitt.domain.context_projection import compaction_reserve, first_divergent_message_index
from kitt.domain.tokens import TokenCounter
from kitt.core.execution_budget import ExecutionBudgetExceeded
from kitt.core.execution_request import ExecutionRequest
from kitt.core.progress_tracker import CROSS_TURN_STALL_REASON
from kitt.adapters.observability.logging import TRACE_LEVEL, summarize_trace_messages, summarize_trace_text, trace_event
from kitt.core.turn_command import TurnCommand, execution_profile_id
from kitt.runtime.output_retention import retain_tool_output
from kitt.core.turn_events import (
    TextDelta,
    ThinkingCompleted,
    ThinkingStarted,
    ToolCallProposed,
    ToolCompleted,
    ToolStarted,
    TurnBlocked,
    TurnFailed,
)
from kitt.core.turn_helpers import (
    _reverse_proxy_identity,
    detect_chat_limit_message,
)
from kitt.application.project_budget import PromptTooLargeError
from kitt.domain.entities import ModelProfile
from kitt.domain.providers import FinalResponse, ShellResponse
from kitt.domain.registry_observation import registry_progress_key
from kitt.domain.shell_facade import (
    SPEC,
    ShellFacadeError,
    format_shell_output,
    is_readonly_shell_script,
    is_validation_process,
    shell_has_pipeline,
    parse_shell_response,
    rescue_shell_read,
    shell_wire_enabled,
)
from kitt.edit_format.strategy import (
    edit_result_was_executed,
    strategy_for_tool_call,
)
from kitt.adapters.providers.attachments import AttachmentError
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.http_security import TransportCancelled
from kitt.domain.providers import ProviderContextOverflowError, ProviderOutputLimitError, ProviderProtocolError, ProviderRecoverableError
from kitt.security.context import ExecutionSecurityContext
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_WRITE
from kitt.security.workspace_scope import WORKSPACE_SCOPE_REQUIRED
from kitt.domain.tool_protocol import extract_tool_reasoning_summary, parse_tool_calls, repair_trailing_frame_comma
from kitt.tools.models import ToolResult
from kitt.tools.safe_python import parse_python_compute_call
from kitt.prompts import host_message


logger = logging.getLogger("kitt.core.turn_processor")


from kitt.core.turn_tool_helpers import (
    _dedup_read_output,
    _dedup_shell_read_output,
    _format_host_tool_result,
    _format_read_tool_output,
    _host_tool_prefix,
    _invalidate_seen_reads,
    _canonical_tool_args,
    _tool_execution_identity,
    _side_effecting_tool_call,
    _runtime_operation_name,
    _registry_version_feedback,
    _registry_command,
    _shell_script_from_args,
    _shell_streams_empty,
    _is_environment_discovery,
    _nonretryable_host_environment_failure,
    _blocked_environment_reason,
    _remember_environment_blocker,
    _tool_failure_error_fingerprint,
    _tool_stall_fingerprint,
    _cross_turn_stalled,
    _stuck_sequence,
    _completion_recovery_exhausted,
    _goal_contract_uses_outer_verification,
    _goal_needs_first_host_action,
    _task_plan_context,
    _browser_trace_call,
    _browser_trace_result,
    _tool_feedback_suffix,
    is_read_only_tool_call,
    rescue_effect_signature,
)


_REGISTRY_CREATION_CHECKPOINT = (
    "\n[KITT REGISTRY CHECKPOINT] Use the requested-version official scaffolder or manifest. "
    "Let the package resolver choose dependencies; run install/build/test and inspect real errors. "
    "Do not enumerate more versions or peer dependency trees."
)
_REGISTRY_CREATION_WINDOW = 16


_TURN_STALL_REASON = (
    "No progress: repeated unchanged host outcomes; "
    "change the approach, validate new evidence or report the blocker"
)


def _pipeline_feedback(script, result: ToolResult, *, mutation_requested: bool = False) -> str:
    if not script or not shell_has_pipeline(script):
        return ""
    if not result.success:
        if (result.metadata or {}).get("returncode") == 141:
            # A short reader such as head can intentionally close the pipe.
            # Never certify an exit 141: another upstream failure may also
            # have occurred. Offer a non-short-circuiting way to read.
            return ("\n[KITT PIPELINE SIGPIPE] A stage exited with 141 (often an early reader such as head). "
                    "Use native match limits or a consuming filter; validate without a pipeline.")
        return ""
    message = ("\n[KITT PIPELINE STATUS] A zero status for a compound script does not "
               "certify a build/test. Run the validator directly.")
    if mutation_requested:
        message += (" Printing transformed source does not edit the file. "
                    "Apply the requested change to its actual path before finishing.")
    return message


class TurnToolLoopMixin:
    """Host-tool execution phase extracted from TurnProcessor."""

    def _execute_tool_loop(
        self,
        cmd: TurnCommand,
        request: ExecutionRequest,
        exe_profile: ModelProfile,
        exe_client: LLMClient,
        workspace_id: str,
        security_context: ExecutionSecurityContext,
        agent_route: Optional[str] = None,
    ) -> Iterator:
        """Run the canonical tool loop with the installed completion policy."""
        if getattr(self, "_completion_guard_installed", False):
            from kitt.core.completion_guard import run_completion_guard

            yield from run_completion_guard(
                self,
                getattr(self, "_completion_guard_registry", self.registry),
                self._execute_tool_loop_core,
                cmd,
                request,
                exe_profile,
                exe_client,
                workspace_id,
                security_context,
                max_retries=getattr(self, "_completion_guard_max_retries", 1),
                agent_route=agent_route,
            )
            return

        yield from self._execute_tool_loop_core(
            cmd,
            request,
            exe_profile,
            exe_client,
            workspace_id,
            security_context,
            agent_route=agent_route,
        )

    def _execute_tool_loop_core(
        self,
        cmd: TurnCommand,
        request: ExecutionRequest,
        exe_profile: ModelProfile,
        exe_client: LLMClient,
        workspace_id: str,
        security_context: ExecutionSecurityContext,
        agent_route: Optional[str] = None,
    ) -> Iterator:
        effective_agent_route = str(request.agent_route or agent_route or "").strip()
        if not effective_agent_route:
            raise ValueError("agent_route is required for execution")
        attachment_paths = getattr(self, "_attachment_paths_by_turn", {}).get(cmd.turn_id, ())
        if attachment_paths and _reverse_proxy_identity(getattr(exe_client, "profile", None)) is None:
            raise AttachmentError(
                "File attachments currently require a kitt-reverse-proxy execution profile"
            )
        execution_messages = list(request.messages)
        from kitt.context_filter.fallback import is_workspace_creation_request
        from kitt.domain.discovery import inspects_metadata, metadata_only_workspace, requests_metadata

        # The actual operator request (not generated goal history) controls
        # this relevance policy. It is independent of read permissions.
        operator_prompt = cmd.operator_prompt if cmd.operator_prompt is not None else cmd.prompt
        creation_requested = is_workspace_creation_request(operator_prompt)
        shell_discovery = (
            shell_wire_enabled(exe_profile)
            and security_context.has_capability(CAP_REPO_READ)
            and security_context.has_capability(CAP_REPO_WRITE)
            and not cmd.dry_run
            and creation_requested
            and not requests_metadata(operator_prompt, cmd.explicit_files)
            and effective_agent_route in {"code-generation", "code-edit"}
        )
        empty_project = (
            shell_discovery and security_context.allows_path(".")
            and metadata_only_workspace(self.root_path)
        )
        if empty_project:
            execution_messages.append({"role": "user", "content": host_message(
                "Workspace has no project entries (only internal state or Git metadata). "
                "Use repo.list for discovery; start scaffolding or writing project files now, not internal reads."
            )})
        # Text cannot register itself as host evidence. Strong references keep
        # object identities valid through projection and this bounded tool loop.
        host_results = []
        consumed_host_count = 0
        last_receipt_attempt = 0
        previous_dispatch_messages = []
        snapshots = getattr(self, "_execution_message_snapshots", None)
        if snapshots is None:
            snapshots = {}
            self._execution_message_snapshots = snapshots
        snapshots[cmd.turn_id] = [dict(message) for message in execution_messages]
        trace_event(
            logger,
            "tool_loop.start",
            turn_id=cmd.turn_id,
            conversation_id=cmd.conversation_id,
            mode=cmd.mode,
            prompt=summarize_trace_text(cmd.prompt),
            route=effective_agent_route,
            workspace_id=workspace_id,
            enabled_tools=request.enabled_tools,
            system_prompt=summarize_trace_text(request.system_prompt),
            messages=summarize_trace_messages(execution_messages),
        )
        full_response = ""
        max_python_calls = max(0, int(self.config.max_python_calls_per_turn))
        python_calls = 0
        tool_calls = 0
        malformed_calls = 0
        frame_repair_used = False
        policy_denials = 0
        denied_calls: set[str] = set()
        blocked_environment_calls: dict[str, str] = {}
        classified_failures: dict[str, tuple[str, str | None]] = {}
        blocked_repeated_failures: set[str] = set()
        model_rounds = 0
        discovery_streak = 0
        discovery_total = 0
        output_limit_recoveries = 0
        context_overflow_retried = False
        edit_repairs_pending: set[str] = set()

        thinking_started_at = time.time()
        thinking_completed = False
        yield ThinkingStarted(), None, None

        completion_recoveries = 0
        from kitt.domain.local_model import is_small_local
        from kitt.core.completion_guard import requires_workspace_mutation

        small_shell = is_small_local(exe_profile) and shell_wire_enabled(exe_profile)
        # The host-owned validation callback or durable goal verifier owns
        # acceptance when installed. For ordinary workspace edits, however,
        # a successful read-only command is not an implementation attempt.
        mutation_requested = small_shell and requires_workspace_mutation(self, cmd)
        require_mutation_attempt = (
            mutation_requested
            and not getattr(self, "_completion_guard_installed", False)
            and effective_agent_route in {"code-generation", "code-edit"}
            and not cmd.dry_run
            and not cmd.approval_grant
            and not cmd.rescue_completed_effects
            and CAP_REPO_WRITE in security_context.capabilities
            and not _goal_contract_uses_outer_verification(
                getattr(self, "task_plans", None), security_context,
                cmd.conversation_id, cmd.turn_id,
            )
        )
        bound_registry_discovery = (
            shell_wire_enabled(exe_profile) and creation_requested
            and requires_workspace_mutation(self, cmd)
            and CAP_REPO_WRITE in security_context.capabilities and not cmd.dry_run
        )
        registry_creation_outcomes: list[str] = []
        registry_redirect_sent = False
        mutation_attempted = False
        force_shell_next = small_shell and getattr(request, "require_shell_action", False)
        shell_attempt = 0
        consecutive_shell_errors = 0
        metadata_redirects = 0
        goal_tool_recoveries = 0
        recent_action_outcomes: list[str] = []
        recent_failure_errors: list[str] = []
        stall_redirect_sent = False
        seen_reads: dict = {}
        seen_shell_reads: dict[tuple[str, ...], tuple[str, int]] = {}
        schema_json = (
            ""
            if shell_wire_enabled(exe_profile)
            else (
                request.serialized_tool_definitions()
                if hasattr(request, "serialized_tool_definitions")
                else json.dumps(list(request.tool_definitions or ()), ensure_ascii=False)
            )
        )
        while True:
            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                return

            try:
                pre_rebudget_sig = [(id(m), len(str(m.get("content") or ""))) for m in execution_messages]
                precomputed = None
                compaction = getattr(self, "compaction_service", None)
                ledger_fn = getattr(self, "_calibrated_token_ledger", None)
                if _reverse_proxy_identity(exe_profile) is None and (ledger_fn is not None or compaction is not None):
                    from kitt.application.project_budget import PromptBudget
                    from kitt.domain.local_model import (
                        effective_context_window as _loop_window,
                        effective_max_output_tokens as _loop_output,
                    )
                    effective_window = _loop_window(exe_profile) or exe_profile.context_window
                    available_input = PromptBudget(effective_window, _loop_output(exe_profile)).max_input_tokens
                    if ledger_fn is not None:
                        current = ledger_fn(exe_profile, cmd.conversation_id).estimate_request(request.system_prompt, execution_messages, schema_json)
                        precomputed = current
                    else:
                        current = TokenCounter.count_tokens(request.system_prompt) + sum(TokenCounter.count_tokens(str(m.get("content") or "")) for m in execution_messages)
                    consumed_results = host_results[:consumed_host_count]
                    high_pressure = current >= int(available_input * 0.80)
                    pressured = current >= int(available_input * 0.65)
                    if getattr(self, "artifact_store", None) is not None and (
                        pressured or consumed_host_count - last_receipt_attempt >= 2
                    ):
                        # Keep the latest failure and any unconsumed result.
                        # Under hard pressure even recent consumed successes
                        # may become recoverable receipts.
                        compact_target = select_economy_tool_receipts(
                            execution_messages,
                            consumed_results,
                            min_tokens=max(32, int(self.config.tool_receipt_min_tokens)),
                            output_budget=0 if pressured else max(512, min(2048, available_input // 8)),
                            keep_recent=0 if high_pressure or (pressured and len(consumed_results) == 1) else 2,
                        )
                    else:
                        compact_target = []
                    if compact_target:
                        last_receipt_attempt = consumed_host_count
                        compacted_n = self._compact_consumed_tool_results(
                            execution_messages,
                            exe_profile,
                            conversation_id=cmd.conversation_id,
                            turn_id=cmd.turn_id,
                            host_results=compact_target,
                            min_tokens=64 if high_pressure else None,
                            max_excerpt_chars=160 if high_pressure else None,
                        )
                        if compacted_n:
                            precomputed = None
                            seen_reads.clear()
                            seen_shell_reads.clear()
                            trace_event(
                                logger,
                                "tool_loop.receipts_compacted",
                                turn_id=cmd.turn_id,
                                count=compacted_n,
                                call=tool_calls,
                            )
                    threshold = max(1, int(effective_window) - compaction_reserve(effective_window))
                    if compaction is not None and (current >= int(threshold * 0.65) or current >= int(available_input * 0.65)):
                        compaction.request_compaction(cmd.conversation_id, keep_recent=self.config.compaction_keep_recent)
                reserve_input = None
                if (_reverse_proxy_identity(exe_profile) is None and ledger_fn is not None
                        and effective_window <= 4096 and request.enabled_tools
                        and not host_results and current >= available_input - 256):
                    reserve_input = available_input - 256
                self._rebudget_execution_messages(
                    execution_messages,
                    request.system_prompt,
                    exe_profile,
                    tool_definitions=request.tool_definitions,
                    tool_definitions_json=schema_json,
                    precomputed_estimate=precomputed,
                    **({"max_input_tokens": reserve_input} if reserve_input is not None else {}),
                    protected_tail=max(2, len(host_results) - consumed_host_count + 1),
                    protect_latest=bool(host_results[consumed_host_count:]),
                    conversation_id=cmd.conversation_id, turn_id=cmd.turn_id,
                )
                if [(id(m), len(str(m.get("content") or ""))) for m in execution_messages] != pre_rebudget_sig:
                    seen_reads.clear()
                    seen_shell_reads.clear()
                plans = getattr(self, "task_plans", None)
                context_envelope = (
                    _task_plan_context(
                        plans,
                        security_context,
                        request.context_envelope,
                        cmd.conversation_id,
                        cmd.turn_id,
                    )
                    if effective_agent_route
                    in {
                        "agent-loop",
                        "code-generation",
                        "code-edit",
                        "validate-diff",
                    }
                    else request.context_envelope
                )
                model_rounds += 1
                require_shell_action = force_shell_next
                force_shell_next = False
                repair_target = None
                dispatch_messages = execution_messages
                dispatch_system = request.system_prompt
                if (require_shell_action and mutation_requested and "kitt_runtime" in request.enabled_tools
                        and not getattr(request, "tiny_repair_used", False)):
                    from kitt.core.tiny_repair import repair_guidance, repair_prompt, select_repair_target

                    repair_target = select_repair_target(
                        self.root_path, cmd, getattr(getattr(self, "session_state", None), "last_task", None), security_context,
                    )
                    guidance = repair_guidance(request.context_envelope)
                    if guidance is None:
                        repair_target = None
                    if repair_target is not None:
                        # One isolated same-model correction within the original turn budget.
                        # The target is host-selected; the model cannot choose a path or hash.
                        request.tiny_repair_used = True
                        diagnostic = str(execution_messages[-1].get("content") or "") if execution_messages else ""
                        dispatch_system, repair_user = repair_prompt(repair_target, cmd.prompt, diagnostic, guidance)
                        dispatch_messages = [{"role": "user", "content": repair_user}]
                        context_envelope = None
                model_round_started_at = time.perf_counter()
                stream_kwargs = {
                    "turn_id": cmd.turn_id,
                    "started_at": thinking_started_at,
                    "session_key": self._provider_session_key(
                        exe_profile,
                        cmd.conversation_id,
                        isolated_turn_id=cmd.turn_id if cmd.no_history else None,
                    ),
                    "route": effective_agent_route,
                    "conversation_id": cmd.conversation_id,
                    "tool_definitions": request.tool_definitions,
                    "loop_action_budget": request.loop_action_budget,
                    "context_envelope": context_envelope,
                    "shell_response_type": (
                        "replace" if repair_target is not None else "shell" if require_shell_action else None
                    ),
                }
                if logger.isEnabledFor(TRACE_LEVEL):
                    divergent_at = first_divergent_message_index(previous_dispatch_messages, execution_messages)
                    previous_dispatch_messages = [dict(message) for message in execution_messages]
                    trace_event(
                        logger,
                        "tool_loop.dispatch_ready",
                        turn_id=cmd.turn_id,
                        route=effective_agent_route,
                        tool_calls=tool_calls,
                        first_divergent_message_index=divergent_at,
                        context_segments=(
                            len(context_envelope.get("segments", ()))
                            if isinstance(context_envelope, dict)
                            and isinstance(context_envelope.get("segments"), list)
                            else 0
                        ),
                    )
            except Exception as exc:
                from kitt.domain.context_projection import ContextBudgetExceeded
                if isinstance(exc, (ContextBudgetExceeded, PromptTooLargeError)):
                    yield TurnFailed(
                        error="The user request and current tool evidence exceed the model context budget. "
                              "Use a larger context window or shorten the request and retry.",
                        turn_id=cmd.turn_id,
                        conversation_id=cmd.conversation_id,
                        recoverable=True,
                        recovery_action="retry",
                    ), None, None
                    return
                logger.exception(
                    "tool loop pre-dispatch failed",
                    extra={
                        "extra_data": {
                            "event": "tool_loop.pre_dispatch_error",
                            "turn_id": cmd.turn_id,
                            "route": effective_agent_route,
                            "error": exc,
                        }
                    },
                )
                raise
            stream_kwargs = call_contract(self._stream_execution_response).filter_kwargs(stream_kwargs)
            try:
                for streamed_response, event in self._stream_execution_response(
                    exe_client,
                    dispatch_messages,
                    dispatch_system,
                    **stream_kwargs,
                ):
                    if cmd.turn_id in self.cancelled_turns:
                        self.cancelled_turns.discard(cmd.turn_id)
                        return
                    full_response = streamed_response
                    if event is not None:
                        if isinstance(event, ThinkingCompleted):
                            thinking_completed = True
                        yield event, None, None
                consumed_host_count = len(host_results)
            except ProviderContextOverflowError as exc:
                if context_overflow_retried or _reverse_proxy_identity(exe_profile) is not None:
                    yield TurnFailed(
                        error=str(exc),
                        turn_id=cmd.turn_id,
                        conversation_id=cmd.conversation_id,
                        recoverable=True,
                        recovery_action="retry",
                    ), None, None
                    return
                context_overflow_retried = True
                consumed_results = select_economy_tool_receipts(
                    execution_messages, host_results[:consumed_host_count],
                    min_tokens=48, output_budget=0, keep_recent=0,
                )
                if consumed_results:
                    self._compact_consumed_tool_results(
                        execution_messages, exe_profile,
                        conversation_id=cmd.conversation_id, turn_id=cmd.turn_id,
                        host_results=consumed_results,
                        min_tokens=48, max_excerpt_chars=120,
                    )
                compaction = getattr(self, "compaction_service", None)
                if compaction is not None:
                    compaction.request_compaction(
                        cmd.conversation_id,
                        keep_recent=max(2, int(self.config.compaction_keep_recent) // 2),
                    )
                from kitt.adapters.providers.backends.base import extract_context_limit_tokens
                from kitt.domain.local_model import effective_max_output_tokens as _overflow_output
                previous = self._calibrated_token_ledger(exe_profile, cmd.conversation_id).estimate_request(
                    request.system_prompt, execution_messages, schema_json
                )
                retry_budget = max(256, int(previous * 0.65))
                reported = extract_context_limit_tokens(str(exc))
                if reported is not None:
                    retry_budget = min(retry_budget, max(256, reported - _overflow_output(exe_profile) - 256))
                try:
                    self._rebudget_execution_messages(execution_messages, request.system_prompt,
                        exe_profile, tool_definitions=request.tool_definitions,
                        tool_definitions_json=schema_json,
                        max_input_tokens=retry_budget,
                        conversation_id=cmd.conversation_id, turn_id=cmd.turn_id)
                except ValueError as projection_error:
                    yield TurnFailed(
                        error=str(projection_error),
                        turn_id=cmd.turn_id,
                        conversation_id=cmd.conversation_id,
                        recoverable=True,
                        recovery_action="retry",
                    ), None, None
                    return
                seen_reads.clear()
                seen_shell_reads.clear()
                full_response = ""
                continue
            except ProviderOutputLimitError as exc:
                output_limit_recoveries += 1
                trace_event(
                    logger,
                    "tool_loop.output_limit_recovery",
                    turn_id=cmd.turn_id,
                    attempt=output_limit_recoveries,
                    partial_chars=len(full_response),
                    error=str(exc),
                )
                if output_limit_recoveries > self.config.max_output_limit_recoveries:
                    yield TurnFailed(error="Provider output limit reached repeatedly."), None, None
                    return
                execution_messages.append({
                    "role": "user",
                    "content": host_message(
                        "[KITT OUTPUT LIMIT RECOVERY]\n"
                        "The previous response exceeded the provider output budget. "
                        "Produce one smaller complete next action from the current evidence. "
                        "Do not assume the incomplete action was executed."
                    ),
                })
                full_response = ""
                thinking_started_at = time.time()
                thinking_completed = False
                continue
            except ProviderRecoverableError as exc:
                if exc.code != "native_tool_call_invalid":
                    raise
                malformed_calls += 1
                if malformed_calls > self.config.max_malformed_tool_recoveries:
                    yield TurnFailed(error=str(exc)), None, None
                    return
                execution_messages.append({
                    "role": "user",
                    "content": host_message("The host tool call is invalid (" + str(exc) + "). Continue from the existing host receipts without repeating completed actions."),
                })
                full_response = ""
                continue
            except ProviderProtocolError as exc:
                # An invalid/failed proxy response can occur before the prompt
                # is sent or after WebChat received it. Preserve host receipts
                # and stop this turn, never replay an ambiguous browser action.
                trace_event(
                    logger,
                    "tool_loop.provider_protocol_checkpoint",
                    turn_id=cmd.turn_id,
                    route=effective_agent_route,
                    tool_calls=tool_calls,
                    reason=str(exc)[:1000],
                )
                yield TurnBlocked(reason=(
                    f"Provider protocol checkpoint: {exc}. "
                    "Previously completed host actions remain recorded. "
                    "Inspect the browser/proxy state before continuing; "
                    "the failed model request was not replayed."
                )), None, None
                return
            except ExecutionBudgetExceeded as exc:
                # The host has already enforced the wallet. Preserve verified
                # tool receipts and ask for a fresh budgeted turn, not a replay
                # or a traceback after potentially successful mutations.
                trace_event(
                    logger,
                    "tool_loop.budget_checkpoint",
                    turn_id=cmd.turn_id,
                    route=effective_agent_route,
                    tool_calls=tool_calls,
                    reason=str(exc),
                )
                yield TurnBlocked(reason=(
                    f"Execution budget checkpoint: {exc}. "
                    "Completed host actions remain recorded; continue the pending "
                    "contract item in a new budgeted turn."
                )), None, None
                return
            except TransportCancelled:
                # Operator cancellation is expected; don't emit an ERROR
                # traceback and duplicate the terminal cancellation event.
                trace_event(
                    logger, "tool_loop.model_dispatch_cancelled",
                    turn_id=cmd.turn_id, route=effective_agent_route,
                )
                raise
            except Exception as exc:
                logger.exception(
                    "tool loop model dispatch failed",
                    extra={
                        "extra_data": {
                            "event": "tool_loop.model_dispatch_error",
                            "turn_id": cmd.turn_id,
                            "route": effective_agent_route,
                            "error": exc,
                        }
                    },
                )
                raise

            shell_calls = None
            shell_action = None
            pending_shell_observation = None
            opaque_response = isinstance(full_response, (FinalResponse, ShellResponse))
            if repair_target is not None and not isinstance(full_response, ShellResponse):
                yield TurnBlocked(reason="The one-time repair did not return a structured replacement. No replacement was applied."), None, None
                return
            if isinstance(full_response, ShellResponse):
                import hashlib
                from kitt.domain.tool_protocol import format_tool_call_bridge

                shell_attempt += 1
                shell_ledger = getattr(self, "event_ledger", None)
                first_line = re.split(r"[\r\n]", str(full_response), maxsplit=1)[0][:512]
                observation = {
                    "attempt_id": f"{cmd.turn_id}:shell:{shell_attempt}",
                    "dialect_version": SPEC.version,
                    "command": "shell script",
                    "command_digest": hashlib.sha256(str(full_response).encode("utf-8", errors="surrogatepass")).hexdigest(),
                }
                try:
                    if repair_target is not None:
                        from kitt.core.tiny_repair import parse_replacement_response

                        shell_action = parse_replacement_response(repair_target, full_response)
                    else:
                        shell_action = parse_shell_response(
                            full_response,
                            reject_placeholders=small_shell and (mutation_requested or require_shell_action),
                        )
                except ShellFacadeError as exc:
                    shell_action = None
                    if repair_target is None and not frame_repair_used and exc.category == "invalid_action":
                        repaired = repair_trailing_frame_comma(str(full_response))
                        if repaired is not None:
                            frame_repair_used = True
                            try:
                                shell_action = parse_shell_response(
                                    repaired,
                                    reject_placeholders=small_shell and (mutation_requested or require_shell_action),
                                )
                                full_response = ShellResponse(repaired)
                                observation["recovery"] = "exact_trailing_comma"
                                trace_event(logger, "tool_loop.frame_repaired", turn_id=cmd.turn_id, route="shell")
                            except ShellFacadeError:
                                pass
                    if shell_action is None and repair_target is None:
                        shell_action = rescue_shell_read(full_response)
                    if shell_action is None:
                        observation["error"] = str(exc)
                        observation["error_category"] = exc.category
                        if shell_ledger is not None:
                            shell_ledger.append_event(cmd.conversation_id, "ShellActionRejected", observation,
                                                      turn_id=cmd.turn_id, source="host.shell-parser")
                        malformed_calls += 1
                        consecutive_shell_errors += 1
                        if consecutive_shell_errors > 1 or malformed_calls > self.config.max_malformed_tool_recoveries:
                            yield TurnFailed(error="Shell action remained invalid after one correction or exhausted the turn correction budget"), None, None
                            return
                        execution_messages.extend([
                            {"role": "assistant", "content": first_line[:256]},
                            {"role": "user", "content": host_message(
                                f"Shell action rejected ({exc.category}): {exc}. "
                                'Return a JSON envelope with type shell or final and a string content.'
                            )},
                        ])
                        full_response = ""
                        continue
                    observation.setdefault("recovery", "fenced_read")
                consecutive_shell_errors = 0
                if isinstance(shell_action, str):
                    full_response = FinalResponse(shell_action)
                else:
                    if (
                        empty_project and shell_action.operation == "process.run"
                        and inspects_metadata(shell_action.arguments["argv"][2])
                        and metadata_only_workspace(self.root_path)
                    ):
                        metadata_redirects += 1
                        observation["error_category"] = "irrelevant_metadata_discovery"
                        if shell_ledger is not None:
                            shell_ledger.append_event(
                                cmd.conversation_id, "ShellActionRejected", observation,
                                turn_id=cmd.turn_id, source="host.shell-parser",
                            )
                        trace_event(logger, "tool_loop.metadata_discovery_redirect", turn_id=cmd.turn_id)
                        if metadata_redirects > 1:
                            yield TurnBlocked(reason=(
                                "No progress: repeated inspection of KITT internal state instead of the requested project."
                            )), None, None
                            return
                        execution_messages.append({"role": "user", "content": host_message(
                            "That internal-state inspection was not run; it is unrelated to project discovery. "
                            "Use repo.list for project entries, then edit or verify the actual project."
                        )})
                        full_response = ""
                        continue
                    bounded_args = dict(shell_action.arguments)
                    if shell_action.operation == "process.run":
                        script = str(bounded_args["argv"][2]).encode("utf-8")
                        bounded_args["argv"] = ["sh", "-c", "<redacted>"]
                        bounded_args["script_bytes"] = len(script)
                        bounded_args["script_sha256"] = hashlib.sha256(script).hexdigest()
                    if repair_target is not None:
                        content = bounded_args.pop("content").encode("utf-8")
                        bounded_args["content_bytes"] = len(content)
                        bounded_args["content_sha256"] = hashlib.sha256(content).hexdigest()
                    observation.update(operation=shell_action.operation, arguments=bounded_args)
                    pending_shell_observation = observation
                    bridge = format_tool_call_bridge("kitt_runtime", {
                        "operation": shell_action.operation, "arguments": shell_action.arguments,
                    }, f"shell_{shell_attempt}")
                    shell_calls = parse_tool_calls(bridge, explicit_only=True)

            trace_event(
                logger,
                "tool_loop.model_response",
                turn_id=cmd.turn_id,
                route=effective_agent_route,
                response=summarize_trace_text(full_response),
                execution_messages=summarize_trace_messages(execution_messages),
            )

            if not thinking_completed:
                thinking_completed = True
                dur_ms = int((time.time() - thinking_started_at) * 1000)
                yield ThinkingCompleted(duration_ms=dur_ms, tokens=0), None, None

            if cmd.turn_id in self.cancelled_turns:
                self.cancelled_turns.discard(cmd.turn_id)
                return

            try:
                python_args = None if opaque_response else parse_python_compute_call(full_response)
            except ValueError as exc:
                malformed_calls += 1
                if malformed_calls > self.config.max_malformed_tool_recoveries:
                    yield TurnFailed(error=f"Invalid python_compute request: {exc}"), None, None
                    return
                execution_messages.extend([
                    {"role": "assistant", "content": full_response},
                    {"role": "user", "content": host_message(f"The python_compute call is invalid ({exc}). Do not use python_compute for this task. Continue with a valid host tool envelope or answer directly.")},
                ])
                continue

            general_call = None
            general_calls = None
            if python_args is None:
                try:
                    general_calls = shell_calls if shell_calls is not None else ([] if opaque_response else parse_tool_calls(full_response, explicit_only=bool(request.tool_definitions) or effective_agent_route == "agent-loop"))
                    general_call = general_calls[0] if general_calls else None
                except (ValueError, TypeError) as exc:
                    repaired_calls = None
                    if not frame_repair_used and not opaque_response and (request.tool_definitions or effective_agent_route == "agent-loop"):
                        repaired = repair_trailing_frame_comma(full_response)
                        if repaired is not None:
                            frame_repair_used = True
                            try:
                                repaired_calls = parse_tool_calls(repaired, explicit_only=True)
                            except (ValueError, TypeError):
                                pass
                            if repaired_calls:
                                full_response = repaired
                                general_calls = repaired_calls
                                general_call = repaired_calls[0]
                                trace_event(logger, "tool_loop.frame_repaired", turn_id=cmd.turn_id, route=effective_agent_route)
                    if not repaired_calls:
                        malformed_calls += 1
                        if malformed_calls > self.config.max_malformed_tool_recoveries:
                            yield TurnFailed(error=f"Invalid tool request: {exc}"), None, None
                            return
                        execution_messages.extend([
                            {"role": "assistant", "content": full_response},
                            {"role": "user", "content": host_message(f"The host tool call is invalid ({exc}). Return one valid complete tool envelope, or answer directly.")},
                        ])
                        continue
                if not opaque_response and general_call is None and not request.tool_definitions and effective_agent_route != "agent-loop":
                    # Fallback 1: check if user asked to edit a specific file and model returned a markdown code block
                    candidate_files = list(cmd.explicit_files) if cmd.explicit_files else []
                    if not candidate_files:
                        candidate_files = re.findall(r'\b([a-zA-Z0-9_\-./\\]+\.(?:html|htm|py|js|ts|jsx|tsx|css|json|md|txt|sh|bash|toml|yaml|yml|rs|go|sql))\b', cmd.prompt)
                    if candidate_files and ("kitt_runtime" in request.enabled_tools and CAP_REPO_WRITE in security_context.capabilities):
                        cb_match = re.search(r'```(?:[a-zA-Z0-9_-]+)?\s*\n([\s\S]*?)```', full_response)
                        if cb_match:
                            content = cb_match.group(1)
                            target_path = candidate_files[0]
                            if "<<<<<<< SEARCH" in content and "=======" in content and ">>>>>>> REPLACE" in content:
                                general_call = ("kitt_runtime", {"operation": "patch.apply", "arguments": {"patch": f"{target_path}\n{content}"}})
                            else:
                                general_call = ("kitt_runtime", {"operation": "repo.write_file", "arguments": {"path": target_path, "content": content}})

                if general_call is None:
                    if effective_agent_route == "agent-loop" and full_response.strip() in ("", "{}"):
                        yield TurnBlocked(reason="Empty model response cannot complete an agent-loop turn."), None, None
                        return
                    # Fallback 2: If user explicitly forced code mode (/code) on a specific file but model gave pure prose, nudge once
                    candidate_files = list(cmd.explicit_files) if cmd.explicit_files else []
                    if not candidate_files:
                        candidate_files = re.findall(r'\b([a-zA-Z0-9_\-./\\]+\.(?:html|htm|py|js|ts|jsx|tsx|css|json|md|txt|sh|bash|toml|yaml|yml|rs|go|sql))\b', cmd.prompt)
                    if not opaque_response and effective_agent_route != "agent-loop" and tool_calls == 0 and malformed_calls == 0 and candidate_files and cmd.mode == "code" and ("kitt_runtime" in request.enabled_tools and CAP_REPO_WRITE in security_context.capabilities):
                        malformed_calls += 1
                        execution_messages.extend([
                            {"role": "assistant", "content": full_response},
                            {"role": "user", "content": host_message(f"You did not call any tools to modify {candidate_files[0]}. Call kitt_runtime with operation repo.write_file or patch.apply and the complete arguments so the host can apply the change.")},
                        ])
                    limit_msg = detect_chat_limit_message(full_response)
                    if limit_msg:
                        yield TurnFailed(error=f"Limite do chat atingido: {limit_msg}"), None, None
                        return
                    plans = getattr(self, "task_plans", None)
                    # A durable Goals item cannot be validated from a model-only
                    # completion claim when the host offers tools but none ran.
                    # WebChat's local sandbox is not the operator's workspace.
                    if _goal_needs_first_host_action(
                        route=effective_agent_route,
                        security_context=security_context,
                        enabled_tools=request.enabled_tools,
                        tool_calls=tool_calls,
                        plans=plans,
                        conversation_id=cmd.conversation_id,
                        turn_id=cmd.turn_id,
                        prompt=cmd.prompt,
                    ):
                        goal_tool_recoveries += 1
                        trace_event(
                            logger, "tool_loop.goal_requires_host_action",
                            turn_id=cmd.turn_id, attempts=goal_tool_recoveries,
                            tool_calls=tool_calls,
                        )
                        if _completion_recovery_exhausted(goal_tool_recoveries, self.config.max_completion_recoveries):
                            yield TurnBlocked(
                                reason="Durable goal step has no host tool evidence after bounded JSON tool requests."
                            ), None, None
                            return
                        is_shell_wire = shell_wire_enabled(exe_profile)
                        example_action = (
                            '{"type":"shell","content":"ls -la"}'
                            if is_shell_wire
                            else '{"action":"use_tool","tool":"kitt_runtime","tool_input":{"operation":"repo.list","arguments":{"path":"."}},"content":null,"reasoning_summary":"Inspect the workspace.","loop":null}'
                        )
                        execution_messages.extend([
                            {"role": "assistant", "content": full_response},
                            {"role": "user", "content": host_message(
                                "[KITT HOST TOOL REQUIRED]\n"
                                "You emitted final_response without calling any host tool. "
                                "ChatGPT Web's own container/tools are not the KITT workspace. "
                                "Do not inspect them or claim kitt_runtime is unavailable "
                                "because it is not in the web UI. "
                                "The KITT host executes "
                                + ("shell actions" if is_shell_wire else "JSON use_tool actions")
                                + ".\nStart by requesting one permitted read-only action, for example:\n"
                                f"{example_action}\n"
                                + (
                                    "Wait for the command output before preparing a final completion report. "
                                    if is_shell_wire
                                    else "Use only a real operation from TOOLS_AVAILABLE and wait for the host's result before preparing a final_response completion report. "
                                )
                                + "Do not fabricate observations, execute code in an unrelated "
                                "sandbox, or repeat the same final report."
                            )},
                        ])
                        continue
                    if effective_agent_route == "agent-loop" and plans is not None:
                        outer_verification = _goal_contract_uses_outer_verification(
                            plans,
                            security_context,
                            cmd.conversation_id,
                            cmd.turn_id,
                        )
                        if not outer_verification:
                            host = plans.host_state(cmd.conversation_id, cmd.turn_id)
                            if not host["completion_ready"]:
                                completion_recoveries += 1
                                if _completion_recovery_exhausted(completion_recoveries, self.config.max_completion_recoveries):
                                    yield TurnBlocked(reason="Host evidence does not satisfy pending tasks or verification"), None, None
                                    return
                                execution_messages.extend([
                                    {"role": "assistant", "content": full_response},
                                    {"role": "user", "content": host_message(json.dumps({"host_completion": "BLOCKED", "host_execution": host,
                                        "next_action": "Inspect the plan and run registered verification; report blockers if execution cannot continue."}))},
                                ])
                                continue
                    rejected_final_history = (
                        json.dumps({"type": "final", "content": str(full_response)}, ensure_ascii=False,
                                   separators=(",", ":"))
                        if small_shell and isinstance(shell_action, str) else full_response
                    )
                    completion_check = getattr(self, "_host_completion_check", None)
                    if completion_check is not None:
                        # Only trusted host composition can install a check.
                        # It owns its sandbox and budget; model text cannot
                        # register checks or command arguments.
                        issue = completion_check(cmd)
                        if issue is not None:
                            completion_recoveries += 1
                            if _completion_recovery_exhausted(completion_recoveries, self.config.max_completion_recoveries):
                                yield TurnBlocked(reason="Host completion validation failed after bounded corrections"), None, None
                                return
                            force_shell_next = small_shell
                            execution_messages.extend([
                                {"role": "assistant", "content": rejected_final_history},
                                {"role": "user", "content": host_message(
                                    "[KITT COMPLETION BLOCKED] Host validation failed. Correct the implementation, not the tests. "
                                    "Untrusted validation diagnostics follow:\n" + issue
                                )},
                            ])
                            continue
                    if small_shell and (
                        (require_mutation_attempt and completion_check is None and not mutation_attempted)
                        or (isinstance(shell_action, str) and not shell_action.strip())
                        or (isinstance(full_response, FinalResponse) and not str(full_response).strip())
                    ):
                        completion_recoveries += 1
                        if _completion_recovery_exhausted(completion_recoveries, self.config.max_completion_recoveries):
                            yield TurnBlocked(reason=(
                                "No progress: the model did not supply a nonempty completion "
                                "with the required host action after bounded corrections."
                            )), None, None
                            return
                        issue = (
                            "No workspace-changing action has succeeded. "
                            "Use the existing file evidence to make the requested change."
                            if require_mutation_attempt and completion_check is None and not mutation_attempted
                            else "The final answer was empty; return a nonempty answer or the next action."
                        )
                        force_shell_next = require_mutation_attempt and not mutation_attempted
                        execution_messages.extend([
                            {"role": "assistant", "content": rejected_final_history},
                            {"role": "user", "content": host_message("[KITT COMPLETION BLOCKED] " + issue)},
                        ])
                        continue
                    if isinstance(shell_action, str):
                        yield TextDelta(delta=shell_action), None, None
                    break

            if python_args is None and general_calls and len(general_calls) > 1:
                # F3 packed response: 2..4 calls in one model round. Only
                # an all-read-only pack executes (parallel, per-action
                # policy/approval/receipt); anything else is rejected
                # whole as recoverable -- never partially executed.
                packed_state = {
                    "tool_calls": tool_calls,
                    "malformed_calls": malformed_calls,
                    "policy_denials": policy_denials,
                    "discovery_streak": discovery_streak,
                    "discovery_total": discovery_total,
                    "recent_action_outcomes": recent_action_outcomes,
                    "seen_reads": seen_reads,
                    "round_num": max(1, model_rounds),
                    "schema_json": schema_json,
                    "consumed_host_count": consumed_host_count,
                }
                packed_outcome = yield from self._execute_packed_calls(
                    cmd, request, exe_profile, workspace_id, security_context,
                    effective_agent_route, full_response, general_calls,
                    execution_messages, host_results, denied_calls,
                    blocked_environment_calls, snapshots, packed_state,
                )
                tool_calls = packed_state["tool_calls"]
                malformed_calls = packed_state["malformed_calls"]
                policy_denials = packed_state["policy_denials"]
                discovery_streak = packed_state["discovery_streak"]
                discovery_total = packed_state["discovery_total"]
                recent_action_outcomes = packed_state["recent_action_outcomes"]
                if not recent_action_outcomes:
                    recent_failure_errors.clear()
                    stall_redirect_sent = False
                if packed_outcome == "return":
                    return
                continue

            enforce_limits = getattr(exe_profile, "enforce_local_limits", True)
            if enforce_limits:
                if tool_calls >= self.config.max_tool_calls_per_turn:
                    if pending_shell_observation is not None and getattr(self, "event_ledger", None) is not None:
                        self.event_ledger.append_event(cmd.conversation_id, "ShellActionMapped", pending_shell_observation,
                                                       turn_id=cmd.turn_id, source="host.shell-parser")
                        pending_shell_observation = None
                    logger.warning(
                        "host tool limit turn=%s calls=%s limit=%s",
                        cmd.turn_id,
                        tool_calls,
                        self.config.max_tool_calls_per_turn,
                    )
                    if effective_agent_route == "agent-loop":
                        yield TurnBlocked(reason=(
                            "Execution budget checkpoint: host tool call limit reached. "
                            "Continue the pending contract item in the next budgeted turn."
                        )), None, None
                    else:
                        yield TurnFailed(error="Host tool call limit exceeded for this turn."), None, None
                    return
            else:
                # Safety ceiling to prevent runaway loop while allowing full chat-driven operations
                if tool_calls >= 1000:
                    if pending_shell_observation is not None and getattr(self, "event_ledger", None) is not None:
                        self.event_ledger.append_event(cmd.conversation_id, "ShellActionMapped", pending_shell_observation,
                                                       turn_id=cmd.turn_id, source="host.shell-parser")
                        pending_shell_observation = None
                    yield TurnFailed(error="Safety ceiling reached (1000 tool calls)."), None, None
                    return
            tool_calls += 1
            tool_name, tool_args = ("python_compute", python_args) if python_args is not None else general_call
            # Once the host denies an exact action, never ask the host to run
            # that same action again in this turn.
            denied_identity = _canonical_tool_args({"name": tool_name, "arguments": tool_args})
            if denied_identity in denied_calls:
                if pending_shell_observation is not None and getattr(self, "event_ledger", None) is not None:
                    self.event_ledger.append_event(cmd.conversation_id, "ShellActionMapped", pending_shell_observation,
                                                   turn_id=cmd.turn_id, source="host.shell-parser")
                    pending_shell_observation = None
                yield TurnBlocked(reason="Host policy already denied this exact tool action."), None, None
                return
            environment_reason = _blocked_environment_reason(
                blocked_environment_calls, tool_name, tool_args, denied_identity,
            )
            if environment_reason is not None:
                if pending_shell_observation is not None and getattr(self, "event_ledger", None) is not None:
                    self.event_ledger.append_event(cmd.conversation_id, "ShellActionMapped", pending_shell_observation,
                                                   turn_id=cmd.turn_id, source="host.shell-parser")
                    pending_shell_observation = None
                yield TurnBlocked(
                    reason="Repeated host operation cannot run in the current sandbox: "
                    + environment_reason
                ), None, None
                return
            if denied_identity in blocked_repeated_failures:
                yield TurnBlocked(reason=(
                    "No progress: the same classified host failure was already observed twice. "
                    "Change the approach or repair the cause before retrying."
                )), None, None
                return
            reasoning_summary = extract_tool_reasoning_summary(full_response)
            if reasoning_summary:
                display_args = dict(tool_args) if isinstance(tool_args, dict) else {}
                display_args["__reasoning_summary"] = reasoning_summary
                yield ToolCallProposed(
                    tool_name=tool_name,
                    args=display_args,
                ), None, None

            operation_args = (
                tool_args.get("arguments", {})
                if tool_name == "kitt_runtime"
                and tool_args.get("operation") == "patch.apply"
                and isinstance(tool_args.get("arguments", {}), dict)
                else tool_args
            )
            logger.debug(
                "host tool turn=%s call=%s tool=%s operation=%s argument_keys=%s",
                cmd.turn_id,
                tool_calls,
                tool_name,
                tool_args.get("operation", "-") if isinstance(tool_args, dict) else "-",
                sorted(operation_args) if isinstance(operation_args, dict) else [],
            )
            browser_trace_call = _browser_trace_call(tool_name, tool_args)
            trace_event(
                logger,
                "tool_loop.tool_call",
                turn_id=cmd.turn_id,
                call=tool_calls,
                tool=tool_name,
                args=browser_trace_call if browser_trace_call is not None else tool_args,
                operation_args=None if browser_trace_call is not None else operation_args,
                route=effective_agent_route,
            )
            is_patch_call = tool_name == "apply_patch" or (
                tool_name == "kitt_runtime" and tool_args.get("operation") == "patch.apply"
            )
            patch_text = str(operation_args.get("patch", "")) if is_patch_call else ""
            if is_patch_call and not self.diff_parser.parse(patch_text):
                malformed_calls += 1
                patch_format = self.diff_parser.format(patch_text)
                failure_strategy = (
                    ("unified_diff" if patch_format == "begin_patch" else patch_format)
                    if patch_format in {"search_replace", "unified_diff", "begin_patch"}
                    else str(getattr(self.session_state, "edit_strategy", "search_replace"))
                )
                if failure_strategy not in {"search_replace", "unified_diff"}:
                    failure_strategy = "search_replace"
                if hasattr(self, "edit_strategy_tracker"):
                    self.edit_strategy_tracker.record(
                        failure_strategy,
                        False,
                        context=getattr(self.session_state, "edit_strategy_context", None),
                        failure_kind="parse_failure",
                        output_tokens=TokenCounter.count_tokens(full_response),
                        latency_ms=(time.perf_counter() - model_round_started_at) * 1000,
                    )
                    edit_repairs_pending.add(failure_strategy)
                    trace_event(
                        logger,
                        "edit_strategy.observed",
                        turn_id=cmd.turn_id,
                        strategy=failure_strategy,
                        success=False,
                        failure_kind="parse_failure",
                    )
                if malformed_calls > self.config.max_malformed_tool_recoveries:
                    yield TurnFailed(error="Invalid apply_patch request: no valid SEARCH/REPLACE or unified-diff blocks."), None, None
                    return
                retry_hint = (
                    "apply_patch rejected before approval: *** Begin Patch supports only "
                    "*** Update File: path, @@ hunks with prefixed context/deletion/addition "
                    "lines, and *** End Patch. A hunk must have an existing-line anchor; "
                    "use repo.write_file for new files."
                    if patch_format == "begin_patch"
                    else (
                        "apply_patch was rejected before approval: arguments.patch must be a valid unified diff "
                        "with ---/+++ file headers and @@ hunks. Existing-file hunks need at least one context "
                        "or deleted line so they remain content-anchored; prefer repo.write_file for new files."
                        if patch_format == "unified_diff"
                        else "apply_patch was rejected before approval: arguments.patch needs a filename plus "
                        "<<<<<<< SEARCH, =======, and >>>>>>> REPLACE. For a new file leave SEARCH empty."
                    )
                )
                execution_messages.extend([
                    {"role": "assistant", "content": full_response},
                    {"role": "user", "content": host_message(retry_hint + " Retry with one complete envelope.")},
                ])
                continue
            if tool_name == "python_compute":
                if python_calls >= max_python_calls:
                    yield TurnFailed(error="python_compute call limit exceeded for this turn."), None, None
                    return
                python_calls += 1
            self._record_latency(
                cmd.turn_id,
                "tool_proposal",
                (time.perf_counter() - model_round_started_at) * 1000,
                detail={"tool": tool_name, "call": tool_calls},
            )
            if cmd.rescue_completed_effects and rescue_effect_signature(tool_name, tool_args) in cmd.rescue_completed_effects:
                yield TurnBlocked(reason=(
                    "Recovery blocked a repeated completed mutation. Inspect its existing receipt instead of replaying it."
                )), None, None
                return
            execution_id, call_id, arguments_digest = _tool_execution_identity(
                cmd.conversation_id,
                cmd.turn_id,
                tool_calls,
                tool_name,
                tool_args,
            )
            if pending_shell_observation is not None:
                pending_shell_observation.update(
                    execution_id=execution_id,
                    arguments_digest=arguments_digest,
                )
                shell_ledger = getattr(self, "event_ledger", None)
                if shell_ledger is not None:
                    shell_ledger.append_event(cmd.conversation_id, "ShellActionMapped", pending_shell_observation,
                                              turn_id=cmd.turn_id, source="host.shell-parser")
                pending_shell_observation = None
            side_effecting = _side_effecting_tool_call(tool_name, tool_args)
            execution_state = None
            ledger: ToolExecutionJournal | None = getattr(self, "event_ledger", None)
            if ledger is not None:
                try:
                    execution_state = ledger.reserve_tool_execution(
                        cmd.conversation_id,
                        cmd.turn_id,
                        execution_id=execution_id,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        arguments_digest=arguments_digest,
                        side_effecting=side_effecting,
                    )
                except ExecutionJournalUnavailable as exc:
                    # Do not execute an unjournaled mutation or restart the
                    # same action without an authoritative execution receipt.
                    logger.warning(
                        "tool execution journal unavailable turn=%s tool=%s (%s)",
                        cmd.turn_id, tool_name, type(exc).__name__,
                    )
                    yield TurnBlocked(
                        reason=(
                            "Host execution journal is unavailable "
                            "No tool action ran. "
                            "Check ownership, free space and SQLite locks under "
                            "the workspace .kitt state before retrying."
                        )
                    ), None, None
                    return
            yield ToolStarted(tool_name=tool_name, args=tool_args, call_id=call_id), None, None
            tool_started_at = time.perf_counter()
            attempt_id = (
                str(execution_state.get("attempt_id") or "")
                if execution_state is not None
                else ""
            )
            replayed_execution = bool(
                execution_state is not None
                and execution_state.get("state") == "COMPLETED"
            )
            if replayed_execution:
                payload = dict(execution_state["event"].payload)
                tool_result = ToolResult(
                    success=bool(payload.get("success")),
                    output=str(payload.get("output") or ""),
                    error=payload.get("error"),
                    metadata={
                        **dict(payload.get("metadata") or {}),
                        "replayed_execution": True,
                        "execution_id": execution_id,
                        "operation_id": execution_id,
                        "attempt_id": attempt_id,
                    },
                )
            elif (
                execution_state is not None
                and execution_state.get("state") == "RESERVED"
                and not execution_state.get("fresh")
                and side_effecting
            ):
                yield TurnBlocked(
                    reason=f"Unresolved prior execution receipt: {execution_id}"
                ), None, None
                return
            else:
                if not self.turn_guard.begin(cmd.turn_id):
                    return
                try:
                    tool_result = self.registry.execute_tool(
                        tool_name,
                        tool_args,
                        turn_id=cmd.turn_id,
                        conversation_id=cmd.conversation_id,
                        workspace_id=workspace_id,
                        enabled_tools=request.enabled_tools,
                        security_context=security_context,
                    )
                finally:
                    self.turn_guard.end(cmd.turn_id)
            self._record_latency(
                cmd.turn_id,
                "tool_preflight" if tool_result.requires_approval else "tool_execution",
                (time.perf_counter() - tool_started_at) * 1000,
                detail={"tool": tool_name, "requires_approval": bool(tool_result.requires_approval)},
            )
            tool_duration_ms = (time.perf_counter() - tool_started_at) * 1000
            if (
                ledger is not None
                and not replayed_execution
                and not tool_result.requires_approval
            ):
                try:
                    receipt = ledger.complete_tool_execution(
                        cmd.conversation_id,
                        cmd.turn_id,
                        execution_id=execution_id,
                        attempt_id=attempt_id,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        arguments_digest=arguments_digest,
                        success=bool(tool_result.success),
                        output=str(tool_result.output or ""),
                        error=tool_result.error,
                        metadata=dict(tool_result.metadata or {}),
                    )
                except ExecutionJournalUnavailable:
                    logger.warning("tool execution receipt unavailable turn=%s tool=%s", cmd.turn_id, tool_name)
                    yield TurnBlocked(reason=(
                        "Host action finished, but its execution receipt could not be persisted. "
                        "Inspect the reserved execution before retrying; the action was not replayed."
                    )), None, None
                    return
                tool_result.metadata = {
                    **dict(tool_result.metadata or {}),
                    "execution_id": execution_id,
                    "operation_id": execution_id,
                    "attempt_id": attempt_id,
                    "execution_event_id": receipt.id,
                }
            plans = getattr(self, "task_plans", None)
            if (
                plans is not None and not (tool_result.metadata or {}).get("external_file")
                and effective_agent_route in {"agent-loop", "code-generation", "code-edit", "validate-diff"}
            ):
                from kitt.core.agent_runtime import _is_mutating
                operation = str(tool_args.get("operation", tool_name))
                plans.observe_tool(cmd.conversation_id, cmd.turn_id, execution_id,
                    tool_name, tool_args, tool_result, _is_mutating(tool_name, tool_args),
                    operation in {"repo.read", "repo.list", "repo.search", "repo.inspect_symbol", "repo.read_symbol",
                                  "read_file", "list_files", "search", "repository_map"})
            logger.debug(
                "host result turn=%s call=%s tool=%s success=%s approval=%s error=%r",
                cmd.turn_id,
                tool_calls,
                tool_name,
                tool_result.success,
                tool_result.requires_approval,
                None if browser_trace_call is not None else tool_result.error,
            )
            browser_trace_result = (
                _browser_trace_result(
                    browser_trace_call,
                    success=bool(tool_result.success),
                    output=tool_result.output,
                    error=tool_result.error,
                    duration_ms=tool_duration_ms,
                )
                if browser_trace_call is not None
                else None
            )
            trace_event(
                logger,
                "tool_loop.tool_result",
                turn_id=cmd.turn_id,
                call=tool_calls,
                tool=tool_name,
                success=tool_result.success,
                requires_approval=tool_result.requires_approval,
                output=None if browser_trace_result is not None else tool_result.output,
                error=None if browser_trace_result is not None else tool_result.error,
                metadata=browser_trace_result if browser_trace_result is not None else tool_result.metadata,
            )
            emit_stall_redirect = False
            emit_read_redirect = False
            registry_checkpoint = False
            if bound_registry_discovery and not tool_result.requires_approval:
                registry_command = _registry_command(tool_name, tool_args)
                if registry_command and registry_progress_key(registry_command[1]):
                    registry_checkpoint = tool_result.success
                elif not _is_environment_discovery(_runtime_operation_name(tool_name, tool_args), tool_args):
                    registry_creation_outcomes.clear()
                    registry_redirect_sent = False
            stall_reason = ""
            if (
                (shell_action is not None
                 or effective_agent_route in {"agent-loop", "code-generation", "code-edit", "validate-diff"})
                and not tool_result.requires_approval
            ):
                fingerprint = _tool_stall_fingerprint(
                    tool_name, tool_args, success=bool(tool_result.success),
                    output=tool_result.output, error=tool_result.error,
                )
                if (registry_checkpoint and fingerprint
                        and not (tool_result.metadata or {}).get("replayed_execution")):
                    # Repeated batches can be interleaved with novel metadata
                    # and bypass the generic four-outcome loop detector.
                    repeated = fingerprint in registry_creation_outcomes
                    registry_creation_outcomes.append(fingerprint)
                    registry_creation_outcomes = registry_creation_outcomes[-_REGISTRY_CREATION_WINDOW:]
                    if (
                        repeated and len(registry_creation_outcomes) >= 6
                        and len(registry_creation_outcomes) - len(set(registry_creation_outcomes)) >= 2
                    ):
                        stall_reason = (
                            "No progress: repeated registry metadata without a project action. "
                            "Use the requested-version scaffolder or manifest and package resolver; "
                            "inspect actual install/build/test errors rather than listing more versions."
                        )
                if _cross_turn_stalled(cmd, tool_name, tool_args, arguments_digest, tool_result, fingerprint):
                    stall_reason = CROSS_TURN_STALL_REASON
                    cmd.rescue_stalled_call_id = call_id
                if fingerprint is None:
                    recent_action_outcomes.clear()
                    recent_failure_errors.clear()
                    classified_failures.clear()
                    blocked_repeated_failures.clear()
                    stall_redirect_sent = False
                else:
                    recent_action_outcomes.append(fingerprint)
                    recent_action_outcomes = recent_action_outcomes[-4:]
                    env_nonretryable = (
                        not tool_result.success
                        and _nonretryable_host_environment_failure(tool_name, tool_args, tool_result.error)
                    )
                    if not tool_result.success and not env_nonretryable:
                        err_fp = _tool_failure_error_fingerprint(
                            tool_name, tool_args, error=tool_result.error, output=tool_result.output,
                        )
                        metadata = tool_result.metadata or {}
                        failure_kind = metadata.get("failure_kind") or (
                            "COMPILER_DIAGNOSTIC" if metadata.get("compiler_diagnostics") else None
                        )
                        if isinstance(failure_kind, str) and failure_kind and err_fp:
                            classified = (failure_kind, err_fp)
                            if classified_failures.get(denied_identity) == classified:
                                blocked_repeated_failures.add(denied_identity)
                            classified_failures[denied_identity] = classified
                        if err_fp is not None:
                            recent_failure_errors.append(err_fp)
                            recent_failure_errors = recent_failure_errors[-4:]
                        else:
                            recent_failure_errors.clear()
                    elif tool_result.success:
                        recent_failure_errors.clear()
                    if not stall_reason and (
                        _stuck_sequence(recent_action_outcomes) or _stuck_sequence(recent_failure_errors)
                    ):
                        stall_reason = _TURN_STALL_REASON
                    if tool_result.success and recent_action_outcomes.count(fingerprint) >= 2:
                        # Give small models a concrete next action before the
                        # third identical observation trips the stall guard.
                        emit_read_redirect = True
                    if (
                        not tool_result.success
                        and not stall_redirect_sent
                        and not env_nonretryable
                        and (
                            (len(recent_action_outcomes) >= 2 and recent_action_outcomes[-1] == recent_action_outcomes[-2])
                            or (len(recent_failure_errors) >= 2 and recent_failure_errors[-1] == recent_failure_errors[-2])
                        )
                    ):
                        stall_redirect_sent = True
                        emit_stall_redirect = True
                cadence = max(1, (request.loop_action_budget + 1) // 2)
                if (
                    effective_agent_route == "agent-loop"
                    and plans is not None
                    and tool_calls % cadence == 0
                    and plans.ledger is not None
                ):
                    host = plans.host_state(cmd.conversation_id, cmd.turn_id)
                    plans.ledger.append_event(cmd.conversation_id, "AgentLoopCheckpoint", {
                        "tool_call_count": host["tool_call_count"], "completion_ready": host["completion_ready"],
                        "mutation_count": host["mutation_count"], "verified_mutation_count": host["verified_mutation_count"],
                    }, turn_id=cmd.turn_id, source="host-execution", event_id=f"loop-checkpoint:{execution_id}")
            if require_mutation_attempt and tool_result.success and not tool_result.requires_approval:
                from kitt.domain.tool_effects import is_file_mutation

                script = _shell_script_from_args(tool_args)
                if is_file_mutation(tool_name, tool_args) or (
                    script is not None
                    and not is_readonly_shell_script(script, for_progress=True)
                    and not is_validation_process(["sh", "-c", script])
                ):
                    # This is only the absence-of-action guard, not proof
                    # that an opaque process achieved the requested change.
                    mutation_attempted = True

            observed_strategy = strategy_for_tool_call(tool_name, tool_args)
            if (
                observed_strategy is not None
                and edit_result_was_executed(tool_result)
                and hasattr(self, "edit_strategy_tracker")
            ):
                metadata = dict(tool_result.metadata or {})
                error_text = str(tool_result.error or "")
                post_edit_gate = metadata.get("post_edit_gate")
                validation_failed = (
                    isinstance(post_edit_gate, dict)
                    and post_edit_gate.get("ok") is False
                )
                failure_kind = ""
                if not tool_result.success:
                    failure_kind = (
                        "validation_failure" if validation_failed else "apply_failure"
                    )
                rolled_back = bool(
                    metadata.get("post_edit_rolled_back")
                    or metadata.get("post_edit_rollback_failed")
                    or "rolled back" in error_text.casefold()
                    or "reverted" in error_text.casefold()
                )
                changed_paths = metadata.get("changed_paths")
                if not isinstance(changed_paths, list):
                    changed_paths = self._paths_from_tool(
                        tool_name, tool_args, tool_result
                    )
                repair_required = bool(
                    tool_result.success and observed_strategy in edit_repairs_pending
                )
                self.edit_strategy_tracker.record(
                    observed_strategy,
                    bool(tool_result.success),
                    context=getattr(self.session_state, "edit_strategy_context", None),
                    failure_kind=failure_kind,
                    repair_required=repair_required,
                    rollback=rolled_back,
                    files_changed=len(changed_paths),
                    output_tokens=TokenCounter.count_tokens(
                        str(tool_result.output or tool_result.error or "")
                    ),
                    latency_ms=(time.perf_counter() - tool_started_at) * 1000,
                )
                if tool_result.success:
                    edit_repairs_pending.discard(observed_strategy)
                else:
                    edit_repairs_pending.add(observed_strategy)
                trace_event(
                    logger,
                    "edit_strategy.observed",
                    turn_id=cmd.turn_id,
                    strategy=observed_strategy,
                    success=bool(tool_result.success),
                    failure_kind=failure_kind,
                    repair_required=repair_required,
                    rollback=rolled_back,
                    files_changed=len(changed_paths),
                )
            if tool_result.requires_approval:
                from kitt.core.tool_approval import require_tool_approval

                approval_event = require_tool_approval(
                    self, cmd, workspace_id, tool_name, tool_args,
                    tool_result, security_context,
                )
                if approval_event is not None:
                    yield approval_event, None, None
                return
            if not tool_result.success and tool_result.error and "Execution denied by PolicyEngine" in tool_result.error:
                denied_calls.add(denied_identity)
                policy_denials += 1
                if policy_denials > self.config.max_policy_denial_recoveries:
                    yield TurnBlocked(reason=tool_result.error), None, None
                    return
                operation = (
                    str(tool_args.get("operation") or "")
                    if tool_name == "kitt_runtime" and isinstance(tool_args, dict)
                    else tool_name
                )
                execution_messages.extend([
                    {"role": "assistant", "content": full_response},
                    {
                        "role": "user",
                        "content": host_message(
                            "[KITT POLICY DENIAL]\n"
                            f"The host policy denied {operation or tool_name}: {tool_result.error}\n"
                            "Do not retry the same denied host command. For an autonomous workspace "
                            "with process.run + repo.write capabilities and a working sandbox, "
                            "use kitt_runtime operation sandbox.run for shell commands, mkdir, "
                            "scripts, file writes and test/build tasks inside the sandbox. "
                            "Otherwise use repo.write_file, repo.create_directory, or patch.apply "
                            "when permitted. Never bypass a missing sandbox by executing on host."
                        ),
                    },
                ])
                continue
            environment_blocked = (
                not tool_result.success and (
                    (tool_result.metadata or {}).get("retry_same_command") is False
                    or _nonretryable_host_environment_failure(tool_name, tool_args, tool_result.error)
                )
            )
            if environment_blocked:
                _remember_environment_blocker(
                    blocked_environment_calls, tool_name, tool_args, denied_identity,
                    tool_result.error, tool_result.metadata or {},
                )
            needs_workspace = (
                not tool_result.success
                and (tool_result.metadata or {}).get("failure_kind") == WORKSPACE_SCOPE_REQUIRED
            )
            touched_paths = (
                [] if needs_workspace or (tool_result.metadata or {}).get("external_file")
                else self._paths_from_tool(tool_name, tool_args, tool_result)
            )
            if touched_paths:
                if not self.turn_guard.begin(cmd.turn_id):
                    return
                try:
                    self.working_set.touch_paths(
                        cmd.conversation_id,
                        touched_paths,
                        cmd.turn_id,
                        weight=2.0 if tool_name in {"write_file", "apply_patch"} else 1.0,
                        kind=tool_name,
                        content_hash=str(tool_result.metadata.get("content_hash", "")),
                    )
                    if (
                        tool_result.success
                        and observed_strategy is not None
                        and edit_result_was_executed(tool_result)
                        and hasattr(self.context_engine, "mark_dirty")
                    ):
                        self.context_engine.mark_dirty(touched_paths)
                finally:
                    self.turn_guard.end(cmd.turn_id)
            payload_content = str(tool_args.get("content") or tool_args.get("patch") or tool_args.get("code") or "")
            output_content = str(tool_result.output if tool_result.success else (tool_result.error or ""))
            tool_tokens = max(
                TokenCounter.count_tokens(payload_content),
                TokenCounter.count_tokens(output_content),
            )
            yield ToolCompleted(
                tool_name=tool_name,
                success=tool_result.success,
                output=tool_result.output,
                error=tool_result.error,
                call_id=call_id,
                tokens=tool_tokens,
                metadata=dict(getattr(tool_result, "metadata", {}) or {}),
            ), None, None
            if needs_workspace:
                yield TurnBlocked(reason=str(tool_result.error)), None, None
                return
            if stall_reason:
                if stall_reason == CROSS_TURN_STALL_REASON:
                    observed = getattr(exe_client, "last_response_profile", getattr(exe_client, "profile", exe_profile))
                    if observed is not None:
                        cmd.rescue_observed_profile_id = execution_profile_id(observed)
                yield TurnBlocked(reason=stall_reason), None, None
                return
            if (
                effective_agent_route == "agent-loop"
                and not tool_result.success
                and str(tool_result.error or "").startswith("Runtime error in ")
                and "tool call budget exceeded" in str(tool_result.error or "")
            ):
                yield TurnBlocked(reason=(
                    "Execution budget checkpoint: host tool wallet exhausted. "
                    "The tool was rejected without executing its requested action. "
                    "Continue the pending contract item in a new budgeted turn."
                )), None, None
                return
            from kitt.domain.local_model import strip_thinking as _strip_thinking
            execution_messages.append(
                {"role": "assistant", "content": str(full_response) if shell_action is not None else _strip_thinking(full_response)}
            )

            # Preserve both authoritative host status and diagnostic output.
            # Failed processes often carry useful compiler/npm stderr in output
            # while error contains only a generic exit-code summary.
            host_status, output_str = _format_host_tool_result(
                success=tool_result.success,
                output=tool_result.output,
                error=tool_result.error,
                metadata=tool_result.metadata,
            )
            if shell_action is not None and not isinstance(shell_action, str) and tool_result.success:
                output_str = format_shell_output(shell_action, output_str, dict(tool_result.metadata or {}))
            elif tool_result.success and shell_action is None:
                output_str = _format_read_tool_output(output_str, tool_result.metadata)
            operation = _runtime_operation_name(tool_name, tool_args)
            if operation in {"write_file", "apply_patch", "repo.write", "repo.write_file", "repo.patch", "patch.apply"} and touched_paths:
                _invalidate_seen_reads(seen_reads, touched_paths)
            elif shell_action is not None and operation == "process.run":
                script = _shell_script_from_args(tool_args)
                if script is not None and is_readonly_shell_script(script, for_progress=True) and tool_result.success:
                    output_str = _dedup_shell_read_output(
                        script, output_str, max(1, model_rounds), seen_shell_reads,
                    )
                else:
                    seen_reads.clear()
                    seen_shell_reads.clear()
            elif operation in {"run_command", "python_compute", "exec.run", "compute.python", "process.run", "sandbox.run"} or shell_action is not None:
                seen_reads.clear()
                seen_shell_reads.clear()
            elif tool_result.success and shell_action is None:
                output_str = _dedup_read_output(
                    tool_name, tool_args, tool_result.metadata, output_str,
                    max(1, model_rounds), seen_reads,
                )
            from kitt.domain.local_model import (
                effective_context_window as _tool_window,
                tool_output_token_cap as _tool_cap,
            )
            _window_char_cap = _tool_cap(_tool_window(exe_profile) or exe_profile.context_window) * 4
            _output_char_limit = (
                _window_char_cap
                if shell_action is not None
                else min(int(self.config.max_tool_output_chars), _window_char_cap)
            )
            retained_id = None
            if len(output_str) > _output_char_limit and operation in {
                "artifacts.read", "artifact_read", "artifacts.hydrate", "artifacts.retrieve"
            }:
                # The payload has already been persisted; retaining this read
                # would create another artifact and trap the model in a loop.
                limit = max(256, _output_char_limit)
                output_str = output_str[:limit] + (
                    "\n[Artifact content truncated inline; use artifacts.hydrate with "
                    "artifact_id, offset and max_bytes for bounded pages.]"
                )
            elif len(output_str) > _output_char_limit and self.registry.artifact_tools:
                if not self.turn_guard.begin(cmd.turn_id):
                    return
                try:
                    retained = retain_tool_output(
                        output_str,
                        threshold_chars=_output_char_limit,
                        artifact_tools=self.registry.artifact_tools,
                        workspace_id=workspace_id,
                        conversation_id=cmd.conversation_id,
                        turn_id=cmd.turn_id,
                        tool_name=tool_name,
                        shell_wire=shell_action is not None,
                    )
                finally:
                    self.turn_guard.end(cmd.turn_id)
                output_str = retained.preview
                retained_id = retained.artifact_id
            operation = _runtime_operation_name(tool_name, tool_args)
            is_environment_discovery = _is_environment_discovery(operation, tool_args)
            if is_environment_discovery:
                discovery_streak += 1
                discovery_total += 1
            else:
                discovery_streak = 0
            trace_event(
                logger, "tool_loop.discovery_metric", turn_id=cmd.turn_id,
                operation=operation, discovery=is_environment_discovery,
                consecutive=discovery_streak, total=discovery_total,
            )
            budget_ledger = getattr(self, "execution_budgets", {}).get(cmd.turn_id)
            remaining_model_calls = (
                max(
                    0,
                    int(budget_ledger.budget.max_model_calls)
                    - int(budget_ledger.model_calls)
                    - int(budget_ledger.child_model_calls),
                )
                if budget_ledger is not None
                else None
            )
            tool_prefix = _host_tool_prefix(tool_name, host_status)
            tool_suffix = _tool_feedback_suffix(
                discovery_streak,
                tool_calls,
                operation,
                shell_wire=shell_action is not None,
                remaining_model_calls=remaining_model_calls,
                compact_shell=small_shell,
            )
            script = _shell_script_from_args(tool_args)
            if repair_target is not None:
                tool_suffix += "\n[KITT REPAIR] The one-time replacement attempt is finished. Continue with ordinary shell or final responses."
            if (
                small_shell and tool_result.success and script
                and script.strip() in {"cat", "head", "tail"}
                and _shell_streams_empty(tool_result.output)
            ):
                # The persistent shell has EOF on stdin. A bare read has no
                # file operand and gives a tiny model no useful source evidence.
                tool_suffix += (
                    "\n[KITT READ TARGET MISSING] No filename was supplied. "
                    "Use ls to find the file or cat <path> to read it."
                )
            tool_suffix += _pipeline_feedback(script, tool_result, mutation_requested=mutation_requested)
            if not tool_result.success:
                tool_suffix += _registry_version_feedback(tool_name, tool_args, tool_result.output)
            if environment_blocked:
                tool_suffix += (
                    "\n[KITT HOST SANDBOX BLOCKED]\n"
                    "The reported host failure cannot be fixed by repeating the same action. "
                    "Follow the supplied remediation or use another authorized operation. "
                    "Do not disable sandbox isolation or repeat this action unchanged."
                )
            if registry_checkpoint and not registry_redirect_sent:
                tool_suffix += _REGISTRY_CREATION_CHECKPOINT
                registry_redirect_sent = True
            if emit_read_redirect:
                tool_suffix += (
                    "\n[KITT UNCHANGED OBSERVATION] This exact host observation is unchanged. "
                    "Do not read it again. Use its evidence to perform the pending edit or validation; "
                    "request a different path or range only if essential."
                )
            if emit_stall_redirect and not environment_blocked:
                tool_suffix += (
                    "\n[KITT LOOP GUARD]\n"
                    "You repeated the same failing outcome or error. Do not retry the same "
                    "command or a minor argument variation unchanged; change approach, "
                    "inspect new evidence, or report the blocker."
                )
            try:
                output_str = self._fit_tool_output(
                    request.system_prompt,
                    execution_messages,
                    output_str,
                    exe_profile,
                    wrapper_prefix=tool_prefix,
                    wrapper_suffix=tool_suffix,
                    tool_definitions=request.tool_definitions,
                    tool_definitions_json=schema_json,
                    conversation_id=cmd.conversation_id,
                    turn_id=cmd.turn_id, host_results=host_results[:consumed_host_count],
                    returncode=(tool_result.metadata or {}).get("returncode"), retained_id=retained_id,
                )
            except PromptTooLargeError as exc:
                yield TurnFailed(error=str(exc), turn_id=cmd.turn_id, conversation_id=cmd.conversation_id,
                                 recoverable=True), None, None
                return

            host_result_message = {
                "role": "user", "content": tool_prefix + output_str + tool_suffix
            }
            execution_messages.append(host_result_message)
            host_results.append(host_result_message)
            snapshots[cmd.turn_id] = [dict(message) for message in execution_messages]
            trace_event(
                logger,
                "tool_loop.context_after_tool",
                turn_id=cmd.turn_id,
                call=tool_calls,
                tool=tool_name,
                output_for_model=summarize_trace_text(output_str),
                execution_messages=summarize_trace_messages(execution_messages),
            )

        snapshots[cmd.turn_id] = [dict(message) for message in execution_messages]
        trace_event(
            logger,
            "tool_loop.complete",
            turn_id=cmd.turn_id,
            route=effective_agent_route,
            tool_calls=tool_calls,
            malformed_calls=malformed_calls,
            policy_denials=policy_denials,
            model_rounds=model_rounds,
            repeated_denials_prevented=len(denied_calls),
            final_response=summarize_trace_text(full_response),
            execution_messages=summarize_trace_messages(execution_messages),
        )
        yield None, full_response, execution_messages

    def _execute_packed_calls(
        self, cmd, request, exe_profile, workspace_id, security_context,
        effective_agent_route, full_response, calls, execution_messages,
        host_results, denied_calls, blocked_environment_calls, snapshots,
        state,
    ):
        """Execute one packed response (2..4 calls) or reject it whole.

        Fail-closed contract (F3): a pack executes only when every call
        is a known independent read-only operation. A pack containing a
        mutation, an unknown operation, or anything not provably
        read-only is rejected as recoverable with no host action
        executed -- mutations stay serial, one per response, under the
        ordinary single-call approval path. Read-only packs run in
        parallel (the same independent-step pattern as the
        ``flow.execute`` DAG: no dependencies, bounded workers), each
        action through ``registry.execute_tool`` so policy, capability
        and approval checks stay per action -- an approval for one
        action never covers another, and an action that turns out to
        require approval is recorded as not executed (re-issue it alone
        to enter the single-use approval flow) instead of surfacing a
        mid-pack approval. History order is pack order regardless of
        completion order; every action gets its own journal receipt and
        host-result message. Output caps: the aggregate pack budget is
        the single-action window cap, split evenly per action, then each
        message is fitted against the remaining context like a single
        result. Returns ``"continue"`` (next model round) or
        ``"return"`` (turn ended; terminal event already yielded).
        """
        import concurrent.futures

        from kitt.domain.local_model import (
            effective_context_window as _tool_window,
            strip_thinking as _strip_thinking,
            tool_output_token_cap as _tool_cap,
        )

        def reject(reason: str):
            state["malformed_calls"] += 1
            if state["malformed_calls"] > self.config.max_malformed_tool_recoveries:
                return ("return", TurnFailed(error=reason))
            execution_messages.extend([
                {"role": "assistant", "content": full_response},
                {"role": "user", "content": host_message(reason)},
            ])
            return ("continue", None)

        non_read_only = [
            _runtime_operation_name(name, args)
            for name, args in calls
            if not is_read_only_tool_call(name, args)
        ]
        if non_read_only:
            outcome, event = reject(
                "The packed response was rejected; no host action was "
                "executed. Packs may contain only independent read-only "
                "operations (max 4); "
                + ", ".join(non_read_only)
                + " is not read-only. Send mutations and other actions "
                "alone, one per response."
            )
            if event is not None:
                yield event, None, None
            return outcome

        enforce_limits = getattr(exe_profile, "enforce_local_limits", True)
        limit = (
            self.config.max_tool_calls_per_turn if enforce_limits else 1000
        )
        if state["tool_calls"] + len(calls) > limit:
            if enforce_limits and effective_agent_route == "agent-loop":
                yield TurnBlocked(reason=(
                    "Execution budget checkpoint: host tool call limit reached. "
                    "Continue the pending contract item in the next budgeted turn."
                )), None, None
            elif enforce_limits:
                yield TurnFailed(
                    error="Host tool call limit exceeded for this turn."), None, None
            else:
                yield TurnFailed(
                    error="Safety ceiling reached (1000 tool calls)."), None, None
            return "return"

        identities = [
            _canonical_tool_args({"name": name, "arguments": args})
            for name, args in calls
        ]
        for (name, args), identity in zip(calls, identities, strict=True):
            if identity in denied_calls:
                yield TurnBlocked(
                    reason="Host policy already denied this exact tool action."
                ), None, None
                return "return"
            environment_reason = _blocked_environment_reason(
                blocked_environment_calls, name, args, identity,
            )
            if environment_reason is not None:
                yield TurnBlocked(
                    reason="Repeated host operation cannot run in the current sandbox: "
                    + environment_reason
                ), None, None
                return "return"

        ledger: ToolExecutionJournal | None = getattr(self, "event_ledger", None)
        prepared = []
        for name, args in calls:
            state["tool_calls"] += 1
            execution_id, call_id, arguments_digest = _tool_execution_identity(
                cmd.conversation_id, cmd.turn_id, state["tool_calls"], name, args,
            )
            execution_state = None
            if ledger is not None:
                try:
                    execution_state = ledger.reserve_tool_execution(
                        cmd.conversation_id, cmd.turn_id,
                        execution_id=execution_id, tool_call_id=call_id,
                        tool_name=name, arguments_digest=arguments_digest,
                        side_effecting=False,
                    )
                except ExecutionJournalUnavailable:
                    logger.warning(
                        "tool execution journal unavailable turn=%s tool=%s",
                        cmd.turn_id, name,
                    )
                    yield TurnBlocked(reason=(
                        "Host execution journal is unavailable "
                        "No tool action ran. "
                        "Check ownership, free space and SQLite locks under "
                        "the workspace .kitt state before retrying."
                    )), None, None
                    return "return"
            prepared.append({
                "name": name, "args": args, "execution_id": execution_id,
                "call_id": call_id, "arguments_digest": arguments_digest,
                "execution_state": execution_state,
                "attempt_id": (
                    str(execution_state.get("attempt_id") or "")
                    if execution_state is not None else ""
                ),
            })
            yield ToolStarted(tool_name=name, args=args, call_id=call_id), None, None

        def run_one(item):
            execution_state = item["execution_state"]
            if execution_state is not None and execution_state.get("state") == "COMPLETED":
                payload = dict(execution_state["event"].payload)
                return ToolResult(
                    success=bool(payload.get("success")),
                    output=str(payload.get("output") or ""),
                    error=payload.get("error"),
                    metadata={
                        **dict(payload.get("metadata") or {}),
                        "replayed_execution": True,
                        "execution_id": item["execution_id"],
                        "operation_id": item["execution_id"],
                        "attempt_id": item["attempt_id"],
                    },
                )
            return self.registry.execute_tool(
                item["name"], item["args"],
                turn_id=cmd.turn_id,
                conversation_id=cmd.conversation_id,
                workspace_id=workspace_id,
                enabled_tools=request.enabled_tools,
                security_context=security_context,
            )

        started_at = time.perf_counter()
        if not self.turn_guard.begin(cmd.turn_id):
            return "return"
        try:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(prepared), thread_name_prefix="kitt-packed",
            ) as pool:
                futures = [pool.submit(run_one, item) for item in prepared]
                results = [future.result() for future in futures]
        finally:
            self.turn_guard.end(cmd.turn_id)
        duration_ms = (time.perf_counter() - started_at) * 1000
        trace_event(
            logger, "tool_loop.packed_executed",
            turn_id=cmd.turn_id, route=effective_agent_route,
            calls=len(prepared),
            operations=[
                _runtime_operation_name(item["name"], item["args"])
                for item in prepared
            ],
            duration_ms=round(duration_ms, 2),
        )

        aggregate_char_limit = min(
            int(self.config.max_tool_output_chars),
            _tool_cap(_tool_window(exe_profile) or exe_profile.context_window) * 4,
        )
        per_action_char_limit = max(256, aggregate_char_limit // len(prepared))
        execution_messages.append(
            {"role": "assistant", "content": _strip_thinking(full_response)})
        plans = getattr(self, "task_plans", None)
        stall_reason = ""
        for item, tool_result, identity in zip(prepared, results, identities, strict=True):
            name, args = item["name"], item["args"]
            replayed = bool(
                item["execution_state"] is not None
                and item["execution_state"].get("state") == "COMPLETED"
            )
            if (
                ledger is not None and not replayed
                and not tool_result.requires_approval
            ):
                try:
                    receipt = ledger.complete_tool_execution(
                        cmd.conversation_id, cmd.turn_id,
                        execution_id=item["execution_id"],
                        attempt_id=item["attempt_id"],
                        tool_call_id=item["call_id"],
                        tool_name=name,
                        arguments_digest=item["arguments_digest"],
                        success=bool(tool_result.success),
                        output=str(tool_result.output or ""),
                        error=tool_result.error,
                        metadata=dict(tool_result.metadata or {}),
                    )
                except ExecutionJournalUnavailable:
                    logger.warning(
                        "tool execution receipt unavailable turn=%s tool=%s",
                        cmd.turn_id, name,
                    )
                    yield TurnBlocked(reason=(
                        "Host action finished, but its execution receipt could not be persisted. "
                        "Inspect the reserved execution before retrying; the action was not replayed."
                    )), None, None
                    return "return"
                tool_result.metadata = {
                    **dict(tool_result.metadata or {}),
                    "execution_id": item["execution_id"],
                    "operation_id": item["execution_id"],
                    "attempt_id": item["attempt_id"],
                    "execution_event_id": receipt.id,
                }
            if plans is not None and effective_agent_route in {
                "agent-loop", "code-generation", "code-edit", "validate-diff",
            }:
                from kitt.core.agent_runtime import _is_mutating

                operation = str(args.get("operation", name)) \
                    if isinstance(args, dict) else name
                plans.observe_tool(
                    cmd.conversation_id, cmd.turn_id, item["execution_id"],
                    name, args, tool_result, _is_mutating(name, args),
                    operation in {
                        "repo.read", "repo.list", "repo.search",
                        "repo.inspect_symbol", "repo.read_symbol",
                        "read_file", "list_files", "search", "repository_map",
                    })
            if effective_agent_route in {
                "agent-loop", "code-generation", "code-edit", "validate-diff",
            } and not tool_result.requires_approval:
                fingerprint = _tool_stall_fingerprint(
                    name, args, success=bool(tool_result.success),
                    output=tool_result.output, error=tool_result.error,
                )
                if _cross_turn_stalled(cmd, name, args, item["arguments_digest"], tool_result, fingerprint):
                    stall_reason = CROSS_TURN_STALL_REASON
                    cmd.rescue_stalled_call_id = item["call_id"]
                if fingerprint is None:
                    state["recent_action_outcomes"] = []
                else:
                    state["recent_action_outcomes"] = (
                        state["recent_action_outcomes"] + [fingerprint])[-4:]
                    if not stall_reason and _stuck_sequence(state["recent_action_outcomes"]):
                        stall_reason = _TURN_STALL_REASON
            output_content = str(
                tool_result.output if tool_result.success
                else (tool_result.error or ""))
            yield ToolCompleted(
                tool_name=name,
                success=tool_result.success,
                output=tool_result.output,
                error=tool_result.error,
                call_id=item["call_id"],
                tokens=TokenCounter.count_tokens(output_content),
                metadata=dict(getattr(tool_result, "metadata", {}) or {}),
            ), None, None

            if tool_result.requires_approval:
                # Never surface a mid-pack approval and never let one
                # action's approval cover another: record not-executed
                # and let the model re-issue it alone.
                host_status, output_str = "error", (
                    "This packed action requires explicit user approval "
                    "and was not executed. Re-issue it alone in its own "
                    "response to enter the approval flow; the other "
                    "packed results above/below remain valid."
                )
            else:
                host_status, output_str = _format_host_tool_result(
                    success=tool_result.success,
                    output=tool_result.output,
                    error=tool_result.error,
                    metadata=tool_result.metadata,
                )
                if tool_result.success:
                    output_str = _format_read_tool_output(output_str, tool_result.metadata)
                    output_str = _dedup_read_output(
                        name, args, tool_result.metadata, output_str,
                        state.get("round_num", 1), state.get("seen_reads"),
                    )
            if (
                not tool_result.success and tool_result.error
                and "Execution denied by PolicyEngine" in tool_result.error
            ):
                denied_calls.add(identity)
                state["policy_denials"] += 1
                if state["policy_denials"] > self.config.max_policy_denial_recoveries:
                    yield TurnBlocked(reason=tool_result.error), None, None
                    return "return"
            environment_blocked = (
                not tool_result.success and (
                    (tool_result.metadata or {}).get("retry_same_command") is False
                    or _nonretryable_host_environment_failure(name, args, tool_result.error)
                )
            )
            if environment_blocked:
                _remember_environment_blocker(
                    blocked_environment_calls, name, args, identity,
                    tool_result.error, tool_result.metadata or {},
                )
            touched_paths = self._paths_from_tool(name, args, tool_result)
            if touched_paths and hasattr(self, "working_set"):
                if not self.turn_guard.begin(cmd.turn_id):
                    return "return"
                try:
                    self.working_set.touch_paths(
                        cmd.conversation_id, touched_paths, cmd.turn_id,
                        weight=1.0, kind=name,
                        content_hash=str(
                            tool_result.metadata.get("content_hash", "")),
                    )
                finally:
                    self.turn_guard.end(cmd.turn_id)
            operation = _runtime_operation_name(name, args)
            retained_id = None
            if len(output_str) > per_action_char_limit:
                artifact_tools = getattr(self.registry, "artifact_tools", None)
                if artifact_tools:
                    if not self.turn_guard.begin(cmd.turn_id):
                        return "return"
                    try:
                        retained = retain_tool_output(
                            output_str,
                            threshold_chars=per_action_char_limit,
                            artifact_tools=artifact_tools,
                            workspace_id=workspace_id,
                            conversation_id=cmd.conversation_id,
                            turn_id=cmd.turn_id,
                            tool_name=name,
                        )
                    finally:
                        self.turn_guard.end(cmd.turn_id)
                    output_str = retained.preview
                    retained_id = retained.artifact_id
                else:
                    output_str = output_str[:per_action_char_limit] + (
                        "\n[Packed result truncated to its share of the "
                        "aggregate output budget; re-read alone for more.]"
                    )
            if _is_environment_discovery(operation, args):
                state["discovery_streak"] += 1
                state["discovery_total"] += 1
            else:
                state["discovery_streak"] = 0
            tool_prefix = _host_tool_prefix(name, host_status)
            tool_suffix = _tool_feedback_suffix(
                state["discovery_streak"], state["tool_calls"], operation)
            script = _shell_script_from_args(args)
            tool_suffix += _pipeline_feedback(script, tool_result)
            if not tool_result.success:
                tool_suffix += _registry_version_feedback(name, args, tool_result.output)
            try:
                output_str = self._fit_tool_output(
                    request.system_prompt, execution_messages, output_str,
                    exe_profile, wrapper_prefix=tool_prefix,
                    wrapper_suffix=tool_suffix,
                    tool_definitions=request.tool_definitions,
                    tool_definitions_json=state.get("schema_json"),
                    conversation_id=cmd.conversation_id,
                    turn_id=cmd.turn_id, host_results=host_results[:state.get("consumed_host_count", 0)],
                    returncode=(tool_result.metadata or {}).get("returncode"), retained_id=retained_id,
                    protected_tail=max(2, len(host_results) - state.get("consumed_host_count", 0) + 2),
                )
            except PromptTooLargeError as exc:
                yield TurnFailed(error=str(exc), turn_id=cmd.turn_id, conversation_id=cmd.conversation_id,
                                 recoverable=True), None, None
                return "return"
            host_result_message = {
                "role": "user",
                "content": tool_prefix + output_str + tool_suffix,
            }
            execution_messages.append(host_result_message)
            host_results.append(host_result_message)
        snapshots[cmd.turn_id] = [dict(message) for message in execution_messages]
        if stall_reason:
            yield TurnBlocked(reason=stall_reason), None, None
            return "return"
        return "continue"
