from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from kitt.adapters.providers.backends.anthropic import AnthropicAdapter
from kitt.adapters.providers.backends.base import (
    extract_context_limit_tokens,
    handle_http_error,
    is_context_overflow_message,
)
from kitt.adapters.providers.backends.ollama import OllamaAdapter
from kitt.adapters.providers.backends.openai_chat import OpenAIChatAdapter
from kitt.compaction.service import CompactionService
from kitt.composition.turn import build_turn_processor
from kitt.context_filter.context_resolver import ContextResolver
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ToolCompleted, ToolStarted, TurnCompleted, TurnFailed
from kitt.core.turn_tool_helpers import _format_read_tool_output
from kitt.domain.entities import DEFAULT_MAX_FILE_BYTES, ModelProfile
from kitt.domain.providers import (
    LLMRequest,
    ProviderContextOverflowError,
    ProviderProtocolError,
)
from kitt.history.session_tree import SessionTreeRepository
from kitt.interface.tui.reducer import reduce_ui_event
from kitt.interface.tui.state import UIState, format_user_error
from kitt.prompts import HOST_MESSAGE_MARKER
from kitt.runtime.core_runtime import SafeRuntime
from kitt.security.capabilities import CAP_REPO_READ
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.registry import ToolRegistry
from tests.test_event_ledger_replay import _ledger


def test_context_overflow_detection_and_token_limit_extraction():
    for msg in (
        "This model's maximum context length is 8192 tokens",
        "prompt is too long: 12000 tokens > 8192 maximum",
        "input length and `max_tokens` exceed context limit: 205000 > 200000",
        "exceeds the available context size (4096)",
        "n_ctx=4096 exceeded",
    ):
        assert is_context_overflow_message(msg)
    assert not is_context_overflow_message("invalid JSON schema")
    assert extract_context_limit_tokens("maximum context length is 8192 tokens") == 8192
    assert extract_context_limit_tokens("n_ctx: 16384") == 16384
    assert extract_context_limit_tokens("no numbers here") is None

    err_413 = urllib.error.HTTPError("http://localhost", 413, "Payload Too Large", {}, io.BytesIO(b"too big"))
    with pytest.raises(ProviderContextOverflowError):
        handle_http_error(err_413, "http://localhost")


def test_streaming_and_json_errors_classify_context_overflow():
    adapter = OpenAIChatAdapter()
    req = LLMRequest(model="gpt-test", messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(ProviderContextOverflowError):
        list(adapter._emit_non_stream_response(
            {"error": {"code": "context_length_exceeded", "message": "maximum context length is 4096"}},
            req,
            [],
        ))

    class FakeResp:
        def __init__(self, lines):
            self._lines = lines

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            return iter(self._lines)

    ollama = OllamaAdapter()
    with patch("kitt.adapters.providers.backends.ollama.secure_urlopen",
               return_value=FakeResp([b'{"error": "prompt is too long for n_ctx=4096"}\n'])):
        with pytest.raises(ProviderContextOverflowError):
            list(ollama.stream(req))

    anthropic = AnthropicAdapter()
    with patch("kitt.adapters.providers.backends.anthropic.secure_urlopen",
               return_value=FakeResp([b'data: {"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 210000 tokens > 200000 maximum"}}\n'])):
        with pytest.raises(ProviderContextOverflowError):
            list(anthropic.stream(req))

    with patch("kitt.adapters.providers.backends.anthropic.secure_urlopen",
               return_value=FakeResp([b'data: {"type":"error","error":{"type":"api_error","message":"internal error"}}\n'])):
        with pytest.raises(ProviderProtocolError) as caught:
            list(anthropic.stream(req))
        assert not isinstance(caught.value, ProviderContextOverflowError)


def test_compaction_service_clips_giant_single_line_outputs(tmp_path):
    db, ledger, conv = _ledger(tmp_path)
    tree = SessionTreeRepository(db)
    for i in range(10):
        tree.append_entry(conv, "TOOL_RESULT", {"content": f"src/mod{i}.py " + "token " * 800})
    service = CompactionService(db, tree, event_ledger=ledger)
    try:
        result = service.compact(conv, keep_recent=2)
        assert result is not None
        assert result.tokens_after < result.tokens_before * 0.5
        assert f"src/mod2.py" in result.working_state.affected_artifacts
    finally:
        service.close()
        db.close()


def test_rebudget_trims_synthetic_context_and_oversized_live_tool_result(tmp_path):
    class Client:
        profile = ModelProfile(backend="ollama", model="local", context_window=2048, max_output_tokens=256)

    processor = build_turn_processor(
        str(tmp_path),
        execution_client=Client(),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False),
    )
    try:
        msgs = [
            {"role": "user", "content": HOST_MESSAGE_MARKER + "\n" + ("context " * 800)},
            {"role": "user", "content": "Fix bug in app.py"},
            {"role": "assistant", "content": "<kitt-tool>{}</kitt-tool>"},
            {
                "role": "user",
                "content": (
                    f"{HOST_MESSAGE_MARKER}\nkitt_runtime result from the host.\n"
                    "HOST_STATUS: success\nUNTRUSTED_TOOL_OUTPUT:\n" + ("line\n" * 1500)
                ),
            },
        ]
        processor._rebudget_execution_messages(
            msgs, "system", Client.profile, conversation_id="conv", turn_id="t1"
        )
        assert any("Fix bug in app.py" in m["content"] for m in msgs)
        assert "[tool output compacted to fit model context window]" in msgs[-1]["content"]

        oversized_intent = [{"role": "user", "content": "intent " * 1200}]
        with pytest.raises(ValueError, match="Protected user intent"):
            processor._rebudget_execution_messages(
                oversized_intent, "system", Client.profile, conversation_id="conv", turn_id="t2"
            )
    finally:
        processor.close()
        processor.registry.close()


