from kitt.context_filter.instruction_selector_core import LazyInstructionSelector


def test_globs_gate_mandatory_optional_and_dependency_rules(tmp_path):
    selector = LazyInstructionSelector(tmp_path)
    python = selector.descriptor("python.md", "---\nname: python\nglobs: [**/*.py]\nalways_apply: true\n---\npython-specific", kind="rule")
    web = selector.descriptor("web.md", "---\nname: web\nglobs: [**/*.js]\nalways_apply: true\n---\nweb-specific", kind="rule")
    root = selector.descriptor("AGENTS.md", "global instructions", kind="agents", mandatory=True)
    selector.discover_optional = lambda: [python, web]
    assert {item.name for item in selector.select([root], target_path="main.py")} == {root.name, python.name}
    assert [item.name for item in selector.select([root], target_path="")] == [root.name]
    assert all(item.name != python.name for item in selector.select([python], target_path="main.js"))
