"""Regression: a disabled child manager must accept zero capacity."""
from unittest.mock import MagicMock
import pytest
from kitt.children.lifecycle import ChildAgentManager

def test_zero_capacity_disabled_manager(tmp_path):
    manager = ChildAgentManager(str(tmp_path), MagicMock(), MagicMock(),
                                max_children=0, enabled=False)
    try:
        assert manager.max_children == 0
        assert not manager.enabled
        assert not manager._pool._threads
    finally:
        manager.close()

def test_zero_capacity_cannot_enable_children(tmp_path):
    manager = ChildAgentManager(str(tmp_path), MagicMock(), MagicMock(),
                                max_children=0, enabled=True)
    try:
        assert not manager.enabled
    finally:
        manager.close()
