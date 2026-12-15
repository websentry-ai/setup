"""
AI-GATEWAY-5E9: the SessionStart claude.ai connector refresh logged
"claude.ai connector refresh failed: [Errno 32] Broken pipe" for every user
without claude.ai connectors. Its poll never found one, the timeout killed the
hidden `claude`, and the next mcp_status write hit the dead pipe.

Driven through main(): SessionStart for the dispatch gate, and
`--refresh-claude-ai-connectors <session>` for the refresh itself, against a
fake `claude` on PATH.
"""

import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.conftest import tool_module

unbound = tool_module("claude-code/hooks")

FAKE_CLAUDE = r'''#!%s
import json, os, sys
mode = os.environ.get("FAKE_CLAUDE_MODE", "none")
if mode == "disabled" and "--debug" in sys.argv and os.environ.get("CLAUDE_CODE_DEBUG_LOGS_DIR"):
    log_path = os.environ["CLAUDE_CODE_DEBUG_LOGS_DIR"]
    if os.environ.get("FAKE_CLAUDE_LOG_AS_FOLDER"):
        os.makedirs(log_path, exist_ok=True)
        log_path = os.path.join(log_path, "session.txt")
    with open(log_path, "a") as log:
        reason = os.environ.get("FAKE_CLAUDE_REASON") or "Disabled: API-key auth precedence active"
        log.write("2026-12-08T10:00:00.123Z [DEBUG] [claudeai-mcp] " + reason + "\n")
if mode == "spoofed" and "--debug" in sys.argv and os.environ.get("CLAUDE_CODE_DEBUG_LOGS_DIR"):
    with open(os.environ["CLAUDE_CODE_DEBUG_LOGS_DIR"], "a") as log:
        log.write('2026-12-08T10:00:00Z [DEBUG] MCP server "local": stderr: '
                  '[claudeai-mcp] Disabled: text from a local server\n')
for line in sys.stdin:
    req = json.loads(line)
    if mode == "slow":
        import time
        time.sleep(30)
    rid = req["request_id"]
    if mode == "garbage":
        print("not json", flush=True)
        continue
    if req["request"]["subtype"] == "initialize":
        body = {}
    else:
        servers = [] if mode in ("none", "disabled", "spoofed") else [{
            "name": "claude.ai Linear", "scope": "claudeai",
            "config": {"type": "claudeai-proxy", "url": "https://mcp.example/linear"}}]
        body = {"mcpServers": servers}
    print(json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": rid, "response": body}}), flush=True)
''' % sys.executable

SESSION = "sess-5e9"


class _RefreshCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "claude"
        fake.write_text(FAKE_CLAUDE)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.error_log = self.root / "hooks" / "error.log"
        self.cache_dir = self.root / "hooks" / "claude-ai-connectors"
        self.config_path = self.root / ".claude.json"
        self.reports = []
        env = {"PATH": "%s%s%s" % (bin_dir, os.pathsep, os.environ.get("PATH", "")),
               "HOME": str(self.root), "XDG_CACHE_HOME": str(self.root / "cache"),
               "FAKE_CLAUDE_MODE": "none", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop",
               "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1"}
        for p in (
            patch.dict(os.environ, env),
            patch.object(unbound, "ERROR_LOG", self.error_log),
            patch.object(unbound, "CLAUDE_AI_CONNECTORS_CACHE_DIR", self.cache_dir),
            patch.object(unbound, "CLAUDE_MCP_CONFIG_PATH", self.config_path),
            patch.object(unbound, "_CONFIG_DIR", self.root / ".claude"),
            patch.object(unbound, "MANAGED_SETTINGS_DIRS", [self.root / "managed"]),
            patch.object(unbound, "CLAUDE_AI_CONNECTORS_REFRESH_TIMEOUT_SECONDS", 2),
            patch.object(unbound, "get_api_key", lambda: None),
            patch.object(unbound, "report_error_to_gateway",
                         lambda message, *a, **k: self.reports.append(message)),
        ):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop(unbound.CLAUDE_AI_CONNECTORS_REFRESH_ENV, None)

    def tearDown(self):
        self._tmp.cleanup()

    def ever_connected(self, names):
        self.config_path.write_text(json.dumps({"claudeAiMcpEverConnected": names}))

    def errors(self):
        return self.error_log.read_text() if self.error_log.exists() else ""

    def run_refresh(self, mode):
        os.environ["FAKE_CLAUDE_MODE"] = mode
        with patch.object(sys, "argv", ["unbound.py", "--refresh-claude-ai-connectors", SESSION]):
            start = time.monotonic()
            unbound.main()
            return time.monotonic() - start

    def session_start_spawns(self):
        calls = []
        with patch.object(unbound, "_device_serial", lambda: None), \
                patch.object(unbound, "_dispatch_discovery", lambda: None), \
                patch.object(unbound, "_dispatch_skills_sync", lambda *a: None), \
                patch.object(unbound, "_emit", lambda text: True), \
                patch.object(unbound.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd)), \
                patch.object(sys, "argv", ["unbound.py"]), \
                patch.object(sys, "stdin", io.StringIO(json.dumps(
                    {"hook_event_name": "SessionStart", "session_id": SESSION, "source": "startup"}))):
            unbound.main()
        return [c for c in calls if "--refresh-claude-ai-connectors" in c
                or "refresh-claude-ai-connectors" in c]


