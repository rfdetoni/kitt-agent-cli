"""Batch never widens tool authority; responses stay correlated by identifier."""
import tempfile
import time
import unittest
from threading import Lock
from pathlib import Path
from unittest.mock import patch

from kitt.runtime.safe_runtime import SafeRuntime, SafeRuntimeResult
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_SEARCH


class ReadBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = SafeRuntime(Path(self.tmp.name), 'ws', 'conv')

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, calls, caps=None):
        return self.runtime.execute('repo.batch_read', {'calls': calls},
                                    effective_capabilities=caps if caps is not None else {CAP_REPO_READ})

    @staticmethod
    def _read(identifier, path):
        return {'id': identifier, 'operation': 'repo.read', 'arguments': {'path': path}}

    def test_runtime_capabilities_list_only_implemented_host_features(self):
        from kitt.runtime.read_batch import POSITIONAL_DIGEST
        status = self.runtime.execute('runtime.capabilities', {})
        self.assertTrue(status.success)
        self.assertEqual(status.data['format'], 'json')
        self.assertEqual(status.data['positional_schema_digest'], POSITIONAL_DIGEST)
        self.assertFalse(status.data['frame_batch'])
        self.assertFalse(status.data['early_stream_termination'])
        self.assertEqual(status.data['agent_contract_version'], 'v5')
        self.assertFalse(self.runtime.execute('runtime.capabilities', {'enable_unsafe': True}).success)

    def test_missing_strong_sandbox_is_reported_before_host_process_call(self):
        from kitt.tools.registry import ToolRegistry
        from unittest.mock import patch

        registry = ToolRegistry(root_dir=self.tmp.name)
        try:
            with patch.object(registry.process_runner.sandbox, 'is_strong_available', return_value=False):
                tools = registry.get_tool_definitions()
                tool = next(x for x in tools if x['name'] == 'kitt_runtime')
                self.assertIn('runtime.capabilities', tool['description'])
                runtime = SafeRuntime(Path(self.tmp.name), 'ws', 'conv', tool_registry=registry)
                details = runtime.execute('runtime.capabilities', {})
                self.assertTrue(details.success)
                self.assertFalse(details.data['workspace_process_sandbox']['available'])
        finally:
            registry.close()

    def test_batch_is_available_in_host_and_model_operation_catalogs(self):
        from kitt.core.turn_processor import TurnProcessor
        from kitt.tools.registry import runtime_operation_names
        self.assertIn('repo.batch_read', runtime_operation_names())
        self.assertIn('repo.batch_read',
                      TurnProcessor._runtime_operations_for_tools(['read_file']))

    def test_read_only_parallel_batch_maintains_order_and_receipts(self):
        def fake_read(args, *_):
            return SafeRuntimeResult(True, 'repo.read', data={'path': args['path']})
        with patch.object(self.runtime, '_op_repo_read', side_effect=fake_read):
            result = self._run([self._read('a', 'a.py'), self._read('b', 'b.py')])
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.metadata['parallel'], 2)
        self.assertEqual([(x['id'], x['data']['path']) for x in result.data['calls']],
                         [('a', 'a.py'), ('b', 'b.py')])

    def test_descriptive_unique_batch_id_is_valid(self):
        identifier = "verify-discrepancy-classification-20261020-v4"
        with patch.object(self.runtime, '_op_repo_read',
                          return_value=SafeRuntimeResult(True, 'repo.read', data={'ok': True})):
            result = self._run([self._read(identifier, 'README.md')])
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.data['calls'][0]['id'], identifier)

    def test_search_batch_enforces_search_capability_and_query_bounds(self):
        calls = [{'id': 'find', 'operation': 'repo.search',
                  'arguments': {'query': 'needle', 'max_results': 5}}]
        denied = self._run(calls, caps={CAP_REPO_READ})
        self.assertFalse(denied.success)
        with patch.object(self.runtime, '_op_repo_search',
                          return_value=SafeRuntimeResult(True, 'repo.search', data={'hits': []})):
            allowed = self._run(calls, caps={CAP_REPO_READ, CAP_REPO_SEARCH})
        self.assertTrue(allowed.success, allowed.error)
        self.assertEqual(allowed.data['calls'][0]['id'], 'find')
        bad = self._run([{'id': 'find', 'operation': 'repo.search',
                          'arguments': {'query': 'needle', 'max_results': 500}}],
                        caps={CAP_REPO_READ, CAP_REPO_SEARCH})
        self.assertFalse(bad.success)

    def test_batch_search_applies_validated_tight_defaults_before_dispatch(self):
        seen = []

        def capture(args, *_):
            seen.append(args)
            return SafeRuntimeResult(True, 'repo.search', data={'hits': []})

        calls = [{'id': 'find', 'operation': 'repo.search',
                  'arguments': {'query': 'needle'}}]
        with patch.object(self.runtime, '_op_repo_search', side_effect=capture):
            result = self._run(calls, caps={CAP_REPO_READ, CAP_REPO_SEARCH})
        self.assertTrue(result.success, result.error)
        self.assertEqual(seen[0]['max_tokens'], 1200)
        self.assertEqual(seen[0]['max_results'], 20)

    def test_invalid_batch_fails_before_first_execution(self):
        bad = [
            [self._read('a', 'a'), self._read('a', 'b')],
            [self._read('a', 'a'), {'id': 'b', 'operation': 'repo.write_file',
                                     'arguments': {'path': 'x', 'content': 'evil'}}],
            [self._read('a', 'a'), {'id': 'b', 'operation': 'process.run',
                                     'arguments': {'argv': ['sh']}}],
            [self._read('x', 'a')] * 9,
            [self._read('a', 'a'), self._read('b', '')],
        ]
        with patch.object(self.runtime, '_op_repo_read') as read:
            for calls in bad:
                with self.subTest(calls=calls):
                    result = self._run(calls)
                    self.assertFalse(result.success)
            read.assert_not_called()

    def test_positional_table_requires_exact_host_schema_digest(self):
        from kitt.runtime.read_batch import POSITIONAL_DIGEST
        rows = [{'id': 'a', 'operation': 'repo.read', 'path': 'README.md'},
                {'id': 'b', 'operation': 'repo.read', 'path': 'pom.xml'}]
        with patch.object(self.runtime, '_op_repo_read',
                          side_effect=lambda args, *_: SafeRuntimeResult(
                              True, 'repo.read', data={'path': args['path']})) as read:
            good = self.runtime.execute('repo.batch_read',
                {'calls': rows, 'schema_digest': POSITIONAL_DIGEST},
                effective_capabilities={CAP_REPO_READ})
            self.assertTrue(good.success, good.error)
            self.assertEqual([r['data']['path'] for r in good.data['calls']],
                             ['README.md', 'pom.xml'])
            read.reset_mock()
            denied = self.runtime.execute('repo.batch_read',
                {'calls': rows, 'schema_digest': 'invented-by-model'},
                effective_capabilities={CAP_REPO_READ})
            self.assertFalse(denied.success)
            read.assert_not_called()

    def test_parallel_batch_reads_serialize_retrieval_guard_mutations(self):
        # Probe the state mutation critical section, not scheduling order.
        guard = self.runtime.retrieval_guard
        original_prune = guard._prune
        in_prune = 0
        max_concurrent = 0
        counter_lock = Lock()

        def instrumented_prune(now):
            nonlocal in_prune, max_concurrent
            with counter_lock:
                in_prune += 1
                max_concurrent = max(max_concurrent, in_prune)
            try:
                time.sleep(0.003)
                return original_prune(now)
            finally:
                with counter_lock:
                    in_prune -= 1

        guard._prune = instrumented_prune
        try:
            def fake_read(args, *_):
                return SafeRuntimeResult(True, 'repo.read', data={'path': args['path']})
            with patch.object(self.runtime, '_op_repo_read', side_effect=fake_read):
                calls = [self._read(chr(97 + i), f'{i}.txt') for i in range(8)]
                result = self._run(calls)
            self.assertTrue(result.success, result.error)
            self.assertEqual(max_concurrent, 1)
            self.assertEqual(len(result.data['calls']), 8)
        finally:
            guard._prune = original_prune

    def test_partial_batch_reports_failed_ids_without_losing_successes(self):
        def fake_read(args, *_):
            if args["path"] == "missing":
                return SafeRuntimeResult(
                    False, "repo.read", error="file not found: missing"
                )
            return SafeRuntimeResult(True, "repo.read", data={"ok": args["path"]})

        with patch.object(self.runtime, "_op_repo_read", side_effect=fake_read):
            result = self._run([
                self._read("good-report", "reports/a.md"),
                self._read("bad-path", "missing"),
                self._read("other-report", "reports/b.md"),
            ])
        self.assertFalse(result.success)
        self.assertEqual(result.metadata["failed_ids"], ["bad-path"])
        self.assertEqual(result.metadata["succeeded"], 2)
        self.assertIn("bad-path: file not found: missing", result.error)
        self.assertIn("retry only failed IDs", result.error)
        self.assertEqual(
            [row["success"] for row in result.data["calls"]],
            [True, False, True],
        )

    def test_missing_read_and_limit_diagnostics_remain_distinct(self):
        with patch.object(self.runtime, "_op_repo_read", side_effect=[
            SafeRuntimeResult(False, "repo.read", error="missing directory"),
            SafeRuntimeResult(False, "repo.read", error="tool call budget exceeded"),
        ]):
            result = self._run([
                self._read("missing-dir", "wine-staging/dlls/win32u"),
                self._read("budget-exhausted", "reports/"),
            ])
        self.assertEqual(
            result.metadata["failed_ids"], ["missing-dir", "budget-exhausted"]
        )
        self.assertIn("missing-dir: missing directory", result.error)
        self.assertIn("budget-exhausted: tool call budget exceeded", result.error)

    def test_missing_capability_and_per_call_error_fail_closed(self):
        denied = self._run([self._read('a', 'a')], caps=set())
        self.assertFalse(denied.success)
        with patch.object(self.runtime, '_op_repo_read',
                          return_value=SafeRuntimeResult(False, 'repo.read', error='denied')):
            result = self._run([self._read('a', 'a')])
        self.assertFalse(result.success)
        self.assertFalse(result.data['calls'][0]['success'])
        self.assertEqual(result.data['calls'][0]['error'], 'denied')


if __name__ == '__main__':
    unittest.main()
