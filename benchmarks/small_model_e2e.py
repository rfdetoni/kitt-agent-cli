"""Run the coding-trial harness against one explicitly selected local model."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import NamedTuple
from unittest.mock import patch
import urllib.parse
import urllib.request

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kitt.adapters.providers.backends import kitt_inference, openai_chat
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
from kitt.adapters.providers.http_security import secure_urlopen
from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
from kitt.composition.learn import run_coding_trial
from kitt.domain.entities import ModelProfile
from kitt.security.credentials import atomic_write_secure


class Scenario(NamedTuple):
    prompt: str
    fixture: dict[str, str]
    verify_before_final: bool = False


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
        verify_before_final=True,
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
        verify_before_final=True,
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

    def __init__(self, endpoint: str, model: str, *, native: bool = False):
        self.endpoint = endpoint
        self.model = model
        self.native = native
        self.calls = 0
        self.http_requests = 0
        self.rejected = 0

    def __call__(self, request: urllib.request.Request, **kwargs):
        method = request.get_method()
        url = request.full_url
        if request.has_header("Authorization"):
            self.rejected += 1
            raise RuntimeError("Credentials are not allowed in the local benchmark")
        if method == "POST" and url == f"{self.endpoint}/chat/completions":
            if json.loads(request.data).get("model") == self.model:
                self.calls += 1
                self.http_requests += 1
                return secure_urlopen(request, local_only=True, **kwargs)
        elif method == "GET" and (
            url == f"{self.endpoint}/models"
            or (self.native and url in {f"{self.endpoint[:-3]}/props", f"{self.endpoint}/status"})
        ):
            self.http_requests += 1
            return secure_urlopen(request, local_only=True, **kwargs)
        self.rejected += 1
        raise RuntimeError("Benchmark blocked an off-profile provider request")


def run(endpoint: str, model: str, context_window: int, only: str | None = None, *, repeats: int = 1, extended: bool = False, provider: str = "openai-compatible") -> dict:
    endpoint = loopback_endpoint(endpoint)
    if type(repeats) is not int or not 1 <= repeats <= 20:
        raise ValueError("1..20 repeats required")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", model):
        raise ValueError("Pass the exact model ID advertised by the local server")
    if provider not in {"kitt-inference", "openai-compatible"}:
        raise ValueError("Unsupported benchmark provider")
    native = provider == "kitt-inference"
    transport = SingleModelTransport(endpoint, model, native=native)
    request = urllib.request.Request(f"{endpoint}/models")
    with transport(request, timeout=5, max_body_bytes=1024 * 1024) as response:
        listing = json.load(response)
    entries = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(entries, list):
        raise ValueError("Local server returned an invalid model listing")
    if not any(isinstance(entry, dict) and entry.get("id") == model for entry in entries):
        raise ValueError(f"Model {model!r} is not advertised; no model was loaded or switched")

    caps = set()
    if native:
        with transport(urllib.request.Request(f"{endpoint[:-3]}/props"), timeout=5, max_body_bytes=1024 * 1024) as response:
            props = json.load(response)
        if props.get("provider") != "kitt-inference" or props.get("loaded_model") != model:
            raise ValueError("Native Inference must advertise the exact loaded model")
        caps = set(props.get("capabilities", ()))
        if not {"full_chat", "grammar", "json_schema"} <= caps:
            raise ValueError("Native benchmark requires full-chat grammar and JSON schema capabilities")
    chat_stream = LLMClient.chat_stream

    def pinned_chat_stream(client, *args, **kwargs):
        profile = client.profile
        if (profile.model, profile.base_url, profile.protocol) != (model, endpoint, provider):
            transport.rejected += 1
            raise RuntimeError("Benchmark blocked an off-profile model client")
        return chat_stream(client, *args, **kwargs)

    scenarios = {**SCENARIOS, **EXTENDED_SCENARIOS} if extended or only in EXTENDED_SCENARIOS else SCENARIOS
    rows = []
    with tempfile.TemporaryDirectory(prefix="kitt-small-model-e2e-") as private, patch.dict(
        os.environ,
        {
            "KITT_HOME": private,
            "KITT_CONTROL_CENTER_CONFIG": str(Path(private) / "overlay.json"),
            "KITT_DAEMON": "0",
            "KITT_SCHEDULER": "0",
            "KITT_MEMORY_AUTOSTART": "0",
            "KITT_PROVIDER_FAILOVER": "0",
        },
    ), patch.object(openai_chat, "secure_urlopen", transport), patch.object(
        kitt_inference, "secure_urlopen", transport,
    ), patch.object(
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
                    rejected = transport.rejected
                    result = run_coding_trial(
                        client, case.fixture, case.prompt, "Inspect the sources and make a minimal change.",
                        verify_before_final=case.verify_before_final,
                    )
                    calls = transport.calls - started
                    off_profile = transport.rejected - rejected
                    passed = result["validation_ok"] and calls > 0 and off_profile == 0
                    rows.append({
                        "scenario": name, "repetition": repetition + 1,
                        "passed": passed,
                        "wire_model_calls": calls,
                        "runtime_direct_model_calls": result["model_calls"],
                        "blocked_off_profile_requests": off_profile,
                        "duration_ms": result["duration_ms"],
                        "verified_wall_ms": result.get("verified_wall_ms"),
                        "complete_measured_usage": bool(result.get("complete_measured_usage", False)),
                        "validation_strong_network_isolated": bool(result.get("validation_strong_network_isolated", False)),
                        "measured_prompt_tokens": result["measured_prompt_tokens"],
                        "measured_completion_tokens": result["measured_completion_tokens"],
                        "unchanged_tests": result["unchanged_tests"],
                        "terminal_event": result["terminal_event"],
                        "host_feedback_checks": result["completion_validation_runs"],
                        "recovery_observed": passed and result["completion_validation_runs"] > 1,
                        "fixture_sha256": result["fixture_sha256"],
                        "trial_protocol_sha256": result.get("trial_protocol_sha256"),
                    })
    return {
        "benchmark_schema": "kitt-small-model/2", "mode": "live", "model": model,
        "context_window": context_window, "repeats": repeats, "wire_format": "shell",
        "passed": bool(rows) and all(row["passed"] for row in rows),
        "completion_rate": sum(row["passed"] for row in rows) / len(rows) if rows else 0.0,
        "wire_model_calls": transport.calls, "wire_http_requests": transport.http_requests,
        "provider": provider, "scenarios": rows,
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
        print(f"Small-model benchmark unavailable: {exc}", file=sys.stderr)
        return 2
    print(encoded, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
