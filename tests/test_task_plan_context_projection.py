from __future__ import annotations

from kitt.core.task_plan import TaskPlanCoordinator


def test_task_plan_context_uses_copy_on_write_and_reuses_unchanged_host_state():
    class NoDeepcopy(dict):
        def __deepcopy__(self, memo):
            raise AssertionError("context must not deepcopy unrelated evidence")

    coordinator = TaskPlanCoordinator.__new__(TaskPlanCoordinator)
    coordinator.ledger = object()
    coordinator.host_state = lambda *_: {"state": "ready"}
    coordinator._plan_snapshot = lambda *_: None
    coordinator.verification_snapshot = lambda *_, **__: {"status": "unobserved"}
    evidence = NoDeepcopy(id="file-evidence", body_ref={"text": "contents"})
    envelope = {"segments": [evidence]}
    projected = coordinator.context(envelope, "conversation", "turn")
    assert envelope == {"segments": [evidence]}
    assert projected["segments"][0] is evidence
    assert projected["segments"] is not envelope["segments"]
    assert coordinator.context(projected, "conversation", "turn") is projected
