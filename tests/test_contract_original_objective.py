from __future__ import annotations

from types import SimpleNamespace

from kitt.goals.contract_execution import build_contract_prompt, prepare_contract_step
from kitt.goals.models import ContractItem, Goal


class _State:
    def get(self, key):
        return None

    def delete(self, key):
        raise AssertionError("No state should be deleted in this test")


def test_contract_step_keeps_original_objective_for_final_validation():
    objective = "Reverse engineer 2.1.308 and create pseudoC under reimplement/pseudoc."
    goal = Goal(
        id="goal_test", conversation_id="conversation_test", objective=objective,
        state="RUNNING", token_budget=None, max_turns=12, max_wall_seconds=600,
        tokens_used=0, turns_used=0, continuations_used=0,
        success_criteria=["original request"], capabilities=[],
    )
    item = ContractItem(
        id="item_test", goal_id=goal.id, position=0, local_id="T01",
        kind="task", title="Inspect ELF inventory",
        prompt="Inspect ELF headers and record the inventory only.",
        validation_prompt="Verify the inventory JSON exists.",
        criteria=["Inventory exists"], paths=["analysis/inventory.json"],
        check_ids=[], depends_on=[], status="RUNNING",
    )
    runtime = SimpleNamespace(goals=SimpleNamespace(
        current_item=lambda goal_id: item,
        contract_items=lambda goal_id: [item],
    ))

    step = prepare_contract_step(runtime, goal, _State())
    assert step.goal.objective == objective
    assert step.goal.success_criteria == item.criteria
    prompt = build_contract_prompt(runtime, goal, step, None)
    assert prompt.startswith(item.prompt)
    assert "reimplement/pseudoc" not in prompt.split("[KITT CONTRACT PROGRESS]")[0]


def test_current_item_keeps_explicit_short_user_version_on_retry():
    from dataclasses import replace

    from kitt.goals.contract_execution import ContractStep

    objective = "Crie um projeto estilo Arkanoid em Angular 21."
    item = SimpleNamespace(
        local_id="T01", prompt="Scaffold the game using Angular.",
        check_ids=[], status="RUNNING",
    )
    runtime = SimpleNamespace(goals=SimpleNamespace(contract_items=lambda _: [item]))
    goal = SimpleNamespace(id="goal", objective=objective)
    step = ContractStep(item, goal, "completion", None)
    for resume in (None, {"tool_output": "approved"}):
        prompt = build_contract_prompt(runtime, goal, step, resume)
        assert prompt.count(objective) == 1
        assert "current item scope only" in prompt
        assert "do not substitute newer versions" in prompt
    step = replace(step, goal=SimpleNamespace(objective="x" * 2000))
    assert "x" * 2000 not in build_contract_prompt(runtime, goal, step, None)
    item.prompt = objective
    step = replace(step, goal=goal)
    assert build_contract_prompt(runtime, goal, step, None).count(objective) == 1


def test_planner_scopes_specialized_guidance_to_applicable_requests():
    from kitt.goals.contract import ContractPlanner

    regular = ContractPlanner._planning_prompt("Create an Angular 21 game")
    assert "re.lab.analyze" not in regular
    assert "Preserve explicit version pins" in regular
    assert "produce real project files" in regular
    specialized = ContractPlanner._planning_prompt("Export Ghidra pseudocode from the ELF")
    assert "re.lab.analyze" in specialized
    assert "reimplement/pseudoc/manifest.json" in specialized
