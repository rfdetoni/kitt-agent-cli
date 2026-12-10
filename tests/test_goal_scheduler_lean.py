from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
import pytest
from kitt.goals.scheduler import GoalScheduler, LeaseLostError


def test_wake_tolerates_loop_closing_between_check_and_notification():
    class ClosingLoop:
        closed = False

        def is_closed(self):
            return self.closed

        def call_soon_threadsafe(self, callback):
            self.closed = True
            raise RuntimeError("Event loop is closed")

    scheduler = GoalScheduler(None, None, lambda goal: None)
    scheduler._loop_ref = ClosingLoop()
    scheduler.wake()


def test_wake_preserves_runtime_errors_from_a_live_loop():
    class LiveLoop:
        def is_closed(self):
            return False

        def call_soon_threadsafe(self, callback):
            raise RuntimeError("unexpected failure")

    scheduler = GoalScheduler(None, None, lambda goal: None)
    scheduler._loop_ref = LiveLoop()
    with pytest.raises(RuntimeError, match="unexpected failure"):
        scheduler.wake()


def test_scheduler_reuses_worker_and_supervises_lease_without_heartbeat_threads():
    release = threading.Event()
    workers = []
    heartbeats = []

    def executor(goal, **kwargs):
        workers.append(threading.get_ident())
        assert release.wait(2)
        return {"status": "INCOMPLETE"}

    scheduler = GoalScheduler(None, None, executor, lease_duration_seconds=1)
    scheduler._owns_lease = lambda *_: True

    def renew(*args):
        heartbeats.append(args)
        release.set()
        return True

    scheduler._heartbeat_lease_once = renew
    try:
        goal = SimpleNamespace(id="goal")
        scheduler._execute_with_heartbeat(goal, "lease")
        scheduler._execute_with_heartbeat(goal, "lease")
        assert heartbeats == [("goal", "lease")]
        assert len(set(workers)) == 1
        assert not any(t.name.startswith("kitt-goal-heartbeat") for t in threading.enumerate())
        scheduler._owns_lease = lambda *_: False
        with pytest.raises(LeaseLostError):
            scheduler._execute_with_heartbeat(goal, "stale")
        assert len(workers) == 2, "stale leases must never enter the executor"
    finally:
        scheduler.stop()
    assert scheduler._execution_pool is None
    scheduler._owns_lease = lambda *_: True
    with pytest.raises(LeaseLostError, match="stopped"):
        scheduler._execute_with_heartbeat(goal, "lease")


def test_scheduler_wake_interrupts_idle_deadline_wait():
    async def run():
        scheduler = GoalScheduler(None, None)
        runs = []
        scheduler.check_and_execute_due = lambda: runs.append(True)
        scheduler._next_delay = lambda: 30
        scheduler.start()
        try:
            for _ in range(100):
                if runs:
                    break
                await asyncio.sleep(.01)
            assert runs == [True]
            scheduler.wake()
            for _ in range(100):
                if len(runs) == 2:
                    break
                await asyncio.sleep(.01)
            assert runs == [True, True]
            scheduler.stop()
            scheduler.start()
            for _ in range(100):
                if len(runs) == 3:
                    break
                await asyncio.sleep(.01)
            assert runs == [True, True, True]
            assert scheduler._running
        finally:
            scheduler.stop()
            await asyncio.sleep(0)

    asyncio.run(run())


def test_scheduler_continuations_use_bounded_jittered_backoff(monkeypatch):
    monkeypatch.setattr("kitt.goals.scheduler.random.uniform", lambda *_: 1.0)
    scheduler = GoalScheduler(None, None)
    assert [scheduler._continuation_delay(n) for n in (0, 1, 2, 10)] == [5, 10, 20, 160]
