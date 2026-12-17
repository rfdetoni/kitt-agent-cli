import json

from kitt.application.context_envelope import ContextEnvelopeBuilder
from kitt.domain.tokens import TokenCounter
from kitt.application.project_budget import PromptBudget
from kitt.core.runtime_config import RuntimeConfig
from kitt.domain.entities import ModelProfile
from kitt_protocol import CacheRegion, ContextKind, ContextStability, ContextTrust


def test_lean_defaults_preserve_explicit_small_model_windows():
    config = RuntimeConfig()
    assert (config.max_model_calls_per_turn, config.max_tool_calls_per_turn, config.max_cost_per_turn) == (16, 24, 2)
    assert (config.max_harness_chars, config.max_skills_per_prompt, config.max_skill_body_chars) == (2000, 1, 4000)
    assert config.context_window_default == ModelProfile("ollama", "unknown").context_window == 32768
    assert ModelProfile("ollama", "small", context_window=8192).context_window == 8192


def test_file_evidence_wins_budget_even_when_harness_is_in_prefix():
    builder = ContextEnvelopeBuilder("turn", max_tokens=70)
    for kind, priority, region in [(ContextKind.HARNESS_KNOWLEDGE, 80, CacheRegion.SESSION_PREFIX),
                                  (ContextKind.FILE_EVIDENCE, 88, CacheRegion.LIVE_ZONE)]:
        builder.add(kind, {"text": "evidence " * 25}, source="test", trust=ContextTrust.UNTRUSTED_WORKSPACE,
                    stability=ContextStability.TURN, priority=priority, cache_region=region)
    assert [s.kind for s in builder.build().segments] == [ContextKind.FILE_EVIDENCE]


def test_jsonl_budget_preserves_whole_records():
    records = [json.dumps({"path": f"src/{i}.py", "content": "x" * 80}) for i in range(100)]
    pack = "## Context v2\n### Evidence JSONL\n" + "\n".join(records) + "\n### Missing\nnone"
    result = PromptBudget()._truncate_context_pack(pack, 250)
    assert result and TokenCounter.count_tokens(result) <= 250
    payload = result.split("### Evidence JSONL\n")[1].split("\n### Missing")[0]
    parsed = [json.loads(line) for line in payload.splitlines()]
    assert parsed[-1] == {"truncated_evidence": True}
    assert [entry["path"] for entry in parsed[:-1]] == [f"src/{i}.py" for i in range(len(parsed) - 1)]
