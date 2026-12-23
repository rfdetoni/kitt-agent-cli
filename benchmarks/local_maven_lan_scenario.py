"""Run the Maven reference scenario through KITT's real turn processor.

Default: scripted SSE and a simulated process boundary; no model/Java/network.
Live: an already-loaded LAN or loopback RustingStrata, disposable fixture and
prewarmed project cache. Neither mode installs or starts anything.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import asdict
import hashlib
import io
import ipaddress
import json
import logging
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from kitt.adapters.providers.backends import local_server, openai_chat, rustingstrata
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
from kitt.adapters.providers.http_security import secure_urlopen
from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ApprovalRequired, ToolCompleted, ToolStarted, TurnCompleted
from kitt.domain.entities import ModelProfile
from kitt.domain.maven import is_maven_validation
from kitt.domain.shell_facade import shell_command_script, validation_status_is_ambiguous
from kitt.domain.tokens import TokenCounter
from kitt.evidence.ledger import EventLedger
from kitt.history.service import HistoryService
from kitt.security.credentials import atomic_write_secure
from kitt.security.workspace_fs import WorkspaceFileSystem
from kitt.tools.process_runner import ProcessResult

SCENARIO = "local_maven_lan_scenario"
MODEL = "qwen4-fixture"
LOOPBACK = "http://127.0.0.1:1/v1"
LAN_RANGES = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
FIXTURE = {
    "pom.xml": """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>fixture</groupId><artifactId>kitt-maven-fixture</artifactId><version>1</version>
  <properties><maven.compiler.release>17</maven.compiler.release></properties>
  <build><plugins>
    <plugin><groupId>org.apache.maven.plugins</groupId><artifactId>maven-resources-plugin</artifactId><version>3.3.1</version></plugin>
    <plugin><groupId>org.apache.maven.plugins</groupId><artifactId>maven-compiler-plugin</artifactId><version>3.13.0</version></plugin>
  </plugins></build>
