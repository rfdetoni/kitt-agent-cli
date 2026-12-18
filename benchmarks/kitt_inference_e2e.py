"""Controlled/live benchmark runner for KITT Inference (no hardcoded endpoint)."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.rustingstrata_e2e import cache_extension_checks

FIXTURES: Dict[str, Dict[str, str]] = {
    "coding": {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "stats.py": "from calc import add\ndef doubled_sum(a, b):\n    return add(a, b)\n",
        "test_calc.py": "import unittest\nfrom calc import add\nclass Tests(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        "test_stats.py": "import unittest\nfrom stats import doubled_sum\nclass Tests(unittest.TestCase):\n    def test_double(self):\n        self.assertEqual(doubled_sum(2, 3), 10)\n",
    },
    "string_norm": {
        "string_norm.py": (
            "def normalize_slug(text: str, sep: str = '-') -> str:\n"
            "    return text.strip().replace(' ', sep)\n"
        ),
        "test_string_norm.py": (
            "import unittest\nfrom string_norm import normalize_slug\n"
            "class Tests(unittest.TestCase):\n"
            "    def test_repeated_separators(self):\n"
            "        self.assertEqual(normalize_slug('a---b  c', '-'), 'a-b-c')\n"
            "    def test_negative_empty(self):\n"
            "        self.assertEqual(normalize_slug('---', '-'), '')\n"
        ),
    },
    "unseen_task": {
        "bounds.py": "def clamp(val: int, low: int, high: int) -> int:\n    return val\n",
        "test_bounds.py": (
            "import unittest\nfrom bounds import clamp\n"
            "class Tests(unittest.TestCase):\n"
            "    def test_clamp(self):\n"
            "        self.assertEqual(clamp(-5, 0, 10), 0)\n"
            "        self.assertEqual(clamp(15, 0, 10), 10)\n"
            "        self.assertEqual(clamp(4, 0, 10), 4)\n"
        ),
    },
}


def run_fixture_smoke() -> Dict[str, Any]:
    """Run offline fixture & cache-check smoke verification without GPU or network."""
    import re
    import subprocess

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="kitt-inf-fixture-") as tmp:
        ws = Path(tmp)
        for group, files in FIXTURES.items():
            sub = ws / group
            sub.mkdir(parents=True, exist_ok=True)
            for fname, content in files.items():
                (sub / fname).write_text(content, encoding="utf-8")

        # Verify negative failure on unfixed string_norm, then apply clean fix and prove pass
        sn_dir = ws / "string_norm"
        fail_proc = subprocess.run(
            [sys.executable, "-m", "unittest", "-q", "test_string_norm"],
            cwd=str(sn_dir), capture_output=True, text=True, check=False,
        )
        (sn_dir / "string_norm.py").write_text(
            "import re\n"
            "def normalize_slug(text: str, sep: str = '-') -> str:\n"
            "    parts = [p for p in re.split(r'[\\s' + re.escape(sep) + r']+', text.strip()) if p]\n"
            "    return sep.join(parts)\n",
            encoding="utf-8",
        )
        pass_proc = subprocess.run(
            [sys.executable, "-m", "unittest", "-q", "test_string_norm"],
            cwd=str(sn_dir), capture_output=True, text=True, check=False,
        )

    # Verify cache_extension_checks requires genuine continuation reuse + rejects early divergence
    good_rows = [
        {"usage": {"prompt_tokens": 200, "prompt_tokens_details": {"cached_tokens": 0}}},
        {"usage": {"prompt_tokens": 300, "prompt_tokens_details": {"cached_tokens": 195}}},
    ]
    bad_rows = [
        {"usage": {"prompt_tokens": 200, "prompt_tokens_details": {"cached_tokens": 0}}},
        {"usage": {"prompt_tokens": 300, "prompt_tokens_details": {"cached_tokens": 1}}},
    ]
    good_checks = cache_extension_checks(good_rows)
    bad_checks = cache_extension_checks(bad_rows)

    return {
        "mode": "fixture_offline",
        "elapsed_s": round(time.monotonic() - started, 4),
        "string_norm_negative_failed_before_fix": fail_proc.returncode != 0,
        "string_norm_passed_after_fix": pass_proc.returncode == 0,
        "cache_check_good_passed": bool(good_checks and good_checks[0]["passed"]),
        "cache_check_bad_rejected": bool(bad_checks and not bad_checks[0]["passed"]),
        "measured_on_real_gpu": False,
        "passed": (
            fail_proc.returncode != 0
            and pass_proc.returncode == 0
            and bool(good_checks and good_checks[0]["passed"])
            and bool(bad_checks and not bad_checks[0]["passed"])
        ),
    }


def run_live(
    *,
    server_name: Optional[str],
    url: Optional[str],
    model: Optional[str],
    only: Optional[str],
    context_window: int,
    ca_file: Optional[str],
    expected_server_id: Optional[str],
) -> Dict[str, Any]:
    """Run live benchmark against an explicitly selected, authorized KITT Inference server."""
    from kitt.adapters.providers.auth import ProviderAuthService
    from kitt.adapters.providers.backends.kitt_inference import KittInferenceAdapter
    from kitt.adapters.providers.endpoint_security import (
        ProviderEndpointTrustStore,
        inference_endpoint_origin,
        resolve_endpoint_credential,
    )
    from kitt.adapters.providers.inference_registry import InferenceRegistry

    registry = InferenceRegistry()
    trust_store = ProviderEndpointTrustStore()
    auth = ProviderAuthService()
    adapter = KittInferenceAdapter()

    if server_name:
        entry = registry.get_server(server_name)
        if not entry:
            raise SystemExit(f"Unknown registered server {server_name!r}")
        origin = entry["origin"]
        ca_file = ca_file or entry.get("ca_file")
        expected_server_id = expected_server_id or entry.get("server_id")
        cred_ref = entry.get("credential_ref")
    elif url:
        origin = inference_endpoint_origin(url)
        cred_ref = None
    else:
        raise SystemExit("Live mode requires explicit --server <alias> or --url <origin>")

    api_key = resolve_endpoint_credential(
        auth, "kitt-inference", origin, credential_ref=cred_ref, policy=trust_store
    )
    props = adapter.probe_props(
        origin, api_key=api_key, ca_file=ca_file, expected_server_id=expected_server_id, force=True
    )
    target_model = model or props.loaded_model
    if not target_model:
        raise SystemExit("Live mode requires --model or an already loaded model on server")

    # Record client requested context_window separately from server reported context_window.
    report: Dict[str, Any] = {
        "mode": "live",
        "origin": origin,
        "server_id": props.server_id,
        "boot_id": props.boot_id,
        "model": target_model,
        "model_fingerprint": props.model_fingerprint,
        "client_context_window": int(context_window),
        "server_context_window": props.context_window,
        "only": only or "all",
        "passed": False,
    }
    return report


def run_synthetic_round_profile(rounds: tuple[int, ...] = (10, 50, 200)) -> Dict[str, Any]:
    """Profile client-side copy, full vs delta serialization, and prefix divergence checks."""
    from kitt.domain.context_projection import first_divergent_message_index

    profiles: List[Dict[str, Any]] = []
    for n in rounds:
        history: List[Dict[str, str]] = [{"role": "system", "content": "sys-prompt"}]
        for idx in range(int(n)):
            history.append({"role": "user", "content": f"round-{idx:03d} query " + ("x" * 160)})
            history.append({"role": "assistant", "content": f"round-{idx:03d} reply " + ("y" * 200)})
        delta = history[-2:]
        previous = history[:-2]

        t0 = time.perf_counter()
        copied = [dict(msg) for msg in history]
        copy_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        full_bytes = json.dumps(copied, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        serialize_full_ms = (time.perf_counter() - t1) * 1000.0

        delta_bytes = json.dumps(delta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        t2 = time.perf_counter()
        div_idx = first_divergent_message_index(previous, copied)
        divergence_check_ms = (time.perf_counter() - t2) * 1000.0

        profiles.append(
            {
                "rounds": int(n),
                "messages": len(history),
                "copy_ms": round(copy_ms, 4),
                "serialize_full_ms": round(serialize_full_ms, 4),
                "serialize_full_bytes": len(full_bytes),
                "serialize_delta_bytes": len(delta_bytes),
                "delta_ratio": round(len(delta_bytes) / max(1, len(full_bytes)), 4),
                "divergence_check_ms": round(divergence_check_ms, 4),
                "divergent_index": div_idx,
            }
        )
    return {
        "measured_on_real_gpu": False,
        "profiles": profiles,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run against explicit authorized live server")
    parser.add_argument("--fixture", action="store_true", help="Run offline fixture verification")
    parser.add_argument("--profile", action="store_true", help="Include synthetic 10/50/200 round profile")
    parser.add_argument("--server", default=None, help="Registered server alias")
    parser.add_argument("--url", default=None, help="Explicit KITT Inference origin URL")
    parser.add_argument("--model", default=None, help="Explicit model ID")
    parser.add_argument("--ca-file", default=None, help="Private CA PEM path")
    parser.add_argument("--expected-server-id", default=None, help="Expected server_id UUID")
    parser.add_argument("--only", choices=["coding", "compaction", "string_norm", "unseen_task"], default=None)
    parser.add_argument("--context-window", type=int, default=65536)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    if args.live:
        result = run_live(
            server_name=args.server,
            url=args.url,
            model=args.model,
            only=args.only,
            context_window=args.context_window,
            ca_file=args.ca_file,
            expected_server_id=args.expected_server_id,
        )
    elif args.profile and not args.fixture:
        result = {"mode": "profile_offline", "passed": True, "synthetic_profile": run_synthetic_round_profile()}
    else:
        result = run_fixture_smoke()

    if args.profile and "synthetic_profile" not in result:
        result["synthetic_profile"] = run_synthetic_round_profile()

    encoded = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    return 0 if result.get("passed", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
