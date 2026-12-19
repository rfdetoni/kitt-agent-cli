import json

from kitt.index.repository import RepositoryIndex
from kitt.interface.cli.main import main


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


def test_cli_signature_is_offline_and_no_body(tmp_path, capsys):
    (tmp_path / "a.py").write_text("def endpoint(x: int):\n    return 'private_body'\n", encoding="utf-8")
    assert main(["code", "signature", "endpoint", "--root", str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["results"][0]["qualified_name"] == "endpoint"
    assert "private_body" not in str(result)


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


def test_quoted_short_symbol_cli_context(tmp_path, capsys):
    (tmp_path / "code.py").write_text("def a():\n    return b()\ndef b():\n    return 42\n", encoding="utf-8")
    assert main(["code", "context", "Read `a`", "--root", str(tmp_path), "--budget", "1000"]) == 0
    text = capsys.readouterr().out
    assert "def a()" in text
    assert "not_found:symbol:Read" not in text
