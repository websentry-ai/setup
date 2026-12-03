"""The policy cache's tool list must expire: only a reply carrying tools_to_check refreshes last_synced."""

import json
from datetime import datetime, timedelta

import pytest

from tests.conftest import tool_module

HOOKS = ["claude-code/hooks", "cursor", "copilot/hooks", "augment/hooks", "antigravity/hooks", "codex/hooks"]


@pytest.fixture(params=HOOKS)
def hook(request, tmp_path, monkeypatch):
    module = tool_module(request.param)
    monkeypatch.setattr(module, "POLICY_CACHE_FILE", tmp_path / ".policy_cache.json")
    if hasattr(module, "RUNNING_CLOUD"):
        monkeypatch.setattr(module, "RUNNING_CLOUD", False)
    return module


def _write(module, **cache):
    module.POLICY_CACHE_FILE.write_text(json.dumps(cache))


def _read(module):
    return json.loads(module.POLICY_CACHE_FILE.read_text())


def _old():
    return (datetime.utcnow() - timedelta(hours=1)).isoformat() + "Z"


def test_reply_without_tool_list_keeps_stale_cache_stale(hook):
    old = _old()
    _write(hook, last_synced=old, tools_to_check=["Bash"], policy_check_failure_action="allow")

    hook._cache_policies_from_response({"policy_check_failure_action": "allow"})

    cache = _read(hook)
    assert cache["last_synced"] == old
    assert cache["tools_to_check"] == ["Bash"]
    assert hook.is_cache_stale(cache)


def test_reply_with_tool_list_refreshes_cache(hook):
    _write(hook, last_synced=_old(), tools_to_check=["Bash"], policy_check_failure_action="allow")

    hook._cache_policies_from_response({"tools_to_check": ["Bash", "Read"], "policy_check_failure_action": "allow"})

    cache = _read(hook)
    assert cache["tools_to_check"] == ["Bash", "Read"]
    assert not hook.is_cache_stale(cache)


def test_first_reply_without_tool_list_leaves_cache_unsynced(hook):
    hook._cache_policies_from_response({"policy_check_failure_action": "block"})

    assert "last_synced" not in _read(hook)
    assert hook.load_policy_cache() is None