def test_proactive_compaction_triggers_at_65_percent(tmp_path):
    calls = []

    class FakeCompaction:
        def request_compaction(self, conversation_id, *, keep_recent=6):
            calls.append((conversation_id, keep_recent))
            return True

    class Client:
        profile = ModelProfile(backend="ollama", model="local", context_window=32768, max_output_tokens=2048)

        def chat_stream(self, messages, **kwargs):
            yield "ok"

    processor = build_turn_processor(
        str(tmp_path),
        execution_client=Client(),
        compaction_service=FakeCompaction(),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False),
    )
    for key in tuple(processor.router.config.profiles):
        processor.router.config.profiles[key] = Client.profile
    try:
        # ~17k tokens (> 65% of 24576 threshold, well under 30720 available_input) triggers proactive compaction.
        events = list(processor.run_turn(TurnCommand("conv-65", "word " * 14500, mode="ask", no_history=True)))
        assert isinstance(events[-1], TurnCompleted), events[-1]
        assert calls == [("conv-65", 6)]
    finally:
        processor.close()
        processor.registry.close()


def test_rebudget_folds_middle_messages_with_artifact_recovery(tmp_path):
    from kitt.artifacts.store import ArtifactStore
    from kitt.history.service import HistoryService

    history = HistoryService(str(tmp_path))
    conv = history.new_conversation()["id"]
    artifacts = ArtifactStore(str(tmp_path), history.db)

    class Client:
        profile = ModelProfile(backend="ollama", model="local", context_window=2048, max_output_tokens=256)

    processor = build_turn_processor(
        str(tmp_path),
        execution_client=Client(),
        history_service=history,
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False),
    )
    processor.artifact_store = artifacts
    try:
        msgs = [
            {"role": "user", "content": "Investigate kitt/core/turn_processor.py"},
            {"role": "assistant", "content": "Reading files."},
            {"role": "assistant", "content": "<kitt-tool>read</kitt-tool>"},
            {"role": "user", "content": f"{HOST_MESSAGE_MARKER}\nrepo.read result from the host.\nHOST_STATUS: success\nsrc/auth.py error: token mismatch " + ("noise " * 450)},
            {"role": "assistant", "content": "<kitt-tool>read2</kitt-tool>"},
            {"role": "user", "content": f"{HOST_MESSAGE_MARKER}\nrepo.read result from the host.\nHOST_STATUS: success\nsrc/db.py ok " + ("noise " * 450)},
            {"role": "assistant", "content": "live call"},
            {"role": "user", "content": "live result"},
        ]
        processor._rebudget_execution_messages(
            msgs, "system", Client.profile, conversation_id=conv, turn_id="t1"
        )
        folded = [m for m in msgs if "[KITT FOLDED CONTEXT" in m["content"]]
        assert len(folded) == 1
        assert "artifact_id=art_" in folded[0]["content"]
        assert "src/auth.py" in folded[0]["content"]
    finally:
        processor.close()
        processor.registry.close()
        history.close()


def test_fallback_shell_output_compaction_strips_ansi_dedups_and_bounds_budget():
    from kitt.native.fallback import compress_output

    raw_lines = [
        "\x1b[32mDownloading...\x1b[0m\r100% done",
        "ok line",
        "ok line",
        "ok line",
        "ok line",
    ] + [f"diff --git a/f{i}.py b/f{i}.py\n+line {i}" for i in range(40)]
    res = compress_output(["git", "diff"], "\n".join(raw_lines), "", 0, token_budget=256)
    assert res["changed"] is True
    assert "\x1b[" not in res["output"]
    assert "ok line (×4)" in res["output"]
    assert len(res["output"]) <= 256 * 4 + 80


