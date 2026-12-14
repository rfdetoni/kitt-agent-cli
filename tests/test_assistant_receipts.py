from __future__ import annotations

import json

from kitt.artifacts.store import ArtifactStore
from kitt.application.evict_payloads import compact_executed_tool_calls
from tests.test_event_ledger_replay import _ledger


def _call(content):
    return {"role": "assistant", "content": '<kitt-tool>' + json.dumps({"name": "kitt_runtime",
        "arguments": {"operation": "repo.write_file", "arguments": {"path": "file.py", "content": content}}}) + '</kitt-tool>'}


def test_completed_assistant_payload_is_recoverable_bounded_and_idempotent(tmp_path):
    db, ledger, conversation = _ledger(tmp_path)
    with db.get_connection() as conn:
        workspace = conn.execute("SELECT workspace_id FROM conversations WHERE id=?", (conversation,)).fetchone()[0]
    store = ArtifactStore(str(tmp_path), db)
    call = _call("HEAD" + "x" * 40000 + "TAIL")
    original = call["content"]
    messages = [call, {"role": "user", "content": "kitt_runtime result from the host.\nHOST_STATUS: success"}]
    kwargs = dict(store=store, workspace_id=workspace, conversation_id=conversation)
    try:
        assert compact_executed_tool_calls(messages, **kwargs) == 1
        receipt = json.loads(call["content"].split("\n", 1)[1])
        assert receipt["op"] == "repo.write_file" and receipt["path"] == "file.py"
        assert "HEAD" in receipt["preview"] and "TAIL" in receipt["preview"]
        assert len(call["content"]) < 1000
        assert store.read_text(receipt["artifact_id"]) == original
        assert compact_executed_tool_calls(messages, **kwargs) == 0
    finally:
        db.close()


def test_pending_and_unpersistable_calls_are_never_evicted():
    call = _call("x" * 4000)
    original = dict(call)

    class BrokenStore:
        def put(self, *args, **kwargs):
            raise OSError("full")

    kwargs = dict(store=BrokenStore(), workspace_id="workspace", conversation_id="conversation")
    assert compact_executed_tool_calls([call], **kwargs) == 0
    assert compact_executed_tool_calls([call, {"role": "user", "content": "human message"}], **kwargs) == 0
    assert compact_executed_tool_calls([call, {"role": "user", "content": "kitt_runtime result from the host."}], **kwargs) == 0
    assert call == original


def test_assistant_offload_redacts_secrets_before_persistence():
    secret = "sk-supersecretvalue123456789"

    class Store:
        content = ""

        def put(self, workspace, content, *args, **kwargs):
            self.content = content
            return type("Artifact", (), {"id": "art-safe"})()

    store = Store()
    call = _call("x" * 4000 + "\n" + secret)
    assert compact_executed_tool_calls([call, {"role": "user", "content": "kitt_runtime result from the host."}],
        store=store, workspace_id="workspace", conversation_id="conversation") == 1
    assert secret not in store.content and secret not in call["content"]
