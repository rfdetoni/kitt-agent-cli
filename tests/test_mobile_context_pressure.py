import unittest

from kitt.context.tool_receipts import compact_consumed_tool_results, mobile_context_under_pressure
from kitt.llm.providers.kitt_reverse_proxy import normalize_native_tool_messages
from kitt.llm.providers.openai_responses import _responses_input


class MobileContextPressureTests(unittest.TestCase):
    def test_pressure_threshold(self):
        self.assertFalse(mobile_context_under_pressure(749, 1000))
        self.assertTrue(mobile_context_under_pressure(750, 1000))
        self.assertFalse(mobile_context_under_pressure(1000, 0))

    def test_compaction_preserves_native_call_and_status(self):
        messages = [
            {"role": "assistant", "content": '<kitt-tool>{"id":"call_1","name":"read_file","arguments":{"path":"x.py"}}</kitt-tool>'},
            {"role": "user", "content": "read_file result from the host.\nHOST_STATUS: success\n" + "line of source code\n" * 500},
        ]
        self.assertEqual(compact_consumed_tool_results(messages), 1)
        self.assertIn("HOST_STATUS: success", messages[1]["content"])
        normalized = normalize_native_tool_messages(messages)
        self.assertEqual(normalized[1]["role"], "tool")
        self.assertEqual(normalized[1]["tool_call_id"], "call_1")
        items = _responses_input(messages, [{"name": "read_file"}], False)
        self.assertEqual([item["type"] for item in items], ["function_call", "function_call_output"])
        self.assertEqual(items[1]["call_id"], "call_1")

    def test_user_prompt_is_not_a_receipt(self):
        messages = [{"role": "user", "content": "Please read the source code. " * 300}]
        original = messages[0]["content"]
        self.assertEqual(compact_consumed_tool_results(messages), 0)
        self.assertEqual(messages[0]["content"], original)
