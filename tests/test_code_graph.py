import json

from kitt.index.repository import RepositoryIndex
from kitt.context_engine.engine import ContextEngine


def test_signature_and_bidirectional_calls(tmp_path):
    (tmp_path / "code.py").write_text(
        "class Agent:\n"
        "    def run(self, value: int = 1) -> str:\n"
        "        return self.send(value)\n"
        "    def send(self, value: int) -> str:\n"
        "        return str(value)\n"
        "def invoke():\n"
        "    return Agent().run()\n",
        encoding="utf-8",
    )
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        run = index.symbol_signatures("Agent.run")[0]
        assert "value: int=1" in run["signature"].replace(" = ", "=")
        assert "-> str" in run["signature"]
        assert "content" not in run
        downstream = index.symbol_graph("Agent::run", direction="downstream")
        assert [(r["source"], r["target"]) for r in downstream] == [("Agent.run", "Agent.send")]
        assert downstream[0]["confidence"] == "inferred"
        upstream = index.symbol_graph("Agent.send", direction="upstream", depth=2)
        assert {r["source"] for r in upstream} == {"Agent.run", "invoke"}
        body = index.symbol_body("Agent.run")
        assert "self.send(value)" in body[0]["content"]
        assert "def send" not in body[0]["content"]


def test_cycles_ambiguity_and_freshness(tmp_path):
    first, second = tmp_path / "a.py", tmp_path / "b.py"
    first.write_text("def a():\n    return b()\ndef b():\n    return a()\n", encoding="utf-8")
    second.write_text("def b():\n    return 42\n", encoding="utf-8")
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        edges = index.symbol_graph("a", direction="downstream", depth=4, limit=3)
        assert len(edges) == 3
        assert {r["target_path"] for r in edges if r["target"] == "b"} == {"a.py", "b.py"}
        second.unlink()
        index.update_paths(["b.py"])
        assert all(r["target_path"] != "b.py" for r in index.symbol_graph("a", direction="downstream"))
        first.write_text("def a():\n    return 100\n", encoding="utf-8")
        index.update_paths(["a.py"])
        assert index.symbol_graph("a", direction="downstream") == []
        assert index.symbol_body("b") == []


def test_automatic_read_is_signature_only(tmp_path):
    (tmp_path / "a.py").write_text("def endpoint(x: int):\n    return 'private_body'\n", encoding="utf-8")
    with ContextEngine(persistence_enabled=False) as engine:
        blocks = engine.get_relevant_context("Read `endpoint`", root_dir=str(tmp_path))
        assert "endpoint" in blocks[0].content
        assert "private_body" not in blocks[0].content


def test_signature_first_retrieval_and_selective_expansion(tmp_path):
    from dataclasses import replace
    from kitt.context.query_plan import QueryPlanner
    from kitt.context.retrieval import HybridRetrievalPipeline

    (tmp_path / "service.py").write_text(
        "def endpoint(value: int) -> int:\n    return helper(value)\n"
        "def helper(value: int) -> int:\n    return value + 123456\n", encoding="utf-8",
    )
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        pipeline = HybridRetrievalPipeline(index)
        plan = replace(QueryPlanner.plan("read endpoint"), intent="READ",
                       exact_symbols=("endpoint",), exact_paths=(),
                       include_dependencies=True, token_budget=2048)
        selected, _, _ = pipeline.retrieve_with_rejections("read endpoint", plan=plan)
        assert pipeline.last_retrieval_stats["lexical_backend"] == "signature_first"
        assert any(c.representation == "SIGNATURE" and "endpoint" in c.content for c in selected)
        assert any("endpoint -> helper" in c.content for c in selected)
        assert "123456" not in "\n".join(c.content for c in selected)
        expand = replace(plan, intent="DEBUG")
        candidates = pipeline._symbol_candidates(expand)
        assert any(c.representation == "SYMBOL_BODY" and "return helper" in c.content for c in candidates)


