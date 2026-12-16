from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kitt.artifacts.store import ArtifactStore
from kitt.domain.redaction import redact_value
from kitt.domain.tokens import TokenCounter
from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository, resolve_workspace_identity
from kitt.runtime.progressive import apply_progressive_search_view, compact_model_result
from kitt.runtime.safe_runtime import SafeRuntime, SafeRuntimeResult
from kitt.security.capabilities import CAP_ARTIFACT_READ
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.handlers import ToolContext
from kitt.tools.handlers.safe_runtime import SafeRuntimeHandler


class MemoryArtifacts:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.records = []

    def put(self, workspace_id, content, artifact_type, summary, **kwargs):
        if self.fail:
            raise OSError("artifact store unavailable")
        artifact = SimpleNamespace(id=f"art_{len(self.records):032x}")
        self.records.append((artifact, workspace_id, content, artifact_type, summary, kwargs))
        return artifact


def _search_data(count: int = 12):
    return {
        "hits": [
            {
                "path": f"src/module_{i // 3}.py",
                "line": i + 1,
                "column": 17,
                "text": f'    result_{i} = lookup("needle", context={i})  # exact match text',
                "before": [f"def function_{i}():"],
                "after": ["    return result"],
                "score": 0.0,
            }
            for i in range(count)
        ],
        "matched_files": 4,
        "total_matches_seen": count,
        "omitted_matches": 0,
        "estimated_tokens": 560,
        "backend": "index",
        "index_state": "READY",
        "candidate_rows": 4,
        "candidate_saturated": False,
        "budget_exhausted": False,
        "custom_diagnostic": {"source": "fixture", "warnings": []},
    }


class ProgressiveRuntimeResultTests(unittest.TestCase):
    def test_search_default_archives_then_keeps_diagnostics_and_measured_savings(self):
        data = _search_data()
        original = json.dumps(data, ensure_ascii=False)
        store = MemoryArtifacts()
        result = SafeRuntimeResult(True, "repo.search", data=data)

        apply_progressive_search_view(
            result,
            {"query": "needle"},
            artifact_store=store,
            workspace_id="ws",
            conversation_id="conv",
            turn_id="turn",
        )

        self.assertTrue(result.metadata["aci_progressive"])
        self.assertEqual(result.data["view"], "files")
        self.assertEqual(result.data["meta"], {k: v for k, v in data.items() if k != "hits"})
        self.assertEqual(result.data["recovery"]["arguments"]["artifact_id"], store.records[0][0].id)
        self.assertEqual(result.data["recovery"]["operation"], "artifacts.hydrate")
        after = json.dumps(result.data, ensure_ascii=False, separators=(",", ":"))
        saved = TokenCounter.count_tokens(original) - TokenCounter.count_tokens(after)
        self.assertGreaterEqual(saved * 10, TokenCounter.count_tokens(original))
        self.assertEqual(result.tokens_saved, saved)
        self.assertEqual(result.metadata["tokens_saved"], saved)
        self.assertEqual(result.metadata["raw_estimated_tokens"], TokenCounter.count_tokens(original))
        self.assertEqual(result.metadata["output_estimated_tokens"], TokenCounter.count_tokens(after))
        self.assertEqual(store.records[0][5]["sensitivity"], "REDACTED")
        self.assertEqual(json.loads(store.records[0][2]), redact_value(data))

    def test_files_view_is_unchanged_without_artifact_or_material_savings(self):
        data = _search_data(1)
        result = SafeRuntimeResult(True, "repo.search", data=data)
        apply_progressive_search_view(result, {"query": "needle"})
        self.assertIs(result.data, data)

        small = SafeRuntimeResult(True, "repo.search", data=data)
        store = MemoryArtifacts()
        apply_progressive_search_view(
            small,
            {"query": "needle"},
            artifact_store=store,
            workspace_id="ws",
            conversation_id="conv",
            turn_id="turn",
        )
        self.assertIs(small.data, data)
        self.assertFalse(small.metadata.get("aci_progressive", False))

    def test_explicit_matches_bypasses_progressive_files_projection(self):
        data = _search_data()
        result = SafeRuntimeResult(True, "repo.search", data=data)
        store = MemoryArtifacts()
        returned = apply_progressive_search_view(
            result,
            {"query": "needle", "view": "matches"},
            artifact_store=store,
            workspace_id="ws",
            conversation_id="conv",
        )
        self.assertIs(returned, result)
        self.assertIs(result.data, data)
        self.assertEqual(store.records, [])


