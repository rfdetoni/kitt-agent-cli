"""Regression tests for local/LAN OpenAI-compatible server support in agent-cli."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kitt.interface.cli.commands import handle_models_command
from kitt.domain.entities import ModelProfile
from kitt.adapters.providers.catalog import ProviderCatalogService
from kitt.adapters.providers.client import LLMClient
from kitt.domain.providers import ProviderDiscoveryStatus
from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
from kitt.adapters.providers.health import ProviderHealthChecker
from kitt.domain.providers import LLMRequest
from kitt.adapters.providers.backends.openai_chat import (
    OpenAIChatAdapter,
    openai_chat_completions_url,
    openai_models_url,
)
from kitt.adapters.providers.registry import ProviderRegistry
from kitt.router.router import TaskRouter
from kitt.interface.tui.model_service import _models_for_provider, _set_model_role
from kitt.interface.tui.overlay_models import ModelSetupModel
from kitt.interface.tui.provider_flow import (
    _apply_selected_model,
    _is_local_or_no_auth_provider,
    _persist_custom_providers,
)


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, headers: dict | None = None, status: int = 200):
        self._buf = io.BytesIO(payload)
        self.headers = headers or {}
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def __iter__(self):
        return iter(self._buf)


class LocalOpenAILanServerTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_openai_url_normalization_for_lan_endpoints(self):
        self.assertEqual(
            openai_chat_completions_url("192.168.1.50:1234"),
            "http://192.168.1.50:1234/v1/chat/completions",
        )
        self.assertEqual(
            openai_chat_completions_url("http://192.168.1.50:8000/v1/"),
            "http://192.168.1.50:8000/v1/chat/completions",
        )
        self.assertEqual(
            openai_models_url("http://192.168.1.50:8000/v1"),
            "http://192.168.1.50:8000/v1/models",
        )
        self.assertEqual(
            openai_models_url("http://192.168.1.50:8080/v1/chat/completions"),
            "http://192.168.1.50:8080/v1/models",
        )
        self.assertEqual(
            openai_models_url("http://192.168.1.50:1234"),
            "http://192.168.1.50:1234/v1/models",
        )

    def test_health_check_does_not_double_v1_prefix(self):
        captured = []

        def fake_open(req, timeout=2.0):
            captured.append(req.full_url)
            return _FakeHTTPResponse(b'{"data":[]}', status=200)

        with patch("kitt.adapters.providers.health.secure_urlopen", side_effect=fake_open):
            ok, _detail = ProviderHealthChecker.check_openai_compatible("http://192.168.1.50:8000/v1")
        self.assertTrue(ok)
        self.assertEqual(captured, ["http://192.168.1.50:8000/v1/models"])

    def test_sse_without_space_after_data_colon_streams_correctly(self):
        raw = (
            b'data:{"choices":[{"delta":{"content":"Ola "}}]}\n\n'
            b'data:{"choices":[{"delta":{"content":"LAN"},"finish_reason":"stop"}]}\n\n'
            b"data:[DONE]\n\n"
        )
        req = LLMRequest(
            model="local-qwen",
            messages=[{"role": "user", "content": "oi"}],
            base_url="http://192.168.1.50:8080/v1",
        )
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(raw)):
            text = "".join(OpenAIChatAdapter().stream(req))
        self.assertEqual(text, "Ola LAN")

    def test_streaming_tool_call_tolerates_empty_continuation_id_and_empty_args(self):
        events = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_lan_1", "function": {"name": "list_files", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "", "function": {"name": "", "arguments": ""}}]}, "finish_reason": "tool_calls"}]},
        ]
        raw = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
        req = LLMRequest(
            model="qwen2.5-coder",
            messages=[{"role": "user", "content": "lista"}],
            base_url="http://192.168.1.50:1234/v1",
            tool_definitions=[{"name": "list_files", "args": {"path": "string"}}], native_tools=True,
        )
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(raw)):
            out = "".join(OpenAIChatAdapter().stream(req))
        self.assertIn('"id": "call_lan_1"', out)
        self.assertIn('"name": "list_files"', out)
        self.assertIn('"arguments": {}', out)

    def test_non_streaming_json_response_is_parsed(self):
        body = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "Resposta JSON"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        }).encode()
        resp = _FakeHTTPResponse(body, headers={"Content-Type": "application/json; charset=utf-8"})
        usage = []
        req = LLMRequest(
            model="local-model",
            messages=[{"role": "user", "content": "hi"}],
            base_url="http://192.168.1.50:8000/v1",
            usage_callback=usage.append,
        )
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=resp):
            out = "".join(OpenAIChatAdapter().stream(req))
        self.assertEqual(out, "Resposta JSON")
        self.assertEqual(usage[0]["total_tokens"], 8)

    def test_retries_once_without_optional_fields_on_400(self):
        sent_payloads = []

        def fake_open(req, timeout=10.0):
            payload = json.loads(req.data.decode("utf-8"))
            sent_payloads.append(payload)
            if len(sent_payloads) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":{"message":"Unknown field: stream_options"}}'),
                )
            raw = b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            return io.BytesIO(raw)

        req = LLMRequest(
            model="local-model",
            messages=[{"role": "user", "content": "hi"}],
            base_url="http://192.168.1.50:1234/v1",
            tool_definitions=[{"name": "read_file", "args": {"path": "string"}}], native_tools=True,
            usage_callback=lambda _u: None,
        )
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", side_effect=fake_open):
            out = "".join(OpenAIChatAdapter().stream(req))
        self.assertEqual(out, "ok")
        self.assertEqual(len(sent_payloads), 2)
        self.assertIn("stream_options", sent_payloads[0])
        self.assertIn("parallel_tool_calls", sent_payloads[0])
        self.assertNotIn("stream_options", sent_payloads[1])
        self.assertNotIn("parallel_tool_calls", sent_payloads[1])

    def test_client_uses_openai_adapter_for_ollama_v1_lan_endpoint(self):
        profile = ModelProfile(
            backend="lan-ollama-openai",
            model="qwen2.5:14b",
            base_url="http://192.168.1.50:11434/v1",
            protocol=None,
        )
        registry = MagicMock()
        openai_adapter = MagicMock()
        openai_adapter.stream.return_value = iter(["ok"])
        registry.get_adapter_for_provider.return_value = openai_adapter
        with patch("kitt.adapters.providers.client.resolve_endpoint_credential", return_value=None):
            with LLMClient(profile, registry=registry) as client:
                self.assertEqual(list(client.chat_stream([{"role": "user", "content": "hi"}])), ["ok"])
        registry.get_adapter_for_provider.assert_called_once_with("lan-ollama-openai")
        registry.get_adapter_for_protocol.assert_not_called()

    def test_registry_discovery_sends_credentials_to_trusted_lan_server(self):
        policy = ProviderEndpointTrustStore(self.root / "trust" / "endpoints.json")
        auth = MagicMock()
        auth.resolve.return_value = "lan-secret-token"
        auth.get_default_env_var.return_value = "LAN_VLLM_API_KEY"
        auth.get_env_value.return_value = None
        reg = ProviderRegistry(
            catalog=ProviderCatalogService(cache_dir=str(self.root / "cache")),
            auth_service=auth,
            endpoint_policy=policy,
        )
        endpoint = "http://192.168.1.50:8000/v1"
        reg.register_custom_provider("lan-vllm", "LAN vLLM", protocol="openai-chat-completions", base_url=endpoint)
        policy.trust("lan-vllm", endpoint)

        response = io.BytesIO(json.dumps({"data": [{"id": "qwen2.5-32b"}]}).encode())
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=response) as send:
            result = reg.discover_runtime_models("lan-vllm", base_url=endpoint)
        self.assertEqual(result.status, ProviderDiscoveryStatus.SUCCESS)
        self.assertEqual([m.id for m in result.models], ["qwen2.5-32b"])
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "http://192.168.1.50:8000/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer lan-secret-token")

    def test_cli_models_command_loads_custom_lan_provider_from_workspace(self):
        workspace = self.root / "ws"
        workspace.mkdir()
        router = TaskRouter(str(workspace))
        router.config.custom_providers = [{
            "name": "lan-llama",
            "base_url": "http://192.168.1.50:8080/v1",
            "backend": "openai",
            "protocol": "openai-chat-completions",
            "api_key": "",
        }]
        router.save_config(str(workspace))

        policy = ProviderEndpointTrustStore(self.root / "trust" / "endpoints.json")
        reg = ProviderRegistry(
            catalog=ProviderCatalogService(cache_dir=str(self.root / "cache")),
            endpoint_policy=policy,
        )
        response = io.BytesIO(json.dumps({"data": [{"id": "llama-3.3-local"}]}).encode())
        out = io.StringIO()
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=response):
            with contextlib.redirect_stdout(out):
                code = handle_models_command("lan-llama", registry=reg, root_dir=str(workspace))
        self.assertEqual(code, 0)
        self.assertIn("lan-llama/llama-3.3-local", out.getvalue())

    def test_persist_custom_providers_succeeds_when_processor_registry_is_tool_registry(self):
        workspace = self.root / "ws-ui"
        workspace.mkdir()
        router = TaskRouter(str(workspace))
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="lan-server",
            base_url="http://192.168.1.50:8000/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )
        toasts = []

        async def run_blocking(fn, *args):
            return fn(*args)

        async def no_daemon():
            return False

        # ToolRegistry-like object without register_custom_provider
        tool_registry = SimpleNamespace(tools={})
        ui = SimpleNamespace(
            runtime=SimpleNamespace(processor=SimpleNamespace(router=router, registry=tool_registry)),
            model_setup_model=setup_model,
            state=SimpleNamespace(workspace_path=str(workspace), add_toast=lambda msg, **_: toasts.append(msg)),
            _run_blocking=run_blocking,
            _ensure_daemon_management=no_daemon,
        )
        asyncio.run(_persist_custom_providers(ui))
        self.assertEqual(toasts, [])
        reloaded = TaskRouter(str(workspace))
        self.assertEqual(len(reloaded.config.custom_providers), 1)
        self.assertEqual(reloaded.config.custom_providers[0]["base_url"], "http://192.168.1.50:8000/v1")

    def test_set_model_role_sets_openai_protocol_even_from_proxy_or_port_3000(self):
        workspace = self.root / "ws-role"
        workspace.mkdir()
        router = TaskRouter(str(workspace))
        router.config.profiles["execute"] = ModelProfile(
            backend="kitt-reverse-proxy",
            model="chatgpt-web",
            base_url="http://127.0.0.1:3000",
            protocol="kitt-reverse-proxy",
        )
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="openwebui-lan",
            base_url="http://192.168.1.50:3000/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )
        toasts = []

        async def run_blocking(fn, *args):
            return fn(*args)

        async def no_daemon():
            return False

        ui = SimpleNamespace(
            runtime=SimpleNamespace(processor=SimpleNamespace(router=router)),
            model_setup_model=setup_model,
            state=SimpleNamespace(workspace_path=str(workspace), add_toast=lambda msg, **_: toasts.append(msg)),
            _role_tasks=lambda _r: ("execute", ("chat", "code-generation", "code-edit")),
            _provider_defaults=lambda _p: ("http://localhost:8000/v1", ""),
            _run_blocking=run_blocking,
            _ensure_daemon_management=no_daemon,
            _init_models_from_runtime=lambda: None,
        )
        asyncio.run(_set_model_role(ui, "principal", "qwen-lan", "openwebui-lan", None))
        prof = router.config.profiles["execute"]
        self.assertEqual(prof.backend, "openwebui-lan")
        self.assertEqual(prof.base_url, "http://192.168.1.50:3000/v1")
        self.assertEqual(prof.protocol, "openai-chat-completions")

    def test_apply_selected_model_preserves_custom_lan_base_url(self):
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="lan-llm",
            base_url="http://192.168.1.50:8000/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )
        setup_model.models = ["deepseek-coder-local"]
        setup_model.model_index = 0
        setup_model.base_url_override = None

        applied = []

        async def set_role(role, model, provider, base_url):
            applied.append((role, model, provider, base_url))

        ui = SimpleNamespace(
            model_setup_model=setup_model,
            application=None,
            state=SimpleNamespace(add_toast=lambda *_a, **_kw: None),
            _profile_for_role=lambda _r: ModelProfile(backend="ollama", model="old", base_url="http://localhost:11434"),
            _provider_defaults=lambda _p: ("http://localhost:8000/v1", ""),
            _is_local_or_no_auth_provider=lambda p, u="": _is_local_or_no_auth_provider(ui, p, u),
            _set_model_role=set_role,
        )
        with patch("pathlib.Path.home", return_value=self.root):
            asyncio.run(_apply_selected_model(ui))
            self.assertEqual(
                applied,
                [("principal", "deepseek-coder-local", "lan-llm", "http://192.168.1.50:8000/v1")],
            )
            self.assertTrue(
                ProviderEndpointTrustStore().is_trusted("lan-llm", "http://192.168.1.50:8000/v1")
            )

    def test_models_for_provider_discovers_custom_lan_models_without_cloud_fallback(self):
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="lan-studio",
            base_url="http://192.168.1.50:1234/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )

        async def run_blocking(fn, *args):
            return fn(*args)

        ui = SimpleNamespace(
            model_setup_model=setup_model,
            runtime=None,
            state=SimpleNamespace(workspace_path=str(self.root)),
            _run_blocking=run_blocking,
            _is_local_or_no_auth_provider=lambda p, u="": _is_local_or_no_auth_provider(ui, p, u),
        )
        response = io.BytesIO(json.dumps({"data": [{"id": "gemma-3-27b-local"}]}).encode())
        with patch("pathlib.Path.home", return_value=self.root):
            with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=response):
                models = asyncio.run(_models_for_provider(ui, "lan-studio", "http://192.168.1.50:1234/v1"))
            self.assertEqual(models, ["gemma-3-27b-local"])

            # When LAN server is unreachable, do NOT return cloud OpenAI models (e.g. gpt-4o)
            with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", side_effect=OSError("unreachable")):
                fallback_models = asyncio.run(_models_for_provider(ui, "lan-studio", "http://192.168.1.50:1234/v1"))
            self.assertEqual(fallback_models, ["lan-studio-default"])
            self.assertNotIn("gpt-4o", fallback_models)

    def test_list_models_extracts_rustingstrata_context_and_capabilities(self):
        payload = {
            "object": "list",
            "data": [{
                "id": "qwen4",
                "object": "model",
                "owned_by": "strata",
                "meta": {
                    "n_ctx": 65536,
                    "n_ctx_train": 1048576,
                    "reasoning_effort": ["off", "low", "high", "xhigh"],
                },
            }],
        }
        resp = _FakeHTTPResponse(json.dumps(payload).encode())
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=resp):
            result = OpenAIChatAdapter().list_models(base_url="http://127.0.0.1:8080/v1")
        self.assertEqual(result.status, ProviderDiscoveryStatus.SUCCESS)
        self.assertEqual(len(result.models), 1)
        m = result.models[0]
        self.assertEqual(m.id, "qwen4")
        self.assertEqual(m.context_window, 65536)
        self.assertEqual(m.max_output_tokens, 16384)
        self.assertTrue(m.supports_tools)
        self.assertTrue(m.supports_reasoning)

    def test_stream_reasoning_content_wrapped_for_text_tools_and_suppressed_for_json(self):
        # 1) Text answer with reasoning_content
        events = [
            {"choices": [{"delta": {"reasoning_content": "step 1 "}}]},
            {"choices": [{"delta": {"reasoning_content": "step 2"}}]},
            {"choices": [{"delta": {"content": "Final "}}]},
            {"choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]},
        ]
        raw = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
        req = LLMRequest(
            model="qwen4",
            messages=[{"role": "user", "content": "hi"}],
            base_url="http://127.0.0.1:8080/v1",
        )
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(raw)):
            out = "".join(OpenAIChatAdapter().stream(req))
        self.assertEqual(out, "<think>step 1 step 2</think>Final answer")

        # 2) Tool call with reasoning_content
        tool_events = [
            {"choices": [{"delta": {"reasoning_content": "need to write file"}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "write_file", "arguments": "{\"path\":\"a.html\"}"}}]}, "finish_reason": "tool_calls"}]},
        ]
        tool_raw = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in tool_events) + b"data: [DONE]\n\n"
        tool_req = LLMRequest(
            model="qwen4",
            messages=[{"role": "user", "content": "create html"}],
            base_url="http://127.0.0.1:8080/v1",
            tool_definitions=[{"name": "write_file", "args": {"path": "string"}}], native_tools=True,
        )
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(tool_raw)):
            tool_out = "".join(OpenAIChatAdapter().stream(tool_req))
        self.assertTrue(tool_out.startswith("<think>need to write file</think><kitt-tool>"))
        self.assertTrue(tool_out.endswith("</kitt-tool>"))

        # 3) response_format="json" suppresses <think>
        json_events = [
            {"choices": [{"delta": {"reasoning_content": "hidden"}}]},
            {"choices": [{"delta": {"content": "{\"ok\":true}"}, "finish_reason": "stop"}]},
        ]
        json_raw = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in json_events) + b"data: [DONE]\n\n"
        json_req = LLMRequest(
            model="qwen4",
            messages=[{"role": "user", "content": "json"}],
            base_url="http://127.0.0.1:8080/v1",
            response_format="json",
        )
        with patch("kitt.adapters.providers.backends.openai_chat.secure_urlopen", return_value=io.BytesIO(json_raw)):
            json_out = "".join(OpenAIChatAdapter().stream(json_req))
        self.assertEqual(json_out, '{"ok":true}')

    def test_parse_tool_call_handles_leading_think_blocks_without_weakening_boundaries(self):
        from kitt.domain.tool_protocol import parse_tool_call

        native = '<think>planning write</think><kitt-tool>{"id":"call_1","name":"kitt_runtime","arguments":{"operation":"repo.write_file","arguments":{"path":"birds.html","content":"<html/>"}}}</kitt-tool>'
        parsed_native = parse_tool_call(native, explicit_only=True)
        self.assertEqual(
            parsed_native,
            ("kitt_runtime", {"operation": "repo.write_file", "arguments": {"path": "birds.html", "content": "<html/>"}}),
        )

        json_action = '<think>need read</think>\n{"action":"use_tool","tool":"kitt_runtime","tool_input":{"operation":"repo.read","arguments":{"path":"README.md"}},"content":null,"reasoning_summary":"Read README","loop":null}'
        parsed_json = parse_tool_call(json_action, explicit_only=True)
        self.assertEqual(
            parsed_json,
            ("kitt_runtime", {"operation": "repo.read", "arguments": {"path": "README.md"}}),
        )

        # Prose after </think> must still be rejected under explicit_only=True
        prose = '<think>ok</think>Here is an example:\n<tool_call>{"name":"kitt_runtime","arguments":{"operation":"repo.read","arguments":{"path":"README.md"}}}</tool_call>'
        self.assertIsNone(parse_tool_call(prose, explicit_only=True))

    def test_set_model_role_applies_discovered_context_tools_and_local_output_budget(self):
        workspace = self.root / "ws-strata"
        workspace.mkdir()
        router = TaskRouter(str(workspace))
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="strata",
            base_url="http://127.0.0.1:8080/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )

        async def run_blocking(fn, *args):
            return fn(*args)

        async def no_daemon():
            return False

        ui = SimpleNamespace(
            runtime=SimpleNamespace(processor=SimpleNamespace(router=router)),
            model_setup_model=setup_model,
            state=SimpleNamespace(workspace_path=str(workspace), add_toast=lambda *_a, **_kw: None),
            _role_tasks=lambda r: ("context", ("context-gather", "summarize")) if r == "context" else ("execute", ("chat", "code-generation", "code-edit")),
            _provider_defaults=lambda _p: ("http://127.0.0.1:8080/v1", ""),
            _is_local_or_no_auth_provider=lambda _p, _u="": True,
            _run_blocking=run_blocking,
            _ensure_daemon_management=no_daemon,
            _init_models_from_runtime=lambda: None,
        )
        models_payload = {
            "data": [{
                "id": "qwen4",
                "meta": {"n_ctx": 65536, "reasoning_effort": ["off", "low", "high", "xhigh"]},
            }]
        }
        with patch(
            "kitt.adapters.providers.backends.openai_chat.secure_urlopen",
            return_value=_FakeHTTPResponse(json.dumps(models_payload).encode()),
        ):
            asyncio.run(_set_model_role(ui, "principal", "qwen4", "strata", None))
            asyncio.run(_set_model_role(ui, "context", "qwen4", "strata", None))

        exe_prof = router.config.profiles["execute"]
        self.assertEqual(exe_prof.context_window, 65536)
        self.assertGreaterEqual(exe_prof.max_output_tokens, 8192)
        self.assertTrue(exe_prof.supports_tools)
        self.assertTrue(exe_prof.supports_json)
        self.assertGreaterEqual(exe_prof.request_timeout_seconds, 600)

        ctx_prof = router.config.profiles["context"]
        self.assertEqual(ctx_prof.context_window, 65536)
        self.assertGreaterEqual(ctx_prof.max_output_tokens, 4096)
        self.assertTrue(ctx_prof.supports_tools)
        self.assertTrue(ctx_prof.supports_json)
        self.assertGreaterEqual(ctx_prof.request_timeout_seconds, 600)

    def test_contract_planner_prompt_keeps_criteria_concise_and_host_verifiable(self):
        from kitt.goals.contract import ContractPlanner

        prompt = ContractPlanner._planning_prompt("crie um html com animação", [])
        self.assertIn("1 to 3 concise", prompt)
        self.assertIn("never require live browser/GUI/console", prompt)
        self.assertIn("Never create a separate read-only discovery/planning task", prompt)

    def test_tool_loop_blocks_repeated_identical_failures_on_code_generation_route(self):
        from kitt.core.execution_request import ExecutionRequest
        from kitt.core.runtime_config import RuntimeConfig
        from kitt.core.turn_command import TurnCommand
        from kitt.core.turn_events import TurnBlocked
        from kitt.core.turn_tool_loop import TurnToolLoopMixin
        from kitt.security.context import ExecutionSecurityContext
        from kitt.tools.registry import ToolResult

        class _FakeLoop(TurnToolLoopMixin):
            def __init__(self):
                self.cancelled_turns = set()
                self.config = RuntimeConfig()
                self.turn_guard = SimpleNamespace(begin=lambda _tid: True, end=lambda _tid: None)
                self.diff_parser = SimpleNamespace(parse=lambda _p: False, format=lambda _p: "")
                self.calls = 0
                self.registry = SimpleNamespace(execute_tool=self._exec_tool)

            def _exec_tool(self, *_a, **_kw):
                self.calls += 1
                return ToolResult(success=False, output="missing", error="Command exited with code 1")

            def _rebudget_execution_messages(self, *_a, **_kw):
                return None

            def _compact_consumed_tool_results(self, *_a, **_kw):
                return 0

            def _record_latency(self, *_a, **_kw):
                return None

            def _provider_session_key(self, *_a, **_kw):
                return "sess"

            def _paths_from_tool(self, *_a, **_kw):
                return []

            def _fit_tool_output(self, output, *_a, **_kw):
                return str(output or "")

            def _stream_execution_response(self, *_a, **_kw):
                envelope = '<kitt-tool>{"id":"call_1","name":"run_command","arguments":{"argv":["false"]}}</kitt-tool>'
                yield envelope, None

        loop = _FakeLoop()
        cmd = TurnCommand(conversation_id="conv_1", prompt="check html")
        req = ExecutionRequest(
            system_prompt="sys",
            messages=[{"role": "user", "content": "check"}],
            enabled_tools=["run_command"],
            tool_definitions=[{"name": "run_command", "args": {"argv": "array"}}],
            agent_route="code-generation",
        )
        sec = ExecutionSecurityContext(
            workspace_id="ws",
            conversation_id="conv_1",
            turn_id=cmd.turn_id,
            origin="SCHEDULE",
            principal_type="GOAL",
            principal_id="g1",
            capabilities=frozenset(),
            trace_id="trace_1",
        )
        events = [
            ev
            for ev, _, _ in loop._execute_tool_loop_core(
                cmd, req, ModelProfile(backend="rustingstrata", model="qwen4"), MagicMock(), "ws", sec,
            )
            if ev is not None
        ]
        self.assertEqual(loop.calls, 3)
        blocked = [ev for ev in events if isinstance(ev, TurnBlocked)]
        self.assertEqual(len(blocked), 1)
        self.assertIn("No progress:", blocked[0].reason)

    def test_run_semantic_filter_uses_deterministic_only_for_contract_principals(self):
        from kitt.domain.entities import ContextPlan, SemanticTask
        from kitt.core.runtime_config import RuntimeConfig
        from kitt.core.turn_command import TurnCommand
        from kitt.core.turn_context import TurnContextMixin
        from kitt.security.context import ExecutionSecurityContext

        recorded = []

        class _FakeFilter:
            def __init__(self, **_kw):
                self.llm_client = None

            def compact_filter(self, prompt, **kwargs):
                assert kwargs["decision_profile"] is None
                recorded.append(True)
                task = SemanticTask(original_prompt=prompt, intent="IMPLEMENT", goal=prompt)
                return SimpleNamespace(task=task, plan=ContextPlan(enabled_tools=["write_file"]),
                                       source="DETERMINISTIC_BYPASS")

            def filter_and_plan(self, prompt, **kwargs):
                recorded.append(kwargs.get("deterministic_only"))
                task = SemanticTask(original_prompt=prompt, intent="GENERATE", goal=prompt)
                plan = ContextPlan(enabled_tools=["write_file"])
                return SimpleNamespace(task=task, plan=plan, source="DETERMINISTIC_BYPASS")

        ctx_host = SimpleNamespace(
            router=SimpleNamespace(resolve_profile_for_task=lambda _t: ("context", ModelProfile(backend="rustingstrata", model="qwen4"))),
            execution_client=None,
            context_client=None,
            config=RuntimeConfig(),
            root_path=self.root,
            execution_budgets={},
            session_state=SimpleNamespace(),
            working_set=SimpleNamespace(touch_paths=lambda *_a, **_kw: None),
            _addresses_kitt=lambda _p: False,
            _provider_session_key=lambda *_a, **_kw: "sess",
            _record_latency=lambda *_a, **_kw: None,
        )

        with patch("kitt.core.turn_context.SemanticFilter", _FakeFilter):
            for ptype in ("CONTRACT_PLANNER", "CONTRACT_VALIDATOR", "GOAL", "USER"):
                sec = ExecutionSecurityContext(
                    workspace_id="ws",
                    conversation_id="c1",
                    turn_id="t1",
                    origin="SCHEDULE",
                    principal_type=ptype,
                    principal_id="p1",
                    capabilities=frozenset(),
                    trace_id="trace_1",
                )
                TurnContextMixin._run_semantic_filter(
                    ctx_host,
                    TurnCommand(conversation_id="c1", prompt="crie um html", security_context=sec),
                )

        self.assertEqual(recorded, [True, True, True, True])


if __name__ == "__main__":
    unittest.main()
