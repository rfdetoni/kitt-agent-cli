"""Deterministic local-model eval harness.

Measures what actually decides a local profile: valid tool call on the
first attempt, an applicable patch, latency/tokens and task completion.
Runs against any object with ``chat(messages, **kwargs) -> str`` (the real
LLMClient or a fake transport in tests); no network/GPU required by the
suite. Results are plain JSON so profile selection can consume them.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from kitt.domain.local_model import sampling_for_profile, tier_for_window
from kitt.domain.tokens import TokenCounter

_BRIDGE_RE = re.compile(r"<kitt-tool>\s*(\{[\s\S]*?\})\s*</kitt-tool>")


@dataclass(frozen=True)
class EvalTask:
    name: str
    prompt: str
    kind: str  # tool_call | patch | answer
    fixture: str = ""
    expect: str = ""


DEFAULT_TASKS = (
    EvalTask(
        name="tool-call-first-attempt",
        kind="tool_call",
        prompt="Read src/app.py and tell me what it does. Use a tool call.",
        expect="repo.read",
    ),
    EvalTask(
        name="patch-applies",
        kind="patch",
        prompt=(
            "Fix the bug: return a SEARCH/REPLACE patch changing "
            "`return None` to `return value` in this file:\n"
            "def f(value):\n    return None\n"
        ),
        fixture="def f(value):\n    return None\n",
        expect="return value",
    ),
    EvalTask(
        name="direct-answer",
        kind="answer",
        prompt="What does `len([1, 2, 3])` return? Answer with just the number.",
        expect="3",
    ),
)


@dataclass
class EvalResult:
    model: str
    tasks: List[Dict[str, Any]] = field(default_factory=list)
    tool_call_valid_first_attempt: bool = False
    patch_applicable: bool = False
    completion_rate: float = 0.0
    total_latency_ms: float = 0.0
    total_tokens: int = 0
    suggested_profile: Dict[str, Any] = field(default_factory=dict)


def _parse_bridge(text: str) -> Optional[Dict[str, Any]]:
    match = _BRIDGE_RE.search(text or "")
    if not match:
        return None
    try:
        value = json.loads(match.group(1))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _patch_applies(response: str, fixture: str, expect: str) -> bool:
    """Apply a SEARCH/REPLACE block in-memory; True when it lands cleanly."""
    match = re.search(
        r"<<<<<<< SEARCH\n(.*?)\n=======\n(.*?)\n>>>>>>> REPLACE",
        response or "", re.DOTALL,
    )
    if not match:
        return expect in (response or "") and "return None" not in (response or "")
    search, replace = match.group(1), match.group(2)
    if search not in fixture:
        return False
    return expect in fixture.replace(search, replace, 1)


def run_local_eval(
    chat: Callable[..., str],
    *,
    model: str,
    context_window: int = 8192,
    tasks: Any = DEFAULT_TASKS,
    profile: Any = None,
) -> EvalResult:
    result = EvalResult(model=model)
    passed = 0
    for task in tasks:
        started = time.perf_counter()
        try:
            response = str(chat([{"role": "user", "content": task.prompt}]) or "")
            error = ""
        except Exception as exc:  # eval records, never crashes the caller
            response, error = "", f"{type(exc).__name__}: {exc}"
        latency_ms = (time.perf_counter() - started) * 1000
        tokens = TokenCounter.count_tokens(task.prompt + response)
        if task.kind == "tool_call":
            bridge = _parse_bridge(response)
            args = (bridge or {}).get("arguments") or {}
            ok = bool(bridge) and (
                args.get("operation") == task.expect
                or (bridge or {}).get("name") == task.expect
            )
            result.tool_call_valid_first_attempt = ok
        elif task.kind == "patch":
            ok = _patch_applies(response, task.fixture, task.expect)
            result.patch_applicable = ok
        else:
            ok = task.expect in response
        passed += int(ok)
        result.total_latency_ms += latency_ms
        result.total_tokens += tokens
        result.tasks.append({
            "name": task.name, "kind": task.kind, "passed": ok,
            "latency_ms": round(latency_ms, 2), "tokens": tokens,
            "error": error,
        })
    result.completion_rate = passed / len(tasks) if tasks else 0.0
    tier = tier_for_window(context_window)
    result.suggested_profile = {
        "tier": tier.name,
        "context_window": context_window,
        "max_output_tokens": tier.default_max_output_tokens,
        "supports_tools": result.tool_call_valid_first_attempt,
        "sampling": sampling_for_profile(profile) if profile is not None else {},
        "aux_llm": "auto" if context_window > 16384 else "off",
    }
    return result


def save_eval_result(result: EvalResult, path: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(asdict(result), indent=2, ensure_ascii=False))
    return target


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover - manual CLI
    import argparse

    from kitt.adapters.providers.client import LLMClient
    from kitt.domain.entities import ModelProfile

    parser = argparse.ArgumentParser(description="Evaluate a local model for KITT")
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url", default="http://localhost:11434")
    parser.add_argument("--context-window", type=int, default=8192)
    parser.add_argument("--out", default=".kitt/local-eval.json")
    args = parser.parse_args(argv)
    profile = ModelProfile(
        backend="ollama", model=args.model, base_url=args.base_url,
        context_window=args.context_window, supports_tools=True, supports_json=True,
    )
    client = LLMClient(profile)
    result = run_local_eval(
        client.chat, model=args.model,
        context_window=args.context_window, profile=profile,
    )
    save_eval_result(result, args.out)
    print(json.dumps(asdict(result), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