class CompactModelResultTests(unittest.TestCase):
    def test_search_table_is_lossless_and_has_scoped_recovery_locator(self):
        data = _search_data()
        store = MemoryArtifacts()
        projected = compact_model_result(
            data,
            "repo.search",
            artifact_store=store,
            workspace_id="ws",
            conversation_id="conv",
            turn_id="turn",
        )
        self.assertIsNotNone(projected)
        output, metadata = projected
        view = json.loads(output)
        self.assertEqual(view["$kitt"], "search-table/1")
        self.assertEqual(view["meta"], {k: v for k, v in data.items() if k != "hits"})
        self.assertEqual(view["recovery"]["arguments"]["artifact_id"], metadata["artifact_id"])
        fields = ("path", "line", "column", "text", "before", "after", "score")
        decoded = [dict(zip(fields, [view["paths"][row[0]], *row[1:]])) for row in view["rows"]]
        self.assertEqual(decoded, data["hits"])
        self.assertEqual(metadata["tokens_saved"],
                         TokenCounter.count_tokens(json.dumps(data, ensure_ascii=False))
                         - TokenCounter.count_tokens(output))

    def test_list_table_preserves_entries_and_all_top_level_fields(self):
        data = {
            "entries": [
                {"path": f"src/pkg/file_{i}.py", "type": "file", "size": 1000 + i}
                for i in range(20)
            ],
            "truncated": True,
            "path": "src",
            "depth": 2,
            "recursive": True,
            "method": "workspace_fs",
            "diagnostic": {"skipped": 2},
        }
        projected = compact_model_result(
            data,
            "repo.list",
            artifact_store=MemoryArtifacts(),
            workspace_id="ws",
            conversation_id="conv",
            turn_id="turn",
        )
        self.assertIsNotNone(projected)
        output, _metadata = projected
        view = json.loads(output)
        self.assertEqual(view["meta"], {k: v for k, v in data.items() if k != "entries"})
        decoded = [dict(zip(view["columns"], row)) for row in view["rows"]]
        self.assertEqual(decoded, data["entries"])

    def test_unknown_rows_or_failed_archive_are_returned_unchanged(self):
        data = _search_data()
        data["hits"][0]["native_extra"] = "keep"
        self.assertIsNone(compact_model_result(
            data, "repo.search", artifact_store=MemoryArtifacts(),
            workspace_id="ws", conversation_id="conv", turn_id="turn"
        ))
        self.assertIsNone(compact_model_result(
            _search_data(), "repo.search", artifact_store=MemoryArtifacts(fail=True),
            workspace_id="ws", conversation_id="conv", turn_id="turn"
        ))

    def test_small_list_is_not_projected_when_table_does_not_save_ten_percent(self):
        data = {"entries": [{"path": "a.py", "type": "file", "size": 3}], "truncated": False}
        self.assertIsNone(compact_model_result(
            data, "repo.list", artifact_store=MemoryArtifacts(),
            workspace_id="ws", conversation_id="conv", turn_id="turn"
        ))

    def test_real_artifact_hydration_is_conversation_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = HistoryDatabase(str(root))
            store = ArtifactStore(str(root / "artifacts"), db)
            try:
                workspace = resolve_workspace_identity(db, root)
                repo = HistoryRepository(db)
                conversation = repo.create_conversation(workspace.id, title="view test")["id"]
                other_conversation = repo.create_conversation(workspace.id, title="other")["id"]
                data = _search_data()
                projected = compact_model_result(
                    data, "repo.search", artifact_store=store,
                    workspace_id=workspace.id, conversation_id=conversation, turn_id=None,
                )
                self.assertIsNotNone(projected)
                output, _ = projected
                recovery = json.loads(output)["recovery"]["arguments"]
                runtime = SafeRuntime(
                    root, workspace.id, conversation, artifact_store=store,
                )
                security = ExecutionSecurityContext(
                    workspace_id=workspace.id,
                    conversation_id=conversation,
                    turn_id="hydrate-turn",
                    origin="MODEL",
                    principal_type="USER",
                    principal_id="test-user",
                    capabilities=frozenset({CAP_ARTIFACT_READ}),
                    trace_id="test-trace",
                )
                hydrated = runtime.execute(
                    "artifacts.hydrate", recovery, turn_id="hydrate-turn",
                    security_context=security,
                )
                self.assertTrue(hydrated.success, hydrated.error)
                self.assertEqual(json.loads(hydrated.data["content"]), redact_value(data))

                foreign = store.put(
                    workspace.id, "private", "TOOL_RESULT", "foreign result",
                    conversation_id=other_conversation,
                )
                denied = runtime.execute(
                    "artifacts.hydrate",
                    {"artifact_id": foreign.id, "offset": 0, "max_bytes": 1024},
                    turn_id="hydrate-turn",
                    security_context=security,
                )
                self.assertFalse(denied.success)
                self.assertIn("Cross-conversation artifact access blocked", denied.error)
            finally:
                store.close()
                db.close()


