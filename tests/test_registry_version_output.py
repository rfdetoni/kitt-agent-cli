"""Real registry-log regression and strict semantic compaction boundaries."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kitt.artifacts.store import ArtifactStore
from kitt.domain.tokens import TokenCounter
from kitt.history.service import HistoryService
from kitt.native.output import OutputOptimizer
from kitt.native.registry_versions import compact_registry_versions

ACTUAL = (Path(__file__).parent / "data" / "npm-angular-version-registry.txt").read_text()
BATCH = ["sh", "-c", "npm view @angular/core@21 version && npm view @angular/cli@21 version && npm view angular version"]


class Unchanged:
    def compress_output(self, _argv, stdout, stderr, _returncode, **_kw):
        return {"output": stdout + stderr, "changed": False, "family": "generic"}


def test_actual_angular_registry_batch_retains_distinct_versions_and_complete_raw_artifact(tmp_path):
    history = HistoryService(str(tmp_path))
    conversation = history.new_conversation("registry versions")
    store = ArtifactStore(str(tmp_path), history.db)
    try:
        result = OutputOptimizer(Unchanged()).optimize(
            BATCH, ACTUAL, "", 0, store, history.workspace_id, conversation["id"],
            raw_total_bytes=len(ACTUAL.encode()), token_budget=3000,
        )
        assert result.family == "registry_versions" and result.changed
        assert "@angular/core@21: highest stable=21.2.28 (46 observed)" in result.output
        assert "@angular/cli@21: highest stable=21.2.34 (48 observed)" in result.output
        assert "angular: highest stable=1.8.3 (1 observed)" in result.output
        assert "not compatibility or pin changes" in result.output
        assert result.full_raw_recoverable and result.raw_artifact_id
        assert store.read_text(result.raw_artifact_id) == ACTUAL
        assert result.output_estimated_tokens < result.raw_estimated_tokens * 0.2
        assert TokenCounter.count_tokens(result.output) < TokenCounter.count_tokens(ACTUAL) * 0.25
        print(f"actual log: {len(ACTUAL)} → {len(result.output)} chars; "
              f"{TokenCounter.count_tokens(ACTUAL)} → {TokenCounter.count_tokens(result.output)} estimated tokens")
    finally:
        store.close()
        history.close()


@pytest.mark.parametrize("argv,output", [
    (BATCH, "21.2.28\n"),  # one bare result cannot identify a three-command batch
    (BATCH, ACTUAL.replace("@angular/core@21.2.28 '21.2.28'", "@angular/core@21.2.28 '21.2.34'")),
    (BATCH, ACTUAL.replace("@angular/core@21.2.28 '21.2.28'", "@angular/core@22.2.28 '22.2.28'")),
    (BATCH, ACTUAL + "unexpected warning\n"),
    (["sh", "-c", "npm view @angular/core@21 version | tail -10"], ACTUAL),
    (["sh", "-c", "echo npm view @angular/core@21 version"], ACTUAL),
    (["sh", "-c", "npm view foo@* version"], ACTUAL),
    (["sh", "-c", "npm view foo@21 version && npm view foo@22 version"], ACTUAL),
    (["npm", "view", "foo@1.2.3", "version", "--json"], json.dumps(["1.2.4"] * 100)),
    (["npm", "view", "foo", "peerDependencies"], ACTUAL),
    (["npm", "view", "foo", "version", "--json"], json.dumps({"version": ["1.2.3"] * 100})),
])
def test_ambiguous_registry_shapes_are_not_projected(argv, output):
    assert compact_registry_versions(argv, output, "", 0) is None


def test_prerelease_and_stable_use_semver_precedence_not_lexicographic_sort():
    versions = ["1.9.0", "1.10.0", "1.10.1", "2.0.0-beta.2", "2.0.0-beta.10", "2.0.0-rc.1"]
    argv = ["sh", "-c", "npm info 'foo@^1.0.0 || >=2.0.0-beta.2' version --json"]
    result = compact_registry_versions(argv, json.dumps(versions * 10), "", 0)
    assert "foo@^1.0.0 || >=2.0.0-beta.2: highest stable=1.10.1" in result["output"]
    assert "highest prerelease=2.0.0-rc.1 (60 observed)" in result["output"]

    argv = ["npm", "show", "foo@next", "version", "--json"]
    result = compact_registry_versions(argv, json.dumps(versions[3:5] * 20), "", 0)
    assert "highest prerelease=2.0.0-beta.10" in result["output"]
    assert "highest stable" not in result["output"]


def test_json_batch_order_and_exact_pin_not_cross_assigned():
    argv = ["sh", "-c", "npm view foo@1 version --json && npm show bar@2 version --json"]
    output = json.dumps(["1.9.0", "1.10.0"] * 30) + "\n" + json.dumps(["2.0.0", "2.9.0"] * 30)
    result = compact_registry_versions(argv, output, "", 0)
    assert "foo@1: highest stable=1.10.0 (60 observed)" in result["output"]
    assert "bar@2: highest stable=2.9.0 (60 observed)" in result["output"]
    assert compact_registry_versions(argv, output + "\n[]", "", 0) is None
    assert compact_registry_versions(argv, json.dumps(["1.0.0"] * 100), "", 0) is None


def test_go_and_pip_reuse_registry_projection_without_reimplementing_pep440():
    go = compact_registry_versions(["sh", "-c", "go list -m -versions example.org/m"],
                                   "example.org/m " + " ".join(f"v1.{n}.0" for n in range(40)) + "\n", "", 0)
    assert "example.org/m: highest stable=v1.39.0 (40 observed)" in go["output"]
    pip = compact_registry_versions(["sh", "-c", "python -m pip index versions demo-pkg"],
                                    "demo_pkg (2.0.0.post1)\nAvailable versions: 2.0.0.post1, "
                                    + ", ".join(f"1.{n}.0" for n in range(40))
                                    + "\n  INSTALLED: 1.2.0\n  LATEST: 2.0.0.post1\n", "", 0)
    assert "pip reported latest=2.0.0.post1 (41 observed); INSTALLED: 1.2.0" in pip["output"]


def test_partial_capture_warnings_failed_command_and_storage_failure_never_claim_maximum():
    store = SimpleNamespace(put=lambda *_a, **_kw: SimpleNamespace(id="art_123"))
    optimizer = OutputOptimizer(Unchanged())
    for kwargs in [{"capture_truncated": True}, {"raw_total_bytes": len(ACTUAL) + 100}]:
        result = optimizer.optimize(BATCH, ACTUAL, "", 0, store, **kwargs)
        assert result.family != "registry_versions" and result.output == ACTUAL
    for status, stderr in [(1, ""), (0, "npm error")]:
        assert compact_registry_versions(BATCH, ACTUAL, stderr, status) is None

    def fail(*_a, **_kw):
        raise OSError("artifact storage unavailable")

    result = optimizer.optimize(BATCH, ACTUAL, "", 0, SimpleNamespace(put=fail))
    assert not result.changed and result.output == ACTUAL
    assert not result.full_raw_recoverable and result.artifact_error
    no_store = optimizer.optimize(BATCH, ACTUAL, "", 0)
    assert not no_store.changed and no_store.output == ACTUAL