class TestRefreshDispatchGate(_RefreshCase):
    def test_no_ever_connected_key_spawns_no_refresh(self):
        self.config_path.write_text(json.dumps({"numStartups": 3}))
        self.assertEqual(self.session_start_spawns(), [])
        self.assertEqual(self.errors(), "")

    def test_empty_ever_connected_spawns_no_refresh(self):
        self.ever_connected([])
        self.assertEqual(self.session_start_spawns(), [])

    def test_missing_claude_json_spawns_no_refresh(self):
        self.assertEqual(self.session_start_spawns(), [])

    def test_ever_connected_spawns_refresh(self):
        self.ever_connected(["claude.ai Linear"])
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_skipped_refresh_stores_an_empty_map_for_the_session(self):
        self.ever_connected([])
        self.session_start_spawns()
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})

    def test_skipped_refresh_still_drops_resumed_sessions_old_map(self):
        self.cache_dir.mkdir(parents=True)
        (self.cache_dir / ("%s.json" % SESSION)).write_text(json.dumps({"claude.ai Old": "https://old"}))
        self.ever_connected([])
        self.session_start_spawns()
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})


class TestRefreshRun(_RefreshCase):
    def test_no_connector_within_timeout_stores_an_empty_map_and_records_why(self):
        # Ever-connected but the list never filled: an empty map for the session, and one line that tells a
        # slow startup apart from a list that never loaded, with no broken pipe.
        self.ever_connected(["claude.ai Linear"])
        elapsed = self.run_refresh("none")
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})
        self.assertNotIn("failed", self.errors())
        self.assertIn("claude.ai connector refresh timed out after 2s: startup answered, no connector listed "
                      "[entrypoint=claude-desktop, host-managed=yes]", self.errors())
        self.assertLess(elapsed, 10)

    def test_slow_startup_is_recorded_as_such(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("slow")
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})
        self.assertNotIn("failed", self.errors())
        self.assertIn("claude.ai connector refresh timed out after 2s: claude did not answer startup",
                      self.errors())

    def test_connector_present_writes_session_map(self):
        self.ever_connected(["claude.ai Linear"])
        elapsed = self.run_refresh("linear")
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()),
                         {"claude.ai Linear": "https://mcp.example/linear"})
        self.assertEqual(self.errors(), "")
        self.assertLess(elapsed, 2)

    def test_a_timeout_while_a_listed_connector_is_saved_keeps_the_connector(self):
        self.ever_connected(["claude.ai Linear"])
        clear = unbound._write_claude_ai_connectors_backoff

        def slow_clear(state):
            time.sleep(1.5)  # The timeout fires while the result is being saved.
            clear(state)

        with patch.object(unbound, "CLAUDE_AI_CONNECTORS_REFRESH_TIMEOUT_SECONDS", 1), \
                patch.object(unbound, "_write_claude_ai_connectors_backoff", slow_clear):
            self.run_refresh("linear")
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()),
                         {"claude.ai Linear": "https://mcp.example/linear"})
        self.assertNotIn("timed out", self.errors())

    def test_real_failure_is_still_logged(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("garbage")
        self.assertIn("claude.ai connector refresh failed", self.errors())
        self.assertEqual(len(self.reports), 1)


class TestRefreshBackoff(_RefreshCase):
    """AI-GATEWAY-A28: every SessionStart waited the full timeout where Claude Code had claude.ai connectors off."""

    session_start_spawns = TestRefreshDispatchGate.session_start_spawns

    def test_connectors_turned_off_ends_the_refresh_at_once_and_says_why(self):
        self.ever_connected(["claude.ai Linear"])
        with patch.object(unbound, "CLAUDE_AI_CONNECTORS_REFRESH_TIMEOUT_SECONDS", 8):
            elapsed = self.run_refresh("disabled")
        self.assertLess(elapsed, 5)
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})
        self.assertIn("claude.ai connectors are off in Claude Code (Disabled: API-key auth precedence active): "
                      "refresh skipped for 1h at a time [entrypoint=claude-desktop, host-managed=yes]", self.errors())
        self.assertNotIn("timed out", self.errors())

    def test_each_reason_claude_code_gives_ends_the_refresh_and_is_logged(self):
        # Each line as Claude Code 2.1.341 writes it.
        reasons = ["Disabled: API-key auth precedence active", "Disabled on third-party provider",
                   "Disabled in safe mode", "Disabled via disableClaudeAiConnectors setting",
                   "Disabled via env var", "No access token",
                   "Missing user:mcp_servers scope (scopes=user:inference)"]
        self.ever_connected(["claude.ai Linear"])
        for reason in reasons:
            os.environ["FAKE_CLAUDE_REASON"] = reason
            self.addCleanup(os.environ.pop, "FAKE_CLAUDE_REASON", None)
            with patch.object(unbound, "CLAUDE_AI_CONNECTORS_REFRESH_TIMEOUT_SECONDS", 8):
                self.assertLess(self.run_refresh("disabled"), 5)
            self.assertIn("claude.ai connectors are off in Claude Code (%s): " % reason, self.errors())
        self.assertNotIn("timed out", self.errors())

    def test_a_reason_in_a_log_folder_is_read_too(self):
        self.ever_connected(["claude.ai Linear"])
        os.environ["FAKE_CLAUDE_LOG_AS_FOLDER"] = "1"
        with patch.object(unbound, "CLAUDE_AI_CONNECTORS_REFRESH_TIMEOUT_SECONDS", 8):
            self.assertLess(self.run_refresh("disabled"), 5)
        self.assertIn("connectors are off in Claude Code (Disabled: API-key auth precedence active)", self.errors())

    def test_connectors_turned_off_skips_the_next_sessions_refresh(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("disabled")
        self.assertEqual(self.session_start_spawns(), [])
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})

    def test_three_empty_timeouts_skip_the_next_sessions_refresh(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(2):
            self.run_refresh("none")
        self.assertEqual(len(self.session_start_spawns()), 1)
        self.run_refresh("none")
        self.assertEqual(self.session_start_spawns(), [])

    def test_slow_startups_do_not_count_toward_the_skip(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(3):
            self.run_refresh("slow")
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_a_connectors_off_skip_lapses_after_an_hour_and_logs_the_same_reason_once(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("disabled")
        now = time.time()
        with patch.object(unbound.time, "time", lambda: now + 30 * 60):
            self.assertEqual(self.session_start_spawns(), [])
        with patch.object(unbound.time, "time", lambda: now + 61 * 60):
            self.assertEqual(len(self.session_start_spawns()), 1)
            self.run_refresh("disabled")
            self.assertEqual(self.session_start_spawns(), [])
        self.assertEqual(self.errors().count("connectors are off"), 1)

    def test_signing_in_to_another_account_ends_the_skip(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("disabled")
        self.config_path.write_text(json.dumps({"claudeAiMcpEverConnected": ["claude.ai Linear"],
                                                "oauthAccount": {"accountUuid": "a-2", "organizationUuid": "o-2"}}))
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_a_new_connector_ends_the_skip(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(3):
            self.run_refresh("none")
        self.assertEqual(self.session_start_spawns(), [])
        self.ever_connected(["claude.ai Linear", "claude.ai Notion"])
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_signing_in_while_the_refresh_runs_ends_its_skip(self):
        self.ever_connected(["claude.ai Linear"])
        read_reason = unbound._claude_ai_connectors_off_reason

        def sign_in_then_read(debug_log):
            self.config_path.write_text(json.dumps({"claudeAiMcpEverConnected": ["claude.ai Linear"],
                                                    "oauthAccount": {"accountUuid": "a-2"}}))
            return read_reason(debug_log)

        with patch.object(unbound, "_claude_ai_connectors_off_reason", sign_in_then_read):
            self.run_refresh("disabled")
        self.assertIn("connectors are off", self.errors())
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_signing_in_again_to_the_same_account_ends_the_skip(self):
        self.ever_connected(["claude.ai Linear"])
        credentials = self.root / ".claude" / ".credentials.json"
        credentials.parent.mkdir()
        credentials.write_text("{}")
        os.utime(credentials, ns=(1, 1))
        self.run_refresh("disabled")
        self.assertEqual(self.session_start_spawns(), [])
        os.utime(credentials, ns=(2, 2))
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_turning_connectors_back_on_in_settings_ends_the_skip(self):
        self.ever_connected(["claude.ai Linear"])
        settings = self.root / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"disableClaudeAiConnectors": True}))
        with patch.object(unbound, "_CONFIG_DIR", settings.parent):
            self.run_refresh("disabled")
            self.assertEqual(self.session_start_spawns(), [])
            settings.write_text(json.dumps({}))
            self.assertEqual(len(self.session_start_spawns()), 1)

    def test_a_skip_after_empty_refreshes_grows_from_an_hour(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(3):
            self.run_refresh("none")
        now = time.time()
        with patch.object(unbound.time, "time", lambda: now + 61 * 60):
            self.assertEqual(len(self.session_start_spawns()), 1)
            self.run_refresh("none")
        with patch.object(unbound.time, "time", lambda: now + 61 * 60 + 90 * 60):
            self.assertEqual(self.session_start_spawns(), [])
        with patch.object(unbound.time, "time", lambda: now + 61 * 60 + 2 * 3600 + 60):
            self.assertEqual(len(self.session_start_spawns()), 1)

    def test_empty_refreshes_never_skip_for_more_than_four_hours(self):
        # A claude.ai outage can end at any time, so the connector map is never stale for long.
        self.ever_connected(["claude.ai Linear"])
        for _ in range(8):
            self.run_refresh("none")
        now = time.time()
        with patch.object(unbound.time, "time", lambda: now + 4 * 3600 + 60):
            self.assertEqual(len(self.session_start_spawns()), 1)

    def test_a_reason_inside_another_line_is_not_taken_as_claude_codes(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("spoofed")
        self.assertNotIn("connectors are off", self.errors())
        self.assertNotIn("text from a local server", self.errors())
        self.assertIn("timed out", self.errors())

    def test_a_skip_from_another_kind_of_session_does_not_apply(self):
        # Learned in a Claude Desktop session (the test default); a CLI session still refreshes.
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("disabled")
        with patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            os.environ.pop("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST")
            self.assertEqual(len(self.session_start_spawns()), 1)
        self.assertEqual(self.session_start_spawns(), [])

    def test_a_listed_connector_clears_the_miss_count(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(2):
            self.run_refresh("none")
        self.run_refresh("linear")
        self.run_refresh("none")
        self.assertEqual(len(self.session_start_spawns()), 1)


class TestRefreshOnConnectorCall(_RefreshCase):
    """A connector call the session's map lacks shows connectors work: it ends the skip and looks once more."""

    def tool_call_spawns(self):
        calls = []
        event = {"hook_event_name": "PreToolUse", "tool_name": "mcp__claude_ai_Linear__list_issues",
                 "tool_input": {"q": "x"}, "cwd": str(self.root), "session_id": SESSION}
        with patch.object(unbound, "load_policy_cache", lambda: {"tools_to_check": [], "ts": 0}), \
                patch.object(unbound, "is_cache_stale", lambda c: False), \
                patch.object(unbound, "get_recent_user_prompts_for_session", lambda *a, **k: []), \
                patch.object(unbound, "_get_session_model", lambda *a, **k: "auto"), \
                patch.object(unbound, "_is_approval_retry", lambda *a, **k: False), \
                patch.object(unbound, "build_account_identity", lambda *a, **k: {}), \
                patch.object(unbound, "_dispatch_mcp_server_scan", lambda *a, **k: None), \
                patch.object(unbound, "_dispatch_mcp_diagnostic", lambda *a, **k: None), \
                patch.object(unbound, "send_to_hook_api", lambda body, key: {"decision": "allow"}), \
                patch.object(unbound.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd)):
            unbound.process_pre_tool_use(event, "API_KEY")
        return [c for c in calls if "--refresh-claude-ai-connectors" in c
                or "refresh-claude-ai-connectors" in c]

    def test_a_connector_call_during_a_skip_ends_it_and_refreshes_the_session_once(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(3):
            self.run_refresh("none")
        self.assertEqual(self.session_start_spawns(), [])
        self.assertEqual(len(self.tool_call_spawns()), 1)
        self.run_refresh("none")
        self.assertEqual(self.tool_call_spawns(), [])
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_a_resumed_session_may_refresh_once_more_on_a_connector_call(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(3):
            self.run_refresh("none")
        self.session_start_spawns()
        self.assertEqual(len(self.tool_call_spawns()), 1)
        for _ in range(3):
            self.run_refresh("none")
        self.assertEqual(self.session_start_spawns(), [])
        self.assertEqual(len(self.tool_call_spawns()), 1)

    def test_a_connector_call_keeps_the_reason_so_it_is_not_logged_again(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("disabled")
        self.session_start_spawns()
        self.assertEqual(len(self.tool_call_spawns()), 1)
        self.run_refresh("disabled")
        self.assertEqual(self.errors().count("connectors are off"), 1)

    def test_a_connector_call_while_the_refresh_runs_does_not_start_another(self):
        self.ever_connected(["claude.ai Linear"])
        self.assertEqual(len(self.session_start_spawns()), 1)
        self.assertEqual(self.tool_call_spawns(), [])

    def test_a_connector_call_with_its_url_mapped_does_not_refresh(self):
        self.ever_connected(["claude.ai Linear"])
        self.run_refresh("linear")
        self.assertEqual(self.tool_call_spawns(), [])


class TestPruneRace(_RefreshCase):
    """AI-GATEWAY-BC3 and others: another session's hook pruned a map between the prune's glob and its stat."""

    session_start_spawns = TestRefreshDispatchGate.session_start_spawns

    def other_map_vanishes(self):
        # Another session's map that another hook deletes just after this one lists the folder.
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        other = self.cache_dir / "other-session.json"
        other.write_text("{}")
        real_stat = Path.stat

        def stat(path, *args, **kwargs):
            if path == other:
                other.unlink(missing_ok=True)
            return real_stat(path, *args, **kwargs)

        return patch.object(Path, "stat", stat)

    def test_connector_found_saves_the_map_and_clears_the_skip(self):
        self.ever_connected(["claude.ai Linear"])
        for _ in range(3):
            self.run_refresh("none")
        self.assertEqual(self.session_start_spawns(), [])
        with self.other_map_vanishes():
            self.run_refresh("linear")
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()),
                         {"claude.ai Linear": "https://mcp.example/linear"})
        self.assertNotIn("failed", self.errors())
        self.assertEqual(len(self.session_start_spawns()), 1)

    def test_timeout_saves_an_empty_map_without_a_write_error(self):
        self.ever_connected(["claude.ai Linear"])
        with self.other_map_vanishes():
            self.run_refresh("none")
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})
        self.assertNotIn("failed", self.errors())

    def test_skipped_refresh_saves_an_empty_map_without_a_dispatch_error(self):
        self.ever_connected([])
        with self.other_map_vanishes():
            self.session_start_spawns()
        self.assertEqual(json.loads((self.cache_dir / ("%s.json" % SESSION)).read_text()), {})
        self.assertNotIn("failed", self.errors())


if __name__ == "__main__":
    unittest.main()
