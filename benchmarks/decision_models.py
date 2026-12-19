"""Reproducible decision-stage benchmark, offline by default; live is opt-in.

No workspace or user data is sent. The live backend must be an existing
operator-owned loopback server. Measures the decision stage, not coding quality.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from contextlib import nullcontext
from collections import Counter
from dataclasses import replace
from pathlib import Path
import time
import tracemalloc
from unittest.mock import patch

from kitt.context_filter.decision import DecisionCache, SYSTEM, MAX_OUTPUT
from kitt.context_filter.semantic_filter import SemanticFilter, SYSTEM_CONTEXT_FILTER_PROMPT
from kitt.domain.entities import ModelProfile
from kitt.domain.tokens import TokenCounter
from kitt.adapters.providers.client import LLMClient
from kitt.domain.local_model import is_local_profile

CASES = (
    ("Explique como funciona o cache sem editar arquivos.", "ASK", "target"),
    ("Refatore o serviço preservando as assinaturas públicas.", "REFACTOR", "related"),
    ("Execute os testes do módulo de usuários.", "TEST", "target"),
    ("A integração com o gateway apresenta comportamento estranho ao alternar sessões", "ASK", "cross_module"),
    ("The session lifecycle is inconsistent with the gateway and cache behavior", "ASK", "cross_module"),
    ("O módulo de pagamentos possui dependências que precisam de revisão", "ASK", "related"),
)


def run(profile, *, live=False, repeats=2):
    summary = {}
    for mode in ("legacy", "compact"):
        calls = 0
        measured_prompt = measured_completion = 0
        measured_count = 0
        estimates = 0
        outcomes = Counter()
        correct_intent = correct_scope = 0
        durations = []
        cache = DecisionCache()
        tracemalloc.start()
        start = time.perf_counter()
        for _repeat in range(repeats):
            for prompt, intent, scope in CASES:
                def reserve(_):
                    nonlocal calls, estimates
                    calls += 1
                    estimates += TokenCounter.count_tokens(prompt) + TokenCounter.count_tokens(
                        SYSTEM if mode == "compact" else SYSTEM_CONTEXT_FILTER_PROMPT)
                def usage(report):
                    nonlocal measured_prompt, measured_completion, measured_count
                    if isinstance(report.get("prompt_tokens"), int) and type(report["prompt_tokens"]) is int:
                        measured_prompt += report["prompt_tokens"]
                        measured_completion += int(report.get("completion_tokens") or 0)
                        measured_count += 1
                class FixtureClient:
                    def __init__(self, *args, **kwargs):
                        self.profile = profile
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        return False
                    def chat(self, messages, **kwargs):
                        if kwargs.get("attempt_callback"):
                            kwargs["attempt_callback"](0)
                        if mode == "compact":
                            text = json.dumps({"intent": intent, "scope": scope})
                        else:
                            text = json.dumps({"intent": intent, "goal": prompt,
                                "actions": ["analyze"], "risk": "LOW", "confidence": 0.9})
                        if kwargs.get("usage_callback"):
                            kwargs["usage_callback"]({"prompt_tokens": TokenCounter.count_tokens(prompt)
                                + TokenCounter.count_tokens(SYSTEM if mode == "compact" else SYSTEM_CONTEXT_FILTER_PROMPT),
                                "completion_tokens": TokenCounter.count_tokens(text)})
                        return text
                before = time.perf_counter()
                with (patch("kitt.context_filter.semantic_filter.LLMClient", FixtureClient)
                      if not live else nullcontext()):
                    if mode == "compact":
                        result = SemanticFilter(profile).compact_filter(
                            prompt, decision_profile=replace(profile, max_output_tokens=MAX_OUTPUT),
                            cache=cache, session_key="benchmark", attempt_callback=reserve, usage_callback=usage)
                    else:
                        factory = LLMClient if live else FixtureClient
                        with factory(replace(profile, max_output_tokens=1024)) as client:
                            result = SemanticFilter(profile, llm_client=client).filter_and_plan(
                                prompt, attempt_callback=reserve, usage_callback=usage)
                durations.append((time.perf_counter() - before) * 1000)
                outcomes[result.source] += 1
                correct_intent += result.task.intent == intent
                correct_scope += result.plan.graph_hops == {"target": 1, "related": 2, "cross_module": 3}[scope]
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        summary[mode] = {
            "calls": calls, "estimated_input_tokens": estimates,
            "reported_input_tokens": measured_prompt if measured_count else None,
            "reported_output_tokens": measured_completion if measured_count else None,
            "usage_reports": measured_count, "intent_matches": correct_intent,
            "scope_matches": correct_scope, "cases": len(CASES) * repeats,
            "sources": dict(outcomes), "elapsed_ms": round((time.perf_counter() - start)*1000, 2),
            "median_case_ms": round(sorted(durations)[len(durations)//2], 2),
            "python_peak_bytes": peak,
        }
    return {"mode": "live_model" if live else "synthetic_fixture", "model": profile.model,
        "note": "Fixture counts are synthetic; live results cover decisions only, not end-to-end coding quality. Python peak is measured by tracemalloc.",
        **summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--provider", default="llamacpp")
    parser.add_argument("--model", default="advisor")
    parser.add_argument("--url", default="http://127.0.0.1:18483/v1")
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--server-pid", type=int, help="Optional local Linux server process for peak RSS measurement")
    args = parser.parse_args()
    profile = ModelProfile(args.provider, args.model, base_url=args.url,
        protocol="openai-chat-completions", supports_json=True,
        max_output_tokens=96, context_window=4096, think=False, request_timeout_seconds=30)
    if args.live and not is_local_profile(profile):
        parser.error("live benchmark requires an explicitly chosen loopback provider")
    if not 1 <= args.repeats <= 20:
        parser.error("repeats must be between 1 and 20")
    if args.live:
        # The explicitly supplied loopback endpoint is trusted only in a
        # disposable benchmark home; no production config or credentials change.
        from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
        with tempfile.TemporaryDirectory(prefix="kitt-decision-bench-") as home, patch.dict(os.environ, {"KITT_HOME": home}):
            ProviderEndpointTrustStore().trust(profile.backend, profile.base_url)
            result = run(profile, live=True, repeats=args.repeats)
        if not result["legacy"]["calls"] or not result["compact"]["calls"]:
            parser.error("no live model requests reached the configured provider")
    else:
        result = run(profile, repeats=args.repeats)
    if args.live and args.server_pid and args.server_pid > 0:
        try:
            status = Path(f"/proc/{args.server_pid}/status").read_text()
            peak = next(line for line in status.splitlines() if line.startswith("VmHWM:"))
            result["server_peak_rss_bytes"] = int(peak.split()[1]) * 1024
        except (OSError, StopIteration, ValueError, IndexError):
            result["server_peak_rss_bytes"] = None
    encoded = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded)


if __name__ == "__main__":
    main()
