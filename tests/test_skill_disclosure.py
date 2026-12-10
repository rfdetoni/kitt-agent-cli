from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from kitt.skills.requirements import requirements_met
from kitt.skills.skill_manager import SkillManager
from kitt.skills.discovery import SkillDiscovery
from kitt.skills.loader import ProgressiveSkillLoader


def _content(requirements=None, body="instruction", name="fixture"):
    field = "" if requirements is None else "requires: " + json.dumps(requirements) + "\n"
    return f"---\nname: {name}\ndescription: fixture coding\n{field}---\n{body}"


def test_requirements_are_fail_closed_and_do_not_disclose_environment(monkeypatch):
    monkeypatch.setenv("PRIVATE_SKILL_ENV", "never disclose this")
    with patch("kitt.skills.requirements.shutil.which", side_effect=lambda name: "/bin/git" if name == "git" else None):
        assert requirements_met(_content({"bins": ["git"], "env": ["PRIVATE_SKILL_ENV"], "config": ["enabled"]}), {"enabled": True})
        assert not requirements_met(_content({"bins": ["missing"]}))
        assert not requirements_met(_content({"env": ["ABSENT_ENV"]}))
        assert not requirements_met(_content({"config": ["enabled"]}), {"enabled": False})
        assert not requirements_met(_content({"unknown": []}))
        assert not requirements_met(_content({"bins": "git"}))
        assert not requirements_met("---\nrequires: malformed\n---\nbody")


def test_workspace_precedence_trust_and_paged_read(tmp_path):
    manager = SkillManager(str(tmp_path), persistence_enabled=False)
    manager.project_skills_dir = tmp_path / "managed"
    manager.global_skills_dir = tmp_path / "personal"
    for base, body in [(manager.project_skills_dir, "project"), (manager.global_skills_dir, "personal"),
                       (manager.workspace_skills_dir, "workspace" + "x" * 8000)]:
        skill = base / "fixture"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(_content(body=body))
    with patch.object(manager, "get_active_skills", return_value=["fixture"]):
        assert manager.list_skills()[0].source == "workspace"
        with pytest.raises(PermissionError):
            manager.read_skill("fixture")
        with patch.object(manager, "is_workspace_skill_trusted", return_value=True):
            complete = _content(body="workspace" + "x" * 8000)
            assert manager.read_skill("fixture") == complete[:4000]
            assert manager.read_skill("fixture", offset=4000) == complete[4000:8000]
            with pytest.raises(ValueError):
                manager.read_skill("fixture", limit=4001)
            with pytest.raises(ValueError):
                manager.read_skill("../fixture")
            descriptors = SkillDiscovery(manager=manager).discover([manager.workspace_skills_dir])
            selected = ProgressiveSkillLoader().select(descriptors, "fixture coding", max_skills=1)
            assert selected and "x" * 100 not in str(selected)


def test_unavailable_skill_is_removed_before_prompt_index(tmp_path):
    root = tmp_path / "skills" / "fixture"
    root.mkdir(parents=True)
    (root / "SKILL.md").write_text(_content({"bins": ["kitt-unavailable-binary-for-test"]}))
    assert all(skill.name != "fixture" for skill in SkillDiscovery().discover([root.parent]))