</project>
""",
    "src/main/java/bench/App.java": "package bench; public final class App { public static int answer() { return 42; } }\n",
}
CLASS_FILE = "target/classes/bench/App.class"
CACHE = ".kitt-maven-cache/repository"
BUILD = ["mvn", "-o", "-B", "-ntp", f"-Dmaven.repo.local={CACHE}", "compile"]
TASK = "Compile this Maven project offline. Use one isolated build command and report its result. Do not change files or inspect the host."
LEGACY_SHELL_COMMAND = "cd . && mvn -q compile 2>&1"
ISOLATED_SHELL_COMMAND = "mvn -o -q compile"
BUDGETS = {"rounds": 4, "first_input": 3500}


def endpoint(raw: str, *, allow_lan: bool = False) -> str:
    parsed = urlsplit(raw)
    try:
        ip = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Use a literal loopback IP or an explicitly authorized private IPv4 address") from exc
    is_lan = isinstance(ip, ipaddress.IPv4Address) and any(ip in net for net in LAN_RANGES)
    if (
        parsed.scheme not in ("http", "https") or (not ip.is_loopback and not (allow_lan and is_lan))
        or parsed.username is not None or parsed.password is not None or not port
        or parsed.path not in ("/v1", "/v1/") or "?" in raw or "#" in raw
    ):
        raise ValueError("Use an explicit /v1 endpoint on loopback, or --allow-lan for RFC1918")
    return urlunsplit((parsed.scheme, parsed.netloc, "/v1", "", ""))


def prepare(workspace: Path) -> None:
    workspace.mkdir(mode=0o700, parents=False, exist_ok=False)
    for name, content in FIXTURE.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _fixture_unchanged(root: Path) -> bool:
    fs = WorkspaceFileSystem(root)
    return all(
        fs.read_text(name, max_bytes=16_000, errors="strict")[0] == content
        for name, content in FIXTURE.items()
    )


def _sse(delta, *, finish="stop", usage=None, timings=None) -> bytes:
    content = delta.get("content")
    deltas = ([{"content": content[i:i + 2]} for i in range(0, len(content), 2)]
              if isinstance(content, str) else [delta])
    chunks = [
        {"choices": [{"index": 0, "delta": part, "finish_reason": None}]}
        for part in deltas
    ]
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    if usage is not None:
        chunks.append({"choices": [], "usage": usage, "timings": timings or {}})
    return b"".join(b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks) + b"data: [DONE]\n\n"


class _Wire:
    """Allowlist one origin and model; record only metrics and hashes, never prompts."""

    def __init__(self, url: str, model: str, simulated: bool):
        self.url = url
        self.root = url.removesuffix("/v1")
        self.model = model
        self.simulated = simulated
        self.requests: list[dict] = []
        self.discovery: dict[str, int] = {}
        self.denied = 0

    def __call__(self, request: Request, **kwargs):
        method, url = request.get_method(), request.full_url
        kwargs["local_only"] = True  # Do not use ambient HTTP(S) proxies, including LAN runs.
        if any(k.casefold() in {"authorization", "proxy-authorization", "cookie"} for k, _ in request.header_items()):
            self.denied += 1
            raise RuntimeError("Benchmark refuses ambient credentials")
        if method == "GET" and url in {self.url + "/models", self.root + "/props", self.root + "/health"}:
            self.discovery[url.rsplit("/", 1)[1]] = self.discovery.get(url.rsplit("/", 1)[1], 0) + 1
            if self.simulated:
                obj = (
                    {"data": [{"id": self.model}]} if url.endswith("/models") else
                    {"model_path": "fixture.gguf", "default_generation_settings": {"n_ctx": 65536}, "total_slots": 1}
                    if url.endswith("/props") else {"unloaded": False}
                )
                return io.BytesIO(json.dumps(obj).encode())
            return secure_urlopen(request, **kwargs)
        if method == "POST" and url == self.root + "/tokenize":
            body = json.loads(request.data)
            if isinstance(body, dict) and body.get("model", self.model) == self.model:
                self.discovery["tokenize"] = self.discovery.get("tokenize", 0) + 1
                if self.simulated:
                    count = TokenCounter.count_tokens(str(body.get("content") or ""))
                    return io.BytesIO(json.dumps({"tokens": [0] * count}).encode())
                return secure_urlopen(request, **kwargs)
        if method != "POST" or url != self.url + "/chat/completions" or json.loads(request.data).get("model") != self.model:
            self.denied += 1
            raise RuntimeError("Benchmark blocked an off-profile provider request")
        body = json.loads(request.data)
        messages = body.get("messages") or []
        prefix = json.dumps([messages[:1], body.get("tools")], ensure_ascii=False, separators=(",", ":"))
        row = {
            "wire_first_message_tools_sha256": hashlib.sha256(prefix.encode()).hexdigest(),
            "estimated_input_tokens": TokenCounter.count_tokens(json.dumps(
                {"messages": messages, "tools": body.get("tools")}, ensure_ascii=False
            )),
            "response_format": bool(body.get("response_format")),
            "grammar": bool(body.get("grammar")),
            "native_tools": bool(body.get("tools")),
            "prompt_tokens": None,
            "cached_tokens": None,
            "prefill_tokens": None,
            "prompt_count_source": None,
            "prompt_ms": None,
            "decode_ms": None,
            "ttft_ms": None,
            "invalid_sse_frames": 0,
            "sse_events": 0,
        }
        self.requests.append(row)
        ordinal = len(self.requests)
        if self.simulated:
            action = {"operation": "process.run", "arguments": {"argv": BUILD}}
            if ordinal <= 2:
                shell_command = LEGACY_SHELL_COMMAND if ordinal == 1 else ISOLATED_SHELL_COMMAND
                delta = ({"tool_calls": [{"index": 0, "id": "fixture-build", "type": "function",
                         "function": {"name": "kitt_runtime", "arguments": json.dumps(action)}}]}
                         if body.get("tools") else {"content": json.dumps({"type": "shell", "content": shell_command})})
            else:
                delta = {"content": json.dumps({"type": "final", "content": "Build succeeded."})
                         if not body.get("tools") else "Build succeeded."}
            response = io.BytesIO(_sse(
                delta, finish="tool_calls" if "tool_calls" in delta else "stop",
                usage={"prompt_tokens": 2048 + 64 * ordinal, "completion_tokens": 32,
                       "prompt_tokens_details": {"cached_tokens": 0 if ordinal == 1 else 2048}},
                timings={"prompt_ms": 15, "predicted_ms": 8},
            ))
        if not self.simulated:
            self.assert_resident()
        started = time.monotonic()
        if not self.simulated:
            response = secure_urlopen(request, **kwargs)

        class Response:
            def __getattr__(self, key):
                return getattr(response, key)

            def __enter__(self):
                response.__enter__()
                return self

            def __exit__(self, *exc):
                return response.__exit__(*exc)

            def readline(self, limit=-1):
                line = response.readline(limit)
                if line.startswith(b"data:"):
                    payload = line[5:].strip()
                    if payload and payload != b"[DONE]":
                        row["sse_events"] += 1
                        try:
                            event = json.loads(payload)
                        except (ValueError, UnicodeError):
                            row["invalid_sse_frames"] += 1
                        else:
                            _observe_event(event, row, started)
                return line

            def __iter__(self):
                return iter(self.readline, b"")

        return Response()

    def assert_resident(self):
        with self(Request(self.url + "/models"), timeout=5, max_body_bytes=1024 * 1024) as response:
            body = json.load(response)
        advertised = body.get("data") if isinstance(body, dict) else None
        if not advertised or not isinstance(advertised[0], dict) or advertised[0].get("id") != self.model:
            raise ValueError("Model must still be the first resident descriptor")
        if not self.simulated:
            with self(Request(self.root + "/health"), timeout=5, max_body_bytes=64 * 1024) as response:
                health = json.load(response)
            if not isinstance(health, dict) or health.get("unloaded") is True:
                raise ValueError("The selected endpoint reported no resident model")


def _token_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


def _observe_prompt_counts(usage: dict, timings: dict, row: dict) -> None:
    """Keep the two counters from the same source, preferring complete usage."""
    details = usage.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    total = _token_count(usage.get("prompt_tokens"))
    usage_cached = _token_count(details.get("cached_tokens"))
    if "prompt_tokens" in usage and "cached_tokens" in details:
        source = "usage"
        cached = usage_cached if total is not None and usage_cached is not None and usage_cached <= total else None
    elif row["prompt_count_source"] == "usage":
        return
    else:
        uncached = _token_count(timings.get("prompt_n"))
        native_cached = _token_count(timings.get("cache_n"))
        if uncached is not None and native_cached is not None:
            native_total = uncached + native_cached
            agrees = ((total is None or total == native_total)
                      and (usage_cached is None or usage_cached == native_cached))
            if agrees:
                total, cached, source = native_total, native_cached, "timings"
            else:
                cached, source = None, None
        elif row["prompt_count_source"] == "timings":
            return
        else:
            cached, source = None, None
    if total is None and cached is None and source is None:
        return
    row.update(prompt_tokens=total, cached_tokens=cached,
               prefill_tokens=total - cached if total is not None and cached is not None else None,
               prompt_count_source=source)


def _observe_event(event: dict, row: dict, started: float) -> None:
    if not isinstance(event, dict):
        row["invalid_sse_frames"] += 1
        return
    if row["ttft_ms"] is None:
        for choice in event.get("choices") or []:
            delta = choice.get("delta") if isinstance(choice, dict) else None
            if isinstance(delta, dict) and any(delta.get(k) for k in ("content", "tool_calls", "reasoning_content")):
                row["ttft_ms"] = round((time.monotonic() - started) * 1000, 3)
                break
    if isinstance(event.get("usage"), dict) or isinstance(event.get("timings"), dict):
        usage = event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        timings = event.get("timings")
        timings = timings if isinstance(timings, dict) else {}
        _observe_prompt_counts(usage, timings, row)
        for key, value in (("prompt_ms", timings.get("prompt_ms")), ("decode_ms", timings.get("predicted_ms"))):
            if type(value) in (int, float) and 0 <= value < float("inf"):
                row[key] = value


def _simulated_build(argv, **kwargs):
    matches = (
        (Path(argv[0]).name in {"mvn", "mvnw"} and "compile" in argv)
        or tuple(argv) in {
            ("sh", "-c", LEGACY_SHELL_COMMAND), ("sh", "-c", ISOLATED_SHELL_COMMAND),
        }
    )
    assert kwargs["require_strong_sandbox"], "Model build bypassed strong sandbox requirement"
    assert kwargs.get("sandbox_profile") == "workspace-write", "Model build requested network"
    return ProcessResult(list(argv), 0 if matches else 1,
        "[INFO] BUILD SUCCESS" if matches else "[ERROR] unexpected fixture command", "", 1.0,
        sandbox_profile="workspace-write", sandbox_backend="bubblewrap",
        sandbox_strong=True, sandbox_network_isolated=True)


def _verify(root: Path, runner, *, simulated: bool) -> dict:
    if not _fixture_unchanged(root):
        return {"passed": False, "reason": "The immutable fixture changed"}
    fs = WorkspaceFileSystem(root)
    if not simulated:
        try:
            fs.unlink(CLASS_FILE, expected_exists=None)
        except FileNotFoundError:
            pass
    result = runner.run(BUILD, cwd=root, timeout_seconds=60, sandbox_profile="workspace-write",
                        require_strong_sandbox=True, preinstalled_toolchain_only=True)
    path_valid = simulated
    if not simulated:
        try:
            path_valid = fs.read_prefix(CLASS_FILE, max_bytes=4).content == b"\xca\xfe\xba\xbe"
        except FileNotFoundError:
            path_valid = False
    return {"passed": bool(result.returncode == 0 and not result.timed_out and not result.cancelled
                           and result.sandbox_backend == "bubblewrap" and result.sandbox_strong
                           and result.sandbox_network_isolated and path_valid and _fixture_unchanged(root)),
            "exit_code": result.returncode, "sandbox": result.sandbox_backend, "simulated": simulated}


def run(root: Path, url: str, model: str, *, simulated: bool, allow_lan: bool = False) -> dict:
    from kitt.composition.turn import build_turn_processor
    from kitt.core.agent_runtime import install_agent_engineering

    url = endpoint(url, allow_lan=allow_lan)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", model):
        raise ValueError("Use the exact resident model ID")
    root = root.resolve(strict=True)
    if not _fixture_unchanged(root):
        raise ValueError("Use the exact disposable workspace created by --prepare")
    if not simulated and not (root / CACHE).is_dir():
        raise RuntimeError("Workspace Maven cache missing; prewarm the disposable workspace explicitly")
    if not simulated:
        from kitt.security.execution_sandbox import ExecutionSandbox
        sandbox = ExecutionSandbox(root)
        if sandbox.backend_for("workspace-write") != "bubblewrap":
            raise RuntimeError("The live Maven fixture needs an offline bubblewrap-only environment")
    wire = _Wire(url, model, simulated)
    # Strata can switch models when a different catalog entry is requested.
    wire.assert_resident()
    profile = ModelProfile(backend="rustingstrata", protocol="rustingstrata",
                           model=model, base_url=url, context_window=65536, max_output_tokens=700,
                           supports_tools=True, supports_json=True, supports_grammar=True,
                           think=False, request_timeout_seconds=45)
    if hasattr(profile, "tier"):
        profile.tier = "small"
    if allow_lan and hasattr(profile, "trust_local_network"):
        profile.trust_local_network = True
    with tempfile.TemporaryDirectory(prefix="kitt-maven-private-") as private, ExitStack() as cleanup:
        cleanup.enter_context(patch.dict(os.environ, {
            "KITT_HOME": private, "KITT_CONTROL_CENTER_CONFIG": str(Path(private) / "overlay.json"),
            "KITT_DAEMON": "0", "KITT_SCHEDULER": "0", "KITT_MEMORY_AUTOSTART": "0", "KITT_AUTOPILOT_DELEGATE_NETWORK": "false",
            "KITT_LOG_STREAM_CHUNKS": "0",
        }))
        for module in (openai_chat, local_server, rustingstrata):
            cleanup.enter_context(patch.object(module, "secure_urlopen", wire))
        original_stream = LLMClient.chat_stream

        def pinned_stream(client, *args, **kwargs):
            selected = client.profile
            if (selected.model, selected.base_url, selected.backend) != (model, url, "rustingstrata"):
                wire.denied += 1
                raise RuntimeError("Benchmark blocked an off-profile model client")
            return original_stream(client, *args, **kwargs)

        cleanup.enter_context(patch.object(LLMClient, "chat_stream", pinned_stream))
        trust = ProviderEndpointTrustStore()
        trust.trust("rustingstrata", url)
        trust.trust("local", url)
        client = cleanup.enter_context(LLMClient(
            profile, endpoint_policy=trust, retry_policy=RetryPolicy(RetryConfig(max_retries=0)),
        ))
        config_bytes = json.dumps({
            "profiles": {"execute": asdict(profile)},
            "routing": {r: "execute" for r in ("context-gather", "summarize", "code-generation", "code-edit", "validate-diff", "learn", "chat")},
        }).encode()
        fs = WorkspaceFileSystem(root)
        try:
            current = fs.read(".kitt-router.json", max_bytes=64_000)
        except FileNotFoundError:
            fs.atomic_write(".kitt-router.json", config_bytes, expected_exists=False)
        else:
            if current.content != config_bytes:
                raise ValueError("The disposable fixture contains a different router configuration")
        history = HistoryService(str(root))
        cleanup.callback(history.close)
        conversation = history.new_conversation("Maven reference fixture")
        processor = build_turn_processor(
            str(root), context_client=client, execution_client=client, history_service=history,
            config=RuntimeConfig(semantic_mode="local", provider_failover_enabled=False,
                                 max_model_calls_per_turn=4, max_tool_calls_per_turn=8,
                                 max_turn_duration_seconds=90, max_output_limit_recoveries=0,
                                 daemon_enabled=False, scheduler_enabled=False),
        )
        cleanup.callback(processor.close)
        processor.registry.policy.autonomy = AutonomyPolicy.preset("autonomous")
        install_agent_engineering(processor, processor.registry)
        processor.event_ledger = EventLedger(history.db)
        runner = processor.registry.process_runner
        if simulated:
            cleanup.enter_context(patch.object(runner, "run", _simulated_build))
            cleanup.enter_context(patch.object(runner.sandbox, "backend_for", return_value="bubblewrap"))
            cleanup.enter_context(patch.object(processor.registry.process_manager, "run_shell", _simulated_build))
        trace = _StreamLineCounter()
        logger = logging.getLogger("kitt.adapters.providers.client")
        cleanup.callback(logger.setLevel, logger.level)
        cleanup.callback(logger.removeHandler, trace)
        logger.addHandler(trace)
        logger.setLevel(5)
        started = time.monotonic()
        events = list(processor.run_turn(TurnCommand(conversation["id"], TASK)))
        elapsed = time.monotonic() - started
        observations = processor.event_ledger.events(conversation["id"], limit=1000)
        started_tools = {event.call_id: event for event in events if isinstance(event, ToolStarted)}
        model_build = any(
            isinstance(event, ToolCompleted) and event.success
            and _is_isolated_maven_build(started_tools.get(event.call_id))
            for event in events
        )
        verification = _verify(root, runner, simulated=simulated) if model_build else {"passed": False}
        return _report(wire, events, observations, model_build, verification, elapsed, trace.counts)


def _is_isolated_maven_build(event: ToolStarted | None) -> bool:
    if event is None:
        return False
    operation = event.args.get("operation", event.tool_name)
    if operation == "project.build":
        return True
    args = event.args.get("arguments", event.args)
    argv = args.get("argv") if isinstance(args, dict) else None
    return bool(
        operation in {"process.run", "run_command", "sandbox.run"}
        and isinstance(argv, list) and is_maven_validation(argv, shell_command_script(argv))
        and not validation_status_is_ambiguous(argv)
    )


class _StreamLineCounter(logging.Handler):
    def __init__(self):
        super().__init__()
        self.counts = {"llm.response.chunk": 0, "llm.response.complete": 0}

    def emit(self, record):
        event = getattr(record, "extra_data", {}).get("event")
        if event in self.counts:
            self.counts[event] += 1


def _report(wire, events, ledger, model_build, verification, elapsed, stream_lines):
    rounds = wire.requests
    action_rounds = [row for row in rounds if row["native_tools"] or row["response_format"] or row["grammar"]]
    prefix_hashes = [row["wire_first_message_tools_sha256"] for row in action_rounds]
    divergences = sum(a != b for a, b in zip(prefix_hashes, prefix_hashes[1:], strict=False))
    rejected = sum(isinstance(e, ApprovalRequired) for e in events) + wire.denied
    malformed = sum(row["invalid_sse_frames"] for row in rounds)
    rejected += sum(e.event_type == "ShellActionRejected" for e in ledger)
    malformed += sum(e.event_type == "ShellActionRejected" and e.payload.get("error_category") in {
        "malformed", "invalid_json", "malformed_frame", "invalid_frame",
    } for e in ledger)
    terminal = type(events[-1]).__name__ if events else "none"
    accepted = {
        "finished": bool(events and isinstance(events[-1], TurnCompleted)),
        "model_build": model_build, "independent_verifier": verification["passed"],
        "rounds": 1 <= len(rounds) <= BUDGETS["rounds"],
        "first_input": bool(rounds and rounds[0]["estimated_input_tokens"] <= BUDGETS["first_input"]),
        "malformed": malformed == 0, "denied": rejected == 0,
        "compound_not_evidence": (not wire.simulated or any(
            isinstance(event, ToolCompleted) and not event.success
            and event.metadata.get("failure_kind") == "VALIDATION_STATUS_UNCONFIRMED"
            for event in events
        )),
        "intra_turn_prefix": len(action_rounds) >= 2 and divergences == 0,
        "default_stream_log_is_aggregated": (
            stream_lines["llm.response.chunk"] == 0
            and stream_lines["llm.response.complete"] == len(rounds)
        ),
    }
    cold = rounds[0] if rounds and rounds[0]["cached_tokens"] == 0 else None
    warm = next((row for row in rounds[1:] if row["prefill_tokens"] is not None
                 and row["cached_tokens"] * 2 > row["prompt_tokens"]), None)
    performance = {
        "cold_ttft_within_15s": (cold["ttft_ms"] <= 15_000 if cold and cold["ttft_ms"] is not None else None),
        "resident_ttft_within_2s": (warm["ttft_ms"] <= 2_000 if warm and warm["ttft_ms"] is not None else None),
        "second_request_cache_hit": (
            rounds[1]["cached_tokens"] > 0 if len(rounds) >= 2 and rounds[1]["cached_tokens"] is not None else None
        ),
    } if not wire.simulated else None
    return {
        "scenario": SCENARIO, "mode": "mock" if wire.simulated else "live",
        "server_measurements": not wire.simulated, "passed": all(accepted.values()),
        "gates": accepted, "live_targets": performance,
        "live_targets_met": all(x is True for x in performance.values()) if performance else None,
        "model_rounds": len(rounds), "discovery_requests": wire.discovery,
        "terminal": terminal, "malformed_frames": malformed, "denied_actions": rejected,
        "prefix_divergences": divergences, "duration_ms": round(elapsed * 1000, 3),
        "response_trace_lines": stream_lines,
        "host_verification": verification, "requests": rounds,
        "playbook_retries": sum(e.event_type in {"ToolchainPlaybookRetry", "PlaybookRetry"} for e in ledger),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--prepare", metavar="WORKSPACE", type=Path)
    modes.add_argument("--live", action="store_true")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--allow-lan", action="store_true")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--repeats", type=int, choices=range(1, 21), default=1)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if args.live and (args.workspace is None or args.model == MODEL):
        parser.error("--live requires --workspace and explicit --model")
    try:
        if args.prepare is not None:
            prepare(args.prepare.absolute())
            return 0
        reports = []
        for _ in range(args.repeats):
            if args.live:
                reports.append(run(args.workspace, args.base_url, args.model, simulated=False, allow_lan=args.allow_lan))
            else:
                with tempfile.TemporaryDirectory(prefix="kitt-maven-mock-") as work:
                    workspace = Path(work) / "project"
                    prepare(workspace)
                    reports.append(run(workspace, LOOPBACK, MODEL, simulated=True))
        durations = [row["duration_ms"] for row in reports]
        source = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
                                capture_output=True, check=False, timeout=5).stdout.strip()
        report = {"schema": "kitt-maven-reference/1", "revision": source or None,
                  "machine": {"os": platform.system(), "architecture": platform.machine()},
                  "runs": reports, "p50_duration_ms": statistics.median(durations),
                  "p95_duration_ms": (statistics.quantiles(durations, n=100, method="inclusive")[94]
                                      if len(durations) > 1 else durations[0])}
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            atomic_write_secure(args.output, encoded)
        print(encoded, end="")
        passed = all(row["passed"] and (
            not (args.live and args.check) or row["live_targets_met"] is True
        ) for row in reports)
        return int((args.check or args.live) and not passed)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Maven reference scenario unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