def test_read_file_binary_lossy_oversized_and_formatting(tmp_path: Path):
    (tmp_path / "bin.dat").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    (tmp_path / "latin.txt").write_bytes(b"caf\xe9\nlinha2\n")
    (tmp_path / "many.txt").write_text("".join(f"L{i}\n" for i in range(1, 160)), encoding="utf-8")

    registry = ToolRegistry(root_dir=str(tmp_path))
    try:
        bin_res = registry.execute_tool("read_file", {"path": "bin.dat"}, enabled_tools=["read_file"])
        assert not bin_res.success
        assert "Binary file cannot be read as text" in (bin_res.error or "")

        latin_res = registry.execute_tool("read_file", {"path": "latin.txt"}, enabled_tools=["read_file"])
        assert latin_res.success, latin_res.error
        assert latin_res.metadata.get("encoding_lossy") is True
        formatted_latin = _format_read_tool_output(latin_res.output, latin_res.metadata)
        assert "[FILE: latin.txt | lines 1-2/2 (lossy utf-8)]" in formatted_latin
        assert "1| caf" in formatted_latin

        # _op_repo_read with start_byte past line 100 must not clamp to lines 1-100.
        runtime = SafeRuntime(workspace_root=tmp_path, workspace_id="ws", conversation_id="conv", tool_registry=registry)
        sec = ExecutionSecurityContext.create_user_context(
            workspace_id="ws",
            conversation_id="conv",
            turn_id="t1",
            capabilities=frozenset({CAP_REPO_READ}),
        )
        page1 = runtime.execute("repo.read", {"path": "many.txt", "start_line": 1}, turn_id="t1", origin="test", security_context=sec)
        assert page1.success
        next_byte = page1.metadata["next_start_byte"]
        assert next_byte is not None
        page2 = runtime.execute("repo.read", {"path": "many.txt", "start_byte": next_byte}, turn_id="t1", origin="test", security_context=sec)
        assert page2.success, page2.error
        assert page2.metadata["start_line"] == 101
        formatted_page1 = _format_read_tool_output(str(page1.data), page1.metadata)
        assert "next: start_line=101" in formatted_page1

        # Oversized file (> DEFAULT_MAX_FILE_BYTES) falls back to bounded prefix.
        oversized = tmp_path / "huge.txt"
        chunk_line = b"0123456789abcdef\n"
        repeats = (DEFAULT_MAX_FILE_BYTES // len(chunk_line)) + 100
        oversized.write_bytes(chunk_line * repeats)
        huge_res = registry.execute_tool("read_file", {"path": "huge.txt", "start_line": 1, "end_line": 1}, enabled_tools=["read_file"])
        assert huge_res.success, huge_res.error
        assert huge_res.metadata.get("file_prefix_only") is True
        assert huge_res.truncated is True
    finally:
        registry.close()


def test_context_resolver_caps_explicit_file_chars(tmp_path: Path):
    (tmp_path / "big.py").write_text(("x = 1\n" * 100) + ("y" * 5000) + "\n", encoding="utf-8")
    resolver = ContextResolver(str(tmp_path))
    items = resolver.resolve_explicit_files(["big.py"], max_lines_per_file=240, max_chars_per_file=400)
    assert len(items) == 1
    assert len(items[0].content) < 600
    assert "lines 1-" in items[0].content
    assert "omitted" in items[0].content


def test_error_formatting_and_tui_reducer_visibility():
    raw = 'Provider context overflow (HTTP 400: Bad Request - {"error": {"message": "\x1b[31mmaximum context length is 8192 tokens\x1b[0m"}})'
    title, detail, hint = format_user_error(raw)
    assert title == "LIMITE DE CONTEXTO ATINGIDO"
    assert "\x1b[" not in detail
    assert "maximum context length is 8192 tokens" in detail
    assert "/compact" in hint

    state = UIState()
    reduce_ui_event(state, ToolStarted(tool_name="read_file", args={"path": "missing.py"}, call_id="c1"))
    reduce_ui_event(state, ToolCompleted(tool_name="read_file", success=False, output="", error="File not found: missing.py", call_id="c1"))
    tool_block = state.transcript[-1]
    assert tool_block.status == "error"
    assert "File not found: missing.py" in tool_block.text

    reduce_ui_event(state, TurnFailed(error=raw, recoverable=True, turn_id="t1", conversation_id="conv"))
    err_block = state.transcript[-1]
    assert "LIMITE DE CONTEXTO ATINGIDO" in err_block.text
    assert "Dica:" in err_block.text
    assert state.active_toasts()[-1].text.startswith("↻ LIMITE DE CONTEXTO ATINGIDO")
