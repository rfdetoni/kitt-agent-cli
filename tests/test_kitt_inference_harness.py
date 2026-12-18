from __future__ import annotations

import time
from types import SimpleNamespace

from benchmarks.kitt_inference_e2e import run_fixture_smoke
from kitt.core.turn_processor import TurnProcessor
from kitt.domain.context_projection import (
    available_input_tokens,
    first_divergent_message_index,
    pressure_band,
)
from kitt.domain.entities import ModelProfile
from kitt.runtime.output_retention import normalize_terminal_output, retain_tool_output


def test_context_projection_helpers_and_negative_divergence_control():
    assert available_input_tokens(32768, 4096, 256) == 28416
    assert available_input_tokens(1000, 900, 200) == 0

    assert pressure_band(0.59) == "preserve"
    assert pressure_band(0.60) == "cap_new"
    assert pressure_band(0.75) == "prepare"
    assert pressure_band(0.85) == "compact"
    assert pressure_band(0.95) == "emergency"

    prev = [
        {"role": "system", "content": "same sys"},
        {"role": "user", "content": "step 1"},
        {"role": "assistant", "content": "ok 1"},
    ]
    append_only = prev + [{"role": "user", "content": "step 2"}]
    assert first_divergent_message_index(prev, append_only) is None

    # Negative control: same system prompt, mid-history edit detected at exact index
    mutated = [
        {"role": "system", "content": "same sys"},
        {"role": "user", "content": "step 1 EDITED"},
        {"role": "assistant", "content": "ok 1"},
    ]
    assert first_divergent_message_index(prev, mutated) == 1


def test_transactional_compaction_rollback_on_failure():
    proc = TurnProcessor.__new__(TurnProcessor)
    proc._workspace_id = "ws"
    proc.config = SimpleNamespace(tool_receipt_min_tokens=32, tool_receipt_excerpt_chars=160)
    profile = ModelProfile(backend="local", model="qwen4", context_window=8192, max_output_tokens=1024)

    class _BrokenStore:
        def put(self, **_kwargs):
            raise RuntimeError("disk full")

    proc.artifact_store = _BrokenStore()
    original_msg = {"role": "user", "content": "HOST_STATUS: ok\n" + ("big line\n" * 100)}
    messages = [{"role": "assistant", "content": "call"}, dict(original_msg)]
    changed = proc._compact_consumed_tool_results(
        messages, profile, conversation_id="c1", turn_id="t1", host_results=[messages[1]], min_tokens=10,
    )
    assert changed == 0
    assert messages[1]["content"] == original_msg["content"]


def test_output_retention_1kb_100kb_and_ansi_binary_safety():
    class _Store:
        def __init__(self, cap=120_000):
            self.cap = cap
            self.saved = ""

        def put(self, **kwargs):
            if len(kwargs["content"]) > self.cap:
                raise ValueError("over quota")
            self.saved = kwargs["content"]
            return SimpleNamespace(id="art-1")

    raw_dirty = "\x1b[31mFAILED\x1b[0m tests/a.py::test_x\r\n" + ("noise line\n" * 50) + ("A" * 5000)
    clean = normalize_terminal_output(raw_dirty, max_line_chars=1024)
    assert "\x1b" not in clean
    assert "\r" not in clean
    assert "...[line truncated]" in clean

    # 1 KB stays inline when below threshold
    small = retain_tool_output("ok " * 300, threshold_chars=2000, artifact_tools=_Store(), workspace_id="w", conversation_id="c", turn_id="t", tool_name="run")
    assert small.retained is False

    # 100 KB retains and extracts pytest failure lines
    big_log = ("ok line\n" * 12000) + "FAILED tests/test_x.py::test_math\nAssertionError: 1 != 2\n"
    store = _Store(cap=200_000)
    big = retain_tool_output(big_log, threshold_chars=1000, artifact_tools=store, workspace_id="w", conversation_id="c", turn_id="t", tool_name="run")
    assert big.retained is True
    assert "FAILED tests/test_x.py::test_math" in big.preview

    # Over quota fails closed without dropping unretained output
    over = retain_tool_output("X" * 5000, threshold_chars=1000, artifact_tools=_Store(cap=1000), workspace_id="w", conversation_id="c", turn_id="t", tool_name="run")
    assert over.retained is False
    assert "could not retain" in over.preview


def test_synthetic_10_50_200_round_scaling_and_e2e_fixture():
    timings = {}
    for rounds in (10, 50, 200):
        prev = [{"role": "system", "content": "sys"}]
        t0 = time.monotonic()
        for r in range(rounds):
            cur = prev + [{"role": "user", "content": f"u{r}"}, {"role": "assistant", "content": f"a{r}"}]
            _ = first_divergent_message_index(prev, cur)
            prev = cur
        timings[rounds] = time.monotonic() - t0
    assert timings[200] < 2.0

    smoke = run_fixture_smoke()
    assert smoke["passed"] is True
    assert smoke["measured_on_real_gpu"] is False
