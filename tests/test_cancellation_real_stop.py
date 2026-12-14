from kitt.composition.turn import build_turn_processor
import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import TurnCancelled, TurnCompleted, TurnStarted
import kitt.core.turn_processor as turn_processor_module

async def _collect_async(stream):
    return [event async for event in stream]


class TestCancellationRealStop(unittest.TestCase):
    def test_turn_cancellation_aborts_processing_immediately(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
            processor = build_turn_processor(root_dir=tmp_dir)
            cmd = TurnCommand(conversation_id="conv_1", prompt="Long running task", turn_id="turn_abc")

            # 1. Trigger cancellation
            cancel_events = list(processor.cancel_turn("turn_abc", reason="User pressed Ctrl+C"))

            self.assertIn("turn_abc", processor.cancelled_turns)
            self.assertEqual(len(cancel_events), 1)
            self.setIsInstance(cancel_events[0], TurnCancelled)
            self.assertEqual(cancel_events[0].reason, "User pressed Ctrl+C")

            # 2. Executing run_turn for a cancelled turn should abort immediately
            run_events = list(processor.run_turn(cmd))
            # Start event is emitted, then loop checks cancelled_turns and exits immediately
            self.assertNotIn("turn_abc", processor.cancelled_turns, "Cancelled turn should be cleaned up after turn aborts")
            self.assertFalse(any(isinstance(e, TurnCompleted) for e in run_events), "TurnCompleted must NOT be emitted after cancellation")


    def test_ctrl_c_does_not_block_next_prompt(self):
        async def scenario():
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
                processor = build_turn_processor(root_dir=tmp_dir)
                blocked = threading.Event()
                release_old = threading.Event()

                def fake_run_turn(cmd):
                    if cmd.turn_id == "turn_old":
                        blocked.set()
                    yield TurnStarted(
                        turn_id=cmd.turn_id,
                        conversation_id=cmd.conversation_id,
                        prompt=cmd.prompt,
                    )
                    if cmd.turn_id == "turn_old":
                        release_old.wait(timeout=5)
                        yield TurnCompleted(response="old")
                    else:
                        yield TurnCompleted(response="new")

                processor.run_turn = fake_run_turn
                old_stream = processor.arun_turn(
                    TurnCommand(
                        conversation_id="conv_1",
                        prompt="old",
                        turn_id="turn_old",
                    )
                )
                first = await anext(old_stream)
                self.assertIsInstance(first, TurnStarted)
                self.assertTrue(blocked.wait(timeout=1))

                list(
                    processor.cancel_turn(
                        "turn_old",
                        reason="User pressed Ctrl+C",
                        conversation_id="conv_1",
                    )
                )
                closing_old = asyncio.create_task(old_stream.aclose())
                await asyncio.sleep(0)

                new_events = await asyncio.wait_for(
                    _collect_async(
                        processor.arun_turn(
                            TurnCommand(
                                conversation_id="conv_1",
                                prompt="new",
                                turn_id="turn_new",
                            )
                        )
                    ),
                    timeout=1,
                )
                self.assertTrue(
                    any(
                        isinstance(event, TurnCompleted)
                        and event.response == "new"
                        for event in new_events
                    )
                )

                release_old.set()
                await asyncio.wait_for(closing_old, timeout=3)

        asyncio.run(scenario())

    def test_cancelled_blocked_turns_do_not_exhaust_global_prompt_capacity(self):
        async def scenario():
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
                processor = build_turn_processor(root_dir=tmp_dir)
                release_blocked = threading.Event()

                def fake_run_turn(cmd):
                    yield TurnStarted(
                        turn_id=cmd.turn_id,
                        conversation_id=cmd.conversation_id,
                        prompt=cmd.prompt,
                    )
                    if cmd.turn_id.startswith("turn_blocked_"):
                        release_blocked.wait(timeout=5)
                        yield TurnCompleted(response="blocked")
                    else:
                        yield TurnCompleted(response="recovered")

                processor.run_turn = fake_run_turn
                blocked_streams = []
                closing = []
                try:
                    for index in range(4):
                        stream = processor.arun_turn(
                            TurnCommand(
                                conversation_id=f"conv_{index}",
                                prompt="blocked",
                                turn_id=f"turn_blocked_{index}",
                            )
                        )
                        self.assertIsInstance(await anext(stream), TurnStarted)
                        blocked_streams.append(stream)

                    closing = [
                        asyncio.create_task(stream.aclose())
                        for stream in blocked_streams
                    ]
                    await asyncio.sleep(0)

                    recovered = await asyncio.wait_for(
                        _collect_async(
                            processor.arun_turn(
                                TurnCommand(
                                    conversation_id="conv_recovered",
                                    prompt="new prompt",
                                    turn_id="turn_recovered",
                                )
                            )
                        ),
                        timeout=1,
                    )
                    self.assertTrue(
                        any(
                            isinstance(event, TurnCompleted)
                            and event.response == "recovered"
                            for event in recovered
                        )
                    )
                finally:
                    release_blocked.set()
                    if closing:
                        await asyncio.wait_for(
                            asyncio.gather(*closing),
                            timeout=3,
                        )
                    processor.close()

        asyncio.run(scenario())

    def test_cancelled_producer_quarantine_remains_bounded(self):
        async def scenario():
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir:
                processor = build_turn_processor(root_dir=tmp_dir)
                release_blocked = threading.Event()

                def fake_run_turn(cmd):
                    yield TurnStarted(
                        turn_id=cmd.turn_id,
                        conversation_id=cmd.conversation_id,
                        prompt=cmd.prompt,
                    )
                    if cmd.turn_id.startswith("blocked"):
                        release_blocked.wait(timeout=5)
                        yield TurnCompleted(response="blocked")
                    else:
                        yield TurnCompleted(response="recovered")

                processor.run_turn = fake_run_turn
                with (
                    patch.object(
                        turn_processor_module,
                        "_TURN_SLOTS",
                        threading.BoundedSemaphore(1),
                    ),
                    patch.object(
                        turn_processor_module,
                        "_TURN_THREAD_SLOTS",
                        threading.BoundedSemaphore(2),
                    ),
                ):
                    streams = []
                    closings = []
                    try:
                        for index in range(2):
                            stream = processor.arun_turn(
                                TurnCommand(
                                    conversation_id=f"conv_bounded_{index}",
                                    prompt="blocked",
                                    turn_id=f"blocked_{index}",
                                )
                            )
                            self.assertIsInstance(await anext(stream), TurnStarted)
                            streams.append(stream)
                            closings.append(asyncio.create_task(stream.aclose()))
                            await asyncio.sleep(0)

                        third = processor.arun_turn(
                            TurnCommand(
                                conversation_id="conv_third",
                                prompt="third",
                                turn_id="third",
                            )
                        )
                        first_event = asyncio.create_task(anext(third))
                        with self.assertRaises(asyncio.TimeoutError):
                            await asyncio.wait_for(
                                asyncio.shield(first_event),
                                timeout=0.1,
                            )

                        release_blocked.set()
                        await asyncio.wait_for(asyncio.gather(*closings), timeout=3)

                        started = await asyncio.wait_for(first_event, timeout=1)
                        self.assertIsInstance(started, TurnStarted)
                        remaining = await asyncio.wait_for(
                            _collect_async(third),
                            timeout=1,
                        )
                        self.assertTrue(
                            any(
                                isinstance(event, TurnCompleted)
                                and event.response == "recovered"
                                for event in remaining
                            )
                        )
                    finally:
                        release_blocked.set()
                        if closings:
                            await asyncio.gather(*closings, return_exceptions=True)
                        processor.close()

        asyncio.run(scenario())

    def setIsInstance(self, obj, cls):
        self.assertTrue(isinstance(obj, cls), f"Expected instance of {cls}, got {type(obj)}")

if __name__ == "__main__":
    unittest.main()