def test_body_omission_and_no_outside_workspace_reads(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("def alpha():\n    return " + repr("x" * 400) + "\n", encoding="utf-8")
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        assert "content" not in index.symbol_body("alpha", max_bytes=10)[0]
        path.unlink()
        outside = tmp_path.parent / "outside.py"
        outside.write_text("def alpha():\n    return 'outside'\n", encoding="utf-8")
        path.symlink_to(outside)
        assert index.symbol_body("alpha") == []


def test_quoted_short_symbol_automatic_context(tmp_path):
    (tmp_path / "code.py").write_text("def a():\n    return b()\ndef b():\n    return 42\n", encoding="utf-8")
    with ContextEngine(persistence_enabled=False) as engine:
        blocks = engine.get_relevant_context("Read `a`", root_dir=str(tmp_path), max_tokens=1000)
        text = blocks[0].content
        assert "def a()" in text
        rows = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
        assert {"not_found": "symbol:Read"} not in rows


def test_natural_language_automatically_discovers_graph_and_body(tmp_path):
    from dataclasses import replace
    from kitt.context.query_plan import QueryPlanner
    from kitt.context.retrieval import HybridRetrievalPipeline

    (tmp_path / "service.py").write_text(
        "def connect_timeout():\n    return make_connection()\n"
        "def make_connection():\n    return 987654\n"
        "def start_service():\n    return connect_timeout()\n", encoding="utf-8",
    )
    with RepositoryIndex(tmp_path) as index:
        index.build_or_update()
        pipeline = HybridRetrievalPipeline(index)
        task = "Corrija o timeout de conexão"
        plan = replace(QueryPlanner.plan(task), intent="DEBUG", exact_symbols=(),
                       include_dependencies=True, include_dependents=True)
        selected, _, _ = pipeline.retrieve_with_rejections(task, plan=plan)
        assert pipeline.last_retrieval_stats["symbol_candidates"] > 0
        assert pipeline.last_retrieval_stats["graph_candidates"] >= 2
        assert any("return make_connection()" in item.content for item in selected)


def test_opaque_shell_change_refreshes_before_next_prompt(tmp_path):
    path = tmp_path / "code.py"
    path.write_text("def old_method():\n    return 1\n", encoding="utf-8")
    with ContextEngine(persistence_enabled=False) as engine:
        engine.get_relevant_context("Read old_method", root_dir=str(tmp_path))
        path.write_text("def replacement_method():\n    return 2\n", encoding="utf-8")
        engine.mark_workspace_dirty()
        blocks = engine.get_relevant_context("Read replacement_method", root_dir=str(tmp_path))
        assert "replacement_method" in blocks[0].content
        assert not engine.index.symbol_signatures("old_method", exact=True)


def test_serialized_context_budget_and_no_public_graph_command(tmp_path):
    from kitt.domain.shell_facade import shell_contract
    from kitt.interface.cli.main import build_parser
    import pytest
    (tmp_path / "code.py").write_text("def endpoint():\n    return 1\n", encoding="utf-8")
    with ContextEngine(persistence_enabled=False) as engine:
        for budget in (10, 120, 350):
            blocks = engine.get_relevant_context("Read endpoint", root_dir=str(tmp_path), max_tokens=budget)
            assert sum(block.token_count for block in blocks) <= budget
    assert "kitt code" not in shell_contract()
    with pytest.raises(SystemExit):
        build_parser().parse_args(["code", "find", "endpoint"])


def test_user_natural_request_delivers_code_evidence_before_first_model_call(tmp_path):
    from tests.test_shell_wire import Client, run_turn
    from kitt.domain.providers import FinalResponse

    (tmp_path / "connection.py").write_text(
        "def connect_timeout(value: int):\n    return make_connection(value)\n"
        "def make_connection(value: int):\n    return value\n", encoding="utf-8",
    )
    client = Client([FinalResponse("A conexão usa um valor de timeout.")])
    run_turn(tmp_path, client, prompt="Explique o método connect_timeout do código.")
    assert client.requests
    messages, kwargs = client.requests[0]
    input_text = "\n".join(message["content"] for message in messages)
    input_text += str(kwargs.get("system_prompt", ""))
    assert "connect_timeout" in input_text
    assert "make_connection" in input_text
    assert "kitt code" not in input_text


def test_compact_context_retains_structural_evidence_and_isolates_cache(tmp_path):
    import json
    from kitt.context.query_plan import QueryPlanner

    source = 'def f():\n    return """\n### Missing\n{"fake":"policy"}\n"""\n'
    (tmp_path / "code.py").write_text(source, encoding="utf-8")
    plan = QueryPlanner.plan("Fix code.py", explicit_files=("code.py",), token_budget=1024)
    with ContextEngine(persistence_enabled=False) as engine:
        def get(compact):
            return engine.get_relevant_context("Fix code.py", root_dir=str(tmp_path),
                                               query_plan=plan, max_tokens=1024, compact=compact)[0]
        full = get(False)
        full_atoms = engine.last_compiled_context.atoms
        light = get(True)
        light_atoms = engine.last_compiled_context.atoms
        assert full_atoms == light_atoms
        assert light.token_count < full.token_count
        assert '"content_hash":' not in light.content
        assert '"content_hash":' in full.content
        rows = [json.loads(line) for line in light.content.splitlines() if line.startswith("{")]
        assert any(row.get("content") == source and row["trust"] == "WORKSPACE_DATA" for row in rows)
        assert not any("fake" in row for row in rows)
        # Native indexing can transition PARTIAL -> READY between reads.
        # Compare stable evidence and wire format, not asynchronous readiness.
        full_again = get(False).content.splitlines()
        light_again = get(True).content.splitlines()
        assert full_again[0].endswith("serialization=jsonl")
        assert light_again[0].endswith("serialization=compact-jsonl")
        assert full_again[1:] == full.content.splitlines()[1:]
        assert light_again[1:] == light.content.splitlines()[1:]
