"""Operator isolation reaches private state, providers and global skill loading."""
from pathlib import Path

import pytest

from kitt.security.private_state import kitt_home, workspace_state_dir


def test_operator_state_override_is_shared_without_changing_home(monkeypatch, tmp_path):
    from kitt.adapters.providers.auth import CredentialStore
    from kitt.adapters.providers.catalog import ProviderCatalogService
    from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
    from kitt.skills.skill_manager import SkillManager
    from kitt.extensions.plugins.loader import PluginLoader

    original_home = Path.home()
    state = tmp_path / "private"
    monkeypatch.setenv("KITT_HOME", str(state))
    assert kitt_home() == state
    assert workspace_state_dir(tmp_path).is_relative_to(state)
    assert CredentialStore().auth_file == state / "auth.json"
    assert ProviderCatalogService().cache_dir == state / "cache"
    assert PluginLoader(str(tmp_path)).global_plugins_dir == state / "plugins"
    assert ProviderEndpointTrustStore().path == state / "provider-endpoints.json"
    skills = SkillManager(str(tmp_path), persistence_enabled=False)
    assert skills.global_skills_dir == state / "skills"
    assert skills.project_skills_dir.is_relative_to(state)
    assert Path.home() == original_home
    assert state.stat().st_mode & 0o077 == 0


def test_override_rejects_symlink_ancestors_and_non_dedicated_roots(monkeypatch, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    for root in (link / "state", Path.home(), Path("/")):
        monkeypatch.setenv("KITT_HOME", str(root))
        with pytest.raises(PermissionError):
            kitt_home()
    assert not (real / "state").exists()
