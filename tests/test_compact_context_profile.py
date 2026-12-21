"""Exercise real provider dispatch with a small model advertising a large window."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict

from kitt.application.project_budget import PromptBudget
from kitt.composition.turn import build_turn_processor
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import BudgetApplied, TurnCompleted
from kitt.domain.entities import ContextPlan, ModelProfile, SemanticTask
from kitt.domain.tokens import TokenCounter
from kitt.evidence.ledger import EventLedger
from kitt.history.service import HistoryService


class _CaptureProvider:
    profile = ModelProfile(
        backend="remoto", protocol="openai-compatible", model="qwen4-fable",
        context_window=65536, tier="small", wire_format="json",
    )

    def __init__(self):
        self.requests = []

    def chat_stream(self, messages, system_prompt="", **kwargs):
        self.requests.append((system_prompt, messages, kwargs))
        yield "Host-only fixture response; no changes or tests were claimed."


def test_compact_maven_first_round_keeps_literal_task_and_named_evidence(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    (tmp_path / "AGENTS.md").write_text(
        "Keep the selected Java version and use the workspace cache.\n"
        + "Use specific, concise evidence for every validation.\n" * 110
    )
    (tmp_path / "pom.xml").write_text(
        "<project><modelVersion>4.0.0</modelVersion><groupId>fixture</groupId>"
        "<artifactId>named-maven-scenario</artifactId><version>1.0</version></project>"
    )
    for i in range(10):
        (tmp_path / f"unrelated{i}.py").write_text("UNRELATED_BODY_SHOULD_NOT_BE_SENT\n" * 350)
    provider = _CaptureProvider()
    (tmp_path / ".kitt-router.json").write_text(json.dumps({
        "profiles": {"context": asdict(provider.profile), "execute": asdict(provider.profile)},
        "routing": {"context-gather": "context", "code-generation": "execute", "chat": "execute"},
    }))
    history = HistoryService(tmp_path)
    conversation = history.new_conversation()["id"]
    processor = build_turn_processor(
        root_dir=tmp_path, execution_client=provider, history_service=history,
        workspace_id=history.workspace_id,
        config=RuntimeConfig(semantic_mode="off", local_aux_llm="off"),
    )
    request_text = (
        "Read pom.xml and propose a Maven validation plan without editing any file.\n"
        + "Keep the existing configuration and retain all named requirements.\n" * 46
    )
    try:
        with caplog.at_level(logging.DEBUG, logger="kitt.core.turn_processor"):
            events = list(processor.run_turn(TurnCommand(
                conversation, request_text, mode="plan", explicit_files={"pom.xml"}
            )))
    finally:
        processor.close()
        processor.registry.close()
        history.db.close()
    assert isinstance(events[-1], TurnCompleted), events[-1]
    assert len(provider.requests) == 1
    system, messages, _ = provider.requests[0]
    assert messages[-1]["content"] == request_text
    live = messages[0]["content"]
    assert "named-maven-scenario" in live
    assert "UNRELATED_BODY_SHOULD_NOT_BE_SENT" not in live
    assert TokenCounter.count_tokens(live) <= 2500
    assert next(event.total_input_tokens for event in events if isinstance(event, BudgetApplied)) <= 3500
    assert "context.segments" in caplog.text and "tier=small live_limit=" in caplog.text
    assert "estimated_tokens" in caplog.text
    assert "[CTX:PROJECT_GUIDELINE project-guidance]" in live
    assert request_text not in caplog.text
    assert request_text not in system


def test_plan_handoff_records_frozen_loadout_and_unchanged_workspace_context(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    provider = _CaptureProvider()
    history = HistoryService(tmp_path)
    processor = build_turn_processor(
        root_dir=tmp_path, execution_client=provider, history_service=history,
        workspace_id=history.workspace_id,
        config=RuntimeConfig(semantic_mode="off", local_aux_llm="off"),
    )
    processor.event_ledger = EventLedger(history.db)
    try:
        def assemble(conversation, mode, enabled, prompt):
            cmd = TurnCommand(conversation, prompt, mode=mode, no_history=True)
            return processor._build_system_prompt(
                cmd, SemanticTask(prompt), ContextPlan(enabled_tools=enabled),
                provider.profile, "Maven files", "", "Validate with an offline build.", "", False,
                history.workspace_id, PromptBudget(65536, 1200),
            )

        same_conversation = history.new_conversation()["id"]
        first = assemble(same_conversation, "plan", ["kitt_runtime"], "Plan a read-only check")
        second = assemble(same_conversation, "auto", ["kitt_runtime"], "Apply the prepared plan")
        assert first[0] == second[0]
        same = second[2]["context_cache_plan"]["plan_execution_boundary"]
        assert same == {
            "frozen_prefix_matches": True,
            "first_divergent_message_index": 1,
            "stable_workspace_matches": True,
        }

        different_conversation = history.new_conversation()["id"]
        first = assemble(different_conversation, "plan", [], "Plan a read-only check")
        second = assemble(different_conversation, "auto", ["kitt_runtime"], "Apply the prepared plan")
        assert first[0] != second[0]
        different = second[2]["context_cache_plan"]["plan_execution_boundary"]
        assert different == {
            "frozen_prefix_matches": False,
            "first_divergent_message_index": 0,
            "stable_workspace_matches": True,
        }
    finally:
        processor.close()
        processor.registry.close()
        history.db.close()


def test_lan_execution_does_not_use_injected_cloud_classifier(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    lan = ModelProfile(
        backend="rustingstrata", protocol="rustingstrata", model="qwen-local",
        base_url="http://192.168.1.13:8080/v1", trust_local_network=True, tier="small",
    )
    cloud = ModelProfile(
        backend="openai", protocol="openai-compatible", model="cloud-context",
        base_url="https://model.example.invalid/v1",
    )

    class _NoCloud:
        profile = cloud
        calls = 0

        def chat(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("Classifier must not send the task to the cloud")

    (tmp_path / ".kitt-router.json").write_text(json.dumps({
        "profiles": {"context": asdict(cloud), "execute": asdict(lan)},
        "routing": {"context-gather": "context", "code-generation": "execute", "decision": "context"},
    }))
    context_client = _NoCloud()
    processor = build_turn_processor(
        root_dir=tmp_path, context_client=context_client,
        config=RuntimeConfig(semantic_mode="auto", local_aux_llm="on"),
    )
    try:
        _, _, result, *_ = processor._run_semantic_filter(TurnCommand(
            "test-conversation",
            "Inspect the Java code in the project and propose an implementation and validation plan.",
        ))
        assert result.source == "DETERMINISTIC_BYPASS"
        assert context_client.calls == 0
    finally:
        processor.close()
        processor.registry.close()