class SafeRuntimeHandlerModelViewTests(unittest.TestCase):
    def test_json_encoded_operation_arguments_are_decoded_before_dispatch(self):
        received = []
        runtime = SimpleNamespace(
            workspace_id="ws", conversation_id="conv",
            execute=lambda **kwargs: received.append(kwargs) or SafeRuntimeResult(True, "repo.read", data="ok"),
        )
        security = SimpleNamespace(assert_scope=lambda *_args: None, trace_id="trace",
                                   principal_type="user", principal_id="user1")
        context = ToolContext(SimpleNamespace(_safe_runtime_instance=runtime, artifacts=MemoryArtifacts(),
                                              event_bus=None), "turn", "conv", "ws", "test", security)
        handler = SafeRuntimeHandler()
        result = handler.execute({"operation": "repo.read", "arguments": '{"path":"a.txt"}'}, context)
        self.assertTrue(result.success)
        self.assertEqual(received[0]["arguments"], {"path": "a.txt"})
        result = handler.execute({"operation": "repo.read", "arguments": "{'path': 'b.txt'}"}, context)
        self.assertTrue(result.success)
        self.assertEqual(received[1]["arguments"], {"path": "b.txt"})
        for invalid in ('[]', '{"path":"a","path":"b"}', '{bad', 'null',
                        "{'path': 'a', 'path': 'b'}", "{'path': __import__('os')}"):
            self.assertFalse(handler.execute({"operation": "repo.read", "arguments": invalid}, context).success)
        self.assertEqual(len(received), 2)

    def test_handler_projects_output_only_and_keeps_scoped_artifact_in_metadata(self):
        data = _search_data()
        store = MemoryArtifacts()
        host_result = SafeRuntimeResult(True, "repo.search", data=data)
        runtime = SimpleNamespace(
            workspace_id="ws",
            conversation_id="conv",
            execute=lambda **_kwargs: host_result,
        )
        security = SimpleNamespace(
            assert_scope=lambda *_args: None,
            trace_id="trace",
            principal_type="user",
            principal_id="user1",
        )
        registry = SimpleNamespace(
            _safe_runtime_instance=runtime,
            artifacts=store,
            event_bus=None,
        )
        context = ToolContext(registry, "turn", "conv", "ws", "test", security)
        result = SafeRuntimeHandler().execute(
            {"operation": "repo.search", "arguments": {"query": "needle", "view": "matches"}},
            context,
        )

        output = json.loads(result.output)
        self.assertEqual(output["$kitt"], "search-table/1")
        self.assertIs(host_result.data, data)
        self.assertEqual(output["recovery"]["arguments"]["artifact_id"], result.metadata["artifact_id"])
        self.assertEqual(result.metadata["tokens_saved"],
                         result.metadata["raw_estimated_tokens"] - result.metadata["output_estimated_tokens"])
        self.assertEqual(json.loads(store.records[0][2]), redact_value(data))

    def test_handler_uses_measured_compact_serialization_for_progressive_view(self):
        data = {"view": "files", "files": [{"path": "src/a.py", "matches": 4}]}
        host_result = SafeRuntimeResult(
            True, "repo.search", data=data, metadata={"aci_progressive": True, "tokens_saved": 12}
        )
        runtime = SimpleNamespace(
            workspace_id="ws", conversation_id="conv", execute=lambda **_kwargs: host_result
        )
        security = SimpleNamespace(
            assert_scope=lambda *_args: None,
            trace_id="trace",
            principal_type="user",
            principal_id="user1",
        )
        context = ToolContext(
            SimpleNamespace(_safe_runtime_instance=runtime, artifacts=MemoryArtifacts(), event_bus=None),
            "turn", "conv", "ws", "test", security,
        )
        result = SafeRuntimeHandler().execute(
            {"operation": "repo.search", "arguments": {"query": "needle", "view": "files"}},
            context,
        )
        self.assertEqual(result.output, json.dumps(data, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    unittest.main()
