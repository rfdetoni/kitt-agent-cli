"""Regression coverage for the bounded in-process ACP approval bridge."""
import asyncio
import threading
import unittest

from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import ApprovalRequired, TurnCompleted, TurnCancelled
from kitt.core.turn_execution_guard import TurnExecutionGuard
from kitt.core.turn_processor import TurnProcessor


class InlineApprovalBridgeTests(unittest.IsolatedAsyncioTestCase):
    def make_processor(self, producer):
        processor = TurnProcessor.__new__(TurnProcessor)
        processor._active_conversations = set()
        processor._active_conversations_lock = threading.Lock()
        processor.turn_guard = TurnExecutionGuard()
        processor.run_turn = producer
        return processor

    async def test_two_approvals_keep_one_producer(self):
        observed = []
        decisions = []

        def producer(cmd):
            observed.append(cmd.turn_id)
            for name in ("first", "second"):
                yield ApprovalRequired(turn_id=cmd.turn_id,
                                       conversation_id=cmd.conversation_id,
                                       approval_request_id=name)
                observed.append(cmd._inline_approval())
            yield TurnCompleted(response="done")

        async def approve(event):
            decisions.append(event.approval_request_id)
            await asyncio.sleep(0)
            return "grant-" + event.approval_request_id

        cmd = TurnCommand(conversation_id="c", prompt="write two files")
        processor = self.make_processor(producer)

        async def collect():
            return [event async for event in processor.arun_turn_with_approval(cmd, approve)]

        events = await asyncio.wait_for(collect(), timeout=5)
        self.assertEqual(decisions, ["first", "second"])
        self.assertEqual(observed, [cmd.turn_id, "grant-first", "grant-second"])
        self.assertIsInstance(events[-1], TurnCompleted)
        self.assertFalse(hasattr(cmd, "_inline_approval"))

    async def test_denied_decision_is_not_reused(self):
        def producer(cmd):
            yield ApprovalRequired(turn_id=cmd.turn_id, approval_request_id="denied")
            if cmd._inline_approval() is None:
                yield TurnCancelled(reason="denied")

        async def deny(_event):
            return None

        processor = self.make_processor(producer)
        cmd = TurnCommand(conversation_id="c", prompt="write")

        async def collect():
            return [event async for event in processor.arun_turn_with_approval(cmd, deny)]

        events = await asyncio.wait_for(collect(), timeout=5)
        self.assertIsInstance(events[-1], TurnCancelled)
