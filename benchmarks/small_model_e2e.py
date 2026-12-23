"""Run the metered coding-trial harness against one explicitly selected local model."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import NamedTuple
from unittest.mock import patch
import urllib.parse
import urllib.request

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kitt.adapters.providers.backends import kitt_inference, local_server, openai_chat
from kitt.adapters.providers import client as provider_client
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
from kitt.adapters.providers.http_security import secure_urlopen
from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
from kitt.composition.learn import run_coding_trial
from kitt.domain.entities import ModelProfile
from kitt.domain.redaction import redact
from kitt.domain.providers import FinalResponse, ShellResponse
from kitt.domain.shell_facade import ShellAction, ShellFacadeError, parse_shell_response
from kitt.security.credentials import atomic_write_secure


class Scenario(NamedTuple):
    prompt: str
    fixture: dict[str, str]
    verify_before_final: bool = True


SCENARIOS = {
    "edit": Scenario(
        "Fix calc.py: add(a, b) currently subtracts. Preserve the public function.",
        {
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": """import unittest
from calc import add

class Tests(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(add(2, 3), 5)
    def test_negative(self):
        self.assertEqual(add(-5, 2), -3)
""",
        },
    ),
    "implementation": Scenario(
        "Implement first_invoices(ids) in invoices.py. Return a new list containing "
        "each distinct invoice ID once, in first-seen order. Do not mutate ids.",
        {
            "invoices.py": "def first_invoices(ids):\n    raise NotImplementedError\n",
            "test_invoices.py": """import unittest
from invoices import first_invoices

class Tests(unittest.TestCase):
    def test_order_and_input(self):
        ids = ["b", "a", "b", "c", "a"]
        original = list(ids)
        self.assertEqual(first_invoices(ids), ["b", "a", "c"])
        self.assertEqual(ids, original)
    def test_empty(self):
        self.assertEqual(first_invoices([]), [])
""",
        },
    ),
    "validation": Scenario(
        "Fix shipping.py: charge 10 below a subtotal of 50 and 0 otherwise. "
        "Use any host validation feedback to finish the task.",
        {
            "shipping.py": "def fee(subtotal):\n    return 0 if subtotal > 50 else 10\n",
            "test_shipping.py": """import unittest
from shipping import fee

class Tests(unittest.TestCase):
    def test_boundary(self):
        self.assertEqual(fee(50), 0)
    def test_lower(self):
        self.assertEqual(fee(49), 10)
    def test_higher(self):
        self.assertEqual(fee(51), 0)
""",
        },
    ),
}


# Extended fixtures stress exact symbol scope and dependency impact, while the
# default panel remains the existing three short tasks for historical A/B.
EXTENDED_SCENARIOS = {
    "structural": Scenario(
        "In billing.py, modify only Invoice.total so it multiplies unit_price by quantity. "
        "Do not change Credit.total (it deliberately adds the inputs). Preserve both signatures.",
        {
            "billing.py": "class Invoice:\n    def total(self, unit_price, quantity):\n        return unit_price + quantity\n\nclass Credit:\n    def total(self, unit_price, quantity):\n        return unit_price + quantity\n",
            "test_billing.py": "import unittest\nfrom billing import Invoice, Credit\nclass Tests(unittest.TestCase):\n    def test_invoice(self): self.assertEqual(Invoice().total(7, 3), 21)\n    def test_credit(self): self.assertEqual(Credit().total(7, 3), 10)\n",
        },
    ),
    "impact": Scenario(
        "Fix tax.py so tax_cents returns 5 percent of amount_cents, rounded down to integer cents. "
        "The invoice module consumes the result. Leave discount.py unchanged.",
        {
            "tax.py": "def tax_cents(amount_cents):\n    return amount_cents // 2\n",
            "invoice.py": "from tax import tax_cents\ndef total(amount_cents):\n    return amount_cents + tax_cents(amount_cents)\n",
            "discount.py": "def discount_cents(amount):\n    return amount // 10\n",
            "test_invoice.py": "import unittest\nfrom invoice import total\nfrom tax import tax_cents\nclass Tests(unittest.TestCase):\n    def test_total(self): self.assertEqual(total(1000), 1050)\n    def test_round(self): self.assertEqual(tax_cents(101), 5)\n",
            "test_discount.py": "import unittest\nfrom discount import discount_cents\nclass Tests(unittest.TestCase):\n    def test_discount(self): self.assertEqual(discount_cents(1000), 100)\n",
        },
    ),
}


def loopback_endpoint(raw: str) -> str:
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.username is not None or parsed.password is not None
        or parsed.path not in {"/v1", "/v1/"}
        or parsed.query or parsed.fragment
        or parsed.port is None
    ):
        raise ValueError("Use an explicit loopback endpoint: http://127.0.0.1:PORT/v1")
    return urllib.parse.urlunsplit(("http", parsed.netloc, "/v1", "", ""))


class SingleModelTransport:
    """Check each wire request before sending; retain counts, not prompt bodies."""

    def __init__(self, endpoint: str, model: str):
        self.endpoint = endpoint
        self.model = model
        self.calls = 0
        self.http_requests = 0
        self.rejected = 0

    def __call__(self, request: urllib.request.Request, **kwargs):
        method = request.get_method()
        url = request.full_url
        if request.has_header("Authorization"):
            self.rejected += 1
            raise RuntimeError("Credentials are not allowed in the local benchmark")
        # Every provider helper (including local discovery/tokenization) is
        # scoped to this origin. No request may override loopback-only policy.
        kwargs["local_only"] = True
        if method == "POST" and url == f"{self.endpoint}/chat/completions":
            data = json.loads(request.data)
            if isinstance(data, dict) and data.get("model") == self.model:
                self.calls += 1
                self.http_requests += 1
                return secure_urlopen(request, **kwargs)
        elif method == "GET" and (
            url == f"{self.endpoint}/models"
            or url in {f"{self.endpoint[:-3]}/props", f"{self.endpoint}/status"}
        ):
            self.http_requests += 1
            return secure_urlopen(request, **kwargs)
        elif method == "POST" and url == f"{self.endpoint[:-3]}/tokenize":
            data = json.loads(request.data)
            if (isinstance(data, dict) and set(data) <= {"content", "add_special"}
                    and isinstance(data.get("content"), str) and type(data.get("add_special")) is bool):
                self.http_requests += 1
                return secure_urlopen(request, **kwargs)
        self.rejected += 1
        raise RuntimeError("Benchmark blocked an off-profile provider request")


# The operator declares the server cache condition; a background one-token
# prewarm is an unaccounted generation that would change it and invalidate
# measured usage. This fixture intentionally measures metered turn requests.
PREWARM_POLICY = "disabled_for_qualification"


def _no_prewarm(_client, *_args, **_kwargs):
    return {"warmed": False, "reason": PREWARM_POLICY}


def diagnostic_text(value):
    # Preserve line breaks; redact before escaping terminal controls.
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", redact(str(value or "")))


def validation_summary(value):
    if not isinstance(value, dict):
        return None
    keys = ("returncode", "duration_ms", "timed_out", "cancelled", "sandbox_strong",
            "sandbox_network_isolated")
    result = {key: value[key] for key in keys if key in value}
    summary = re.search(r"^Ran ([1-9][0-9]*) tests? in", str(value.get("stderr", "")) +
                        "\n" + str(value.get("stdout", "")), re.MULTILINE)
    if summary:
        result["test_count"] = int(summary[1])
    return result


def wire_summary(events):
    # Report facts, never prompts, patch, shell argv, raw tool output or
    # provider identities. Metering values are numeric or boolean.
    result = []
    for event in events:
        kind, data = event.get("event"), event.get("payload", {})
        if kind == "ContextCacheObserved":
            keys = ("cached_tokens", "prompt_tokens", "completion_tokens", "new_prefill_tokens",
                    "prompt_ms", "ttft_ms")
            row = {key: data[key] for key in keys
                   if key in data and (data[key] is None or type(data[key]) in (int, float))}
            timing = data.get("timings")
            if isinstance(timing, dict):
                row["native_timings"] = {key: timing[key] for key in
                    ("prompt_ms", "prompt_n", "predicted_ms", "predicted_n", "predicted_per_second", "cache_n")
                    if key in timing and type(timing[key]) in (int, float)}
        elif kind in {"ShellActionMapped", "ShellActionRejected"}:
            row = {key: diagnostic_text(data[key]) for key in ("operation", "recovery", "error_category")
                   if isinstance(data.get(key), str)}
        else:
            continue
        result.append({"event": kind, **row})
    return result


# A trial may receive data that happens to contain environment secrets, even
# from a disposable project. Only closed-set literals and bundled fixture
# filenames may appear as previews; never log arbitrary model-generated text.
_RESPONSE_LIMIT = 1024
_SAFE_COMMANDS = frozenset({
    "cat", "ls", "ls -l", "ls -la", "ls -a", "pwd", "read", "true", "false",
    "python", "python3", "echo", "script", "sh", "bash", "find .", "git status",
})
_COMMAND_HEADS = frozenset({
    "cat", "ls", "pwd", "read", "true", "false", "python", "python3",
    "echo", "printf", "find", "sed", "awk", "grep", "rg", "head", "tail",
    "sh", "bash", "git", "mv", "cp", "rm", "touch", "mkdir", "tee",
})
_SAFE_FINALS = frozenset({"", "OK", "Done", "done", "summary", "Fixed", "fixed"})
_FINISH_REASONS = frozenset({"stop", "length", "max_tokens", "tool_calls", "content_filter", "function_call"})


def response_summary(raw: str, fixture: dict[str, str], response_type: str) -> dict:
    """Summarize bounded adapter output without retaining arbitrary text."""
    if response_type == "final":
        # The provider's typed final is opaque text, not a shell envelope.
        result = {"adapter_type": response_type, "envelope": "not_applicable",
                  "content_chars": len(raw)}
        if raw in _SAFE_FINALS:
            result["literal_preview"] = raw
        return result
    result = {"adapter_type": response_type, "envelope": "invalid"}
    try:
        replacement = json.loads(raw)
    except (ValueError, RecursionError):
        replacement = None
    if (response_type == "shell" and isinstance(replacement, dict)
            and set(replacement) == {"type", "content"} and replacement["type"] == "replace"
            and isinstance(replacement["content"], str)):
        return {"adapter_type": response_type, "envelope": "replace",
                "content_chars": len(replacement["content"])}
    try:
        action = parse_shell_response(raw)
    except ShellFacadeError as exc:
        result["error_category"] = exc.category
        # An older/generic adapter might return bare commands instead.
        if raw in _SAFE_COMMANDS:
            result["literal_preview"] = raw
        return result
    if isinstance(action, ShellAction):
        result["envelope"] = "shell"
        content = action.arguments.get("argv", ["", "", action.command])[-1]
        # Preview only an exact closed-set literal or one fixed synthetic file.
        literals = _SAFE_COMMANDS | {
            f"{command} {name}" for name in fixture
            for command in ("cat", "head", "tail", "nl -ba")
        }
        head = content.split(maxsplit=1)
        result["command_head"] = head[0] if head and head[0] in _COMMAND_HEADS else "other"
        if content in literals:
            result["literal_preview"] = content
    else:
        result["envelope"] = "final"
        content = action
        if content in _SAFE_FINALS:
            result["literal_preview"] = content
    result["content_chars"] = len(content)
    return result


def source_effects(fixture: dict[str, str], result: dict) -> dict:
    # run_coding_trial returns the post-turn text for known source files only.
    # Compare privately; never retain source text, diff, or source digest.
    files = result.get("files")
    return {
        name: ("unavailable" if not isinstance(files, dict) or not isinstance(files.get(name), str)
               else "unchanged" if files[name] == text else "changed")
        for name, text in fixture.items() if not Path(name).name.startswith("test_")
    }


def run(endpoint: str, model: str, context_window: int, only: str | None = None, *, repeats: int = 1, extended: bool = False, provider: str = "openai-compatible") -> dict:
    endpoint = loopback_endpoint(endpoint)
    if type(repeats) is not int or not 1 <= repeats <= 20:
        raise ValueError("1..20 repeats required")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", model):
        raise ValueError("Pass the exact model ID advertised by the local server")
    if provider not in {"kitt-inference", "openai-compatible"}:
        raise ValueError("Unsupported benchmark provider")
    native = provider == "kitt-inference"
    transport = SingleModelTransport(endpoint, model)
    request = urllib.request.Request(f"{endpoint}/models")
    with transport(request, timeout=5, max_body_bytes=1024 * 1024) as response:
        listing = json.load(response)
    entries = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(entries, list):
        raise ValueError("Local server returned an invalid model listing")
    selected = next((entry for entry in entries if isinstance(entry, dict) and entry.get("id") == model), None)
    if selected is None:
        raise ValueError(f"Model {model!r} is not advertised; no model was loaded or switched")
    if selected.get("loaded") is False:
        raise ValueError(f"Model {model!r} is still loading; wait for the selected model to be ready")

    caps = set()
    if native:
        with transport(urllib.request.Request(f"{endpoint[:-3]}/props"), timeout=5, max_body_bytes=1024 * 1024) as response:
            props = json.load(response)
        if not isinstance(props, dict) or props.get("provider") != "kitt-inference" or props.get("loaded_model") != model:
            raise ValueError("Native Inference must advertise the exact loaded model")
        advertised = props.get("capabilities")
        if isinstance(advertised, list):
            caps = {c for c in advertised if isinstance(c, str) and len(c) <= 64}
        if not {"full_chat", "grammar", "json_schema"} <= caps:
            raise ValueError("Native benchmark requires full-chat grammar and JSON schema capabilities; "
                             f"advertised: {sorted(caps)}. Update Inference or explicitly select openai-compatible.")
    chat_stream = LLMClient.chat_stream
    model_timeline = []
    trial_started = trial_previous_end = None
    response_ordinals = {}
    current_fixture = {}

    def pinned_chat_stream(client, *args, **kwargs):
        profile = client.profile
        if (profile.model, profile.base_url, profile.protocol) != (model, endpoint, provider):
            transport.rejected += 1
            raise RuntimeError("Benchmark blocked an off-profile model client")
        nonlocal trial_previous_end
        start = time.perf_counter()
        status = "failed"
        preview = ""
        response_chars = 0
        digest = hashlib.sha256()
        response_types = set()
        finish_reason = None
        original_usage_callback = kwargs.get("usage_callback")

        # Preserve the production callback and metering, retaining only one
        # known finish reason. No extra requests or alternate execution path.
        def observed_usage(usage):
            nonlocal finish_reason
            reason = usage.get("finish_reason")
            if isinstance(reason, str):
                finish_reason = reason if reason in _FINISH_REASONS else "other"
            if original_usage_callback is not None:
                original_usage_callback(usage)

        if "usage_callback" in kwargs:
            kwargs["usage_callback"] = observed_usage
        try:
            for chunk in chat_stream(client, *args, **kwargs):
                if isinstance(chunk, str):
                    response_types.add("shell" if isinstance(chunk, ShellResponse) else
                                       "final" if isinstance(chunk, FinalResponse) else "text")
                    response_chars += len(chunk)
                    digest.update(chunk.encode("utf-8", errors="surrogatepass"))
                    if len(preview) < _RESPONSE_LIMIT:
                        preview += chunk[:_RESPONSE_LIMIT - len(preview)]
                yield chunk
            status = "complete"
        finally:
            end = time.perf_counter()
            # Keep the digest in memory only, scoped to the current fixture.
            # The ordinal reveals repetition without publishing a hash or
            # actual response text that might be sensitive.
            ordinal = response_ordinals.setdefault(digest.digest(), len(response_ordinals) + 1)
            response = {
                "response_chars": response_chars, "response_ordinal": ordinal,
                "finish_reason": finish_reason,
                "truncated": response_chars > _RESPONSE_LIMIT,
            }
            adapter_type = next(iter(response_types)) if len(response_types) == 1 else (
                "mixed" if response_types else "none")
            if response_chars <= _RESPONSE_LIMIT:
                response.update(response_summary(preview, current_fixture, adapter_type))
            else:
                response["adapter_type"] = adapter_type
            model_timeline.append({
                "start_ms": round((start - trial_started) * 1000, 2),
                "duration_ms": round((end - start) * 1000, 2),
                "gap_before_ms": None if trial_previous_end is None else
                    round(max(0, start - trial_previous_end) * 1000, 2),
                "status": status,
                "response": response,
            })
            trial_previous_end = end

    scenarios = {**SCENARIOS, **EXTENDED_SCENARIOS} if extended or only in EXTENDED_SCENARIOS else SCENARIOS
    rows = []
    with tempfile.TemporaryDirectory(prefix="kitt-small-model-e2e-") as private, patch.dict(
        os.environ,
        {
            "KITT_HOME": private,
            "KITT_CONTROL_CENTER_CONFIG": str(Path(private) / "overlay.json"),
            "KITT_DAEMON": "0",
            "KITT_SCHEDULER": "0",
            "KITT_MEMORY_AUTOSTART": "0", "KITT_AUTOPILOT_DELEGATE_NETWORK": "false",
            "KITT_PROVIDER_FAILOVER": "0",
        },
    ), patch.object(openai_chat, "secure_urlopen", transport), patch.object(
        kitt_inference, "secure_urlopen", transport,
    ), patch.object(local_server, "secure_urlopen", transport), patch.object(
        provider_client, "secure_urlopen", transport,
    ), patch.object(LLMClient, "warm_session_cache", _no_prewarm), patch.object(
        LLMClient, "chat_stream", pinned_chat_stream,
    ):
        trust = ProviderEndpointTrustStore()
        backend = "kitt-inference" if native else "local"
        trust.trust(backend, endpoint)
        profile = ModelProfile(
            backend=backend, protocol=provider, model=model, base_url=endpoint,
            context_window=context_window, max_output_tokens=1200, request_timeout_seconds=120,
            wire_format="shell", supports_tools=not native or "tools" in caps,
            supports_json=True, supports_grammar=native, think=False,
        )
        retry = RetryPolicy(RetryConfig(max_retries=0))
        with LLMClient(profile, endpoint_policy=trust, retry_policy=retry) as client:
            for repetition in range(repeats):
                for name, case in scenarios.items():
                    if only and name != only:
                        continue
                    started = transport.calls
                    http_started = transport.http_requests
                    rejected = transport.rejected
                    model_timeline.clear()
                    response_ordinals.clear()
                    current_fixture = case.fixture
                    trial_started = time.perf_counter()
                    trial_previous_end = None
                    result = run_coding_trial(
                        client, case.fixture, case.prompt, "Inspect the sources and make a minimal change.",
                        verify_before_final=case.verify_before_final,
                    )
                    calls = transport.calls - started
                    off_profile = transport.rejected - rejected
                    effects = source_effects(case.fixture, result)
                    passed = (result["validation_ok"] and calls > 0 and off_profile == 0
                              and result.get("validation_strong_network_isolated") is True
                              and result.get("unchanged_tests") is True
                              and result.get("unchanged_layout") is True
                              and "changed" in effects.values()
                              and "unavailable" not in effects.values())
                    rows.append({
                        "scenario": name, "repetition": repetition + 1,
                        "passed": passed,
                        "wire_model_calls": calls,
                        "wire_http_requests": transport.http_requests - http_started,
                        "model_timeline": list(model_timeline),
                        "runtime_direct_model_calls": result["model_calls"],
                        "blocked_off_profile_requests": off_profile,
                        "duration_ms": result["duration_ms"],
                        "verified_wall_ms": result.get("verified_wall_ms"),
                        "complete_measured_usage": (bool(result.get("complete_measured_usage", False))
                                                    and calls == result["model_calls"]),
                        "validation_strong_network_isolated": bool(result.get("validation_strong_network_isolated", False)),
                        "measured_prompt_tokens": result["measured_prompt_tokens"],
                        "measured_completion_tokens": result["measured_completion_tokens"],
                        "unchanged_tests": result["unchanged_tests"],
                        "unchanged_layout": result.get("unchanged_layout"),
                        "source_effects": effects,
                        "verify_before_final": case.verify_before_final,
                        "terminal_event": result["terminal_event"],
                        "terminal_error": diagnostic_text(result.get("terminal_error")),
                        "action_metrics": result.get("action_metrics", {}),
                        "policy_violations": result.get("policy_violations"),
                        "tool_observations": result.get("tool_observations", []),
                        "wire_observations": wire_summary(result.get("wire_observations", [])),
                        "initial_validation": validation_summary(result.get("initial_validation")),
                        "final_validation": validation_summary(result.get("validation")),
                        "last_completion_validation": validation_summary(result.get("completion_validation")),
                        "host_feedback_checks": result.get("completion_checks", result["completion_validation_runs"]),
                        "host_feedback_test_runs": result["completion_validation_runs"],
                        "recovery_observed": passed and result.get("completion_checks", result["completion_validation_runs"]) > 1,
                        "fixture_sha256": result["fixture_sha256"],
                        "trial_protocol_sha256": (
                            hashlib.sha256((result["trial_protocol_sha256"] + ":" + PREWARM_POLICY).encode()).hexdigest()
                            if result.get("trial_protocol_sha256") else None),
                    })
    return {
        "benchmark_schema": "kitt-small-model/2", "mode": "live", "model": model,
        "context_window": context_window, "repeats": repeats, "wire_format": "shell",
        "passed": bool(rows) and all(row["passed"] for row in rows),
        "completion_rate": sum(row["passed"] for row in rows) / len(rows) if rows else 0.0,
        "wire_model_calls": transport.calls, "wire_http_requests": transport.http_requests,
        "provider": provider, "scenarios": rows, "prewarm_policy": PREWARM_POLICY,
        "request_timeout_s": profile.request_timeout_seconds,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use an already-running local server")
    parser.add_argument("--model", required=True)
    parser.add_argument("--provider", choices=("openai-compatible", "kitt-inference"), default="openai-compatible")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--context-window", type=int, choices=(4096, 8192, 16384, 32768), default=8192)
    parser.add_argument("--only", choices=tuple({**SCENARIOS, **EXTENDED_SCENARIOS}))
    parser.add_argument("--extended", action="store_true", help="Include exact symbol and dependency-impact fixtures")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeats", type=int, choices=range(1, 21), default=1)
    parser.add_argument("--model-sha256", help="Operator-verified checkpoint SHA-256 (all shards if applicable)")
    parser.add_argument("--environment-id", help="Same non-secret hardware/runtime/settings fingerprint for both arms")
    parser.add_argument("--cache-condition", choices=("cold", "warm", "uncontrolled"), default="uncontrolled",
                        help="Declared cache condition; benchmark does not reset the server")
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("Pass --live to run against the selected endpoint")
    try:
        if args.model_sha256 and not re.fullmatch(r"[0-9a-f]{64}", args.model_sha256):
            raise ValueError("model SHA-256 must be lowercase hexadecimal")
        if args.environment_id and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", args.environment_id):
            raise ValueError("environment ID must be a short, non-secret identifier")
        report = run(args.base_url, args.model, args.context_window, args.only, repeats=args.repeats, extended=args.extended, provider=args.provider)
        report.update(model_sha256=args.model_sha256, environment_id=args.environment_id,
                      cache_condition=args.cache_condition, identity_scope="operator_declared")
        encoded = json.dumps(report, indent=2) + "\n"
        if args.output is not None:
            atomic_write_secure(args.output, encoded)
    except (OSError, RuntimeError, ValueError) as exc:
        detail = diagnostic_text(exc)
        print(f"Small-model benchmark unavailable: {detail}", file=sys.stderr)
        if args.output is not None:
            try:
                atomic_write_secure(args.output, json.dumps({
                    "benchmark_schema": "kitt-small-model/2", "mode": "live",
                    "provider": args.provider, "passed": False, "status": "unavailable",
                    "error": detail, "scenarios": [],
                }, indent=2) + "\n")
            except OSError:
                print("Unable to write failure report", file=sys.stderr)
        return 2
    print(encoded, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
