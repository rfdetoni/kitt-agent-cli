import copy
import pytest
from benchmarks.compare_small_model import compare


def report(*, latency=100., calls=4, tokens=100, repeat=5):
    scenarios = [dict(scenario=name, repetition=i, fixture_sha256=char*64, trial_protocol_sha256=char*64, passed=True,
                      unchanged_tests=True, validation_strong_network_isolated=True,
                      terminal_event="TurnCompleted", blocked_off_profile_requests=0,
                      wire_model_calls=calls, runtime_direct_model_calls=calls, complete_measured_usage=True,
                      measured_prompt_tokens=tokens, measured_completion_tokens=10,
                      verified_wall_ms=latency)
                 for name, char in (("edit", "a"), ("impact", "b")) for i in range(1, repeat+1)]
    return dict(benchmark_schema="kitt-small-model/2", mode="live", model="qwen-small",
                model_sha256="d"*64, environment_id="test.same-hardware", context_window=4096,
                wire_format="shell", cache_condition="warm", identity_scope="operator_declared",
                repeats=repeat, scenarios=scenarios)


def test_paired_reports_measure_end_to_end_nonregression():
    a, b=report(), report(latency=75., calls=3, tokens=70)
    result=compare(a,b)
    assert result["passed"] is True
    assert result["scenarios"][0]["metrics"]["verified_wall_ms"]["change_pct"] == -25


@pytest.mark.parametrize("key,value", [("model_sha256","e"*64),("environment_id","elsewhere"),
                                       ("cache_condition","uncontrolled"),("context_window",8192),
                                       ("mode","fixture_offline")])
def test_mismatched_identity_is_not_a_comparison(key,value):
    a,b=report(),report(); b[key]=value
    with pytest.raises(ValueError): compare(a,b)


@pytest.mark.parametrize("field,value", [("passed",False),("unchanged_tests",False),
    ("validation_strong_network_isolated",False),("complete_measured_usage",False),
    ("verified_wall_ms",None),("measured_prompt_tokens",None),("blocked_off_profile_requests",1),
    ("runtime_direct_model_calls",2)])
def test_unknown_or_unverified_result_never_certifies_performance(field,value):
    a,b=report(),report(); b["scenarios"][0][field]=value
    result=compare(a,b)
    assert not result["passed"] and not result["performance_comparable"]
    assert result["performance_nonregressed"] is None


def test_regression_in_single_scenario_is_not_hidden_by_other_wins():
    a,b=report(),report(latency=50.)
    for row in b["scenarios"]:
        if row["scenario"] == "impact": row["verified_wall_ms"]=125.
    result=compare(a,b)
    assert result["performance_comparable"] and not result["passed"]


def test_rejects_partial_duplicates_and_changed_fixture():
    a=report()
    b=copy.deepcopy(a); b["scenarios"].pop()
    with pytest.raises(ValueError): compare(a,b)
    b=copy.deepcopy(a); b["scenarios"].append(b["scenarios"][0].copy())
    with pytest.raises(ValueError): compare(a,b)
    b=copy.deepcopy(a); b["scenarios"][0]["fixture_sha256"]="e"*64
    with pytest.raises(ValueError): compare(a,b)
    b=report(repeat=3)
    with pytest.raises(ValueError): compare(b,b)


def test_different_task_protocol_cannot_compare_same_source_files():
    a, b = report(), report()
    for row in b["scenarios"]: row["trial_protocol_sha256"] = "e"*64
    with pytest.raises(ValueError): compare(a,b)
