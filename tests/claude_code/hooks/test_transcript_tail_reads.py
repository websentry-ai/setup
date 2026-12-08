import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.conftest import tool_module

unbound = tool_module("claude-code/hooks")


def _read_back(data, block):
    with patch.object(unbound, "_REVERSE_READ_BLOCK", block):
        blocks = list(unbound._reverse_line_blocks(io.BytesIO(data)))
    return b"\n".join(reversed(blocks))


class TestReverseLineBlocks(unittest.TestCase):
    def test_yields_every_byte_in_whole_lines(self):
        cases = [
            b"",
            b"one",
            b"one\ntwo\n",
            b"one\ntwo",
            b"\n\n\n",
            b"short\n" + b"x" * 50 + b"\nshort\n",  # a line longer than several blocks
            b"abcdefg\nhij",  # a newline on a block edge
            b"abcdefgh\nij\n",  # a newline just past a block edge
        ]
        for data in cases:
            for block in (1, 2, 7, 8, 9, 64):
                with self.subTest(data=data, block=block):
                    self.assertEqual(_read_back(data, block), data)

    def test_blocks_hold_only_whole_lines(self):
        data = b"\n".join(b"line-%d" % i for i in range(50)) + b"\n"
        with patch.object(unbound, "_REVERSE_READ_BLOCK", 16):
            blocks = list(unbound._reverse_line_blocks(io.BytesIO(data)))
        lines = [line for block in reversed(blocks) for line in block.split(b"\n") if line]
        self.assertEqual(lines, [b"line-%d" % i for i in range(50)])


def _prompt(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _tool_result():
    return {"type": "user", "toolUseResult": {"stdout": "ok"},
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}


class TestTranscriptPromptFallback(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.transcript = Path(self._tmp.name) / "session.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def _recent(self, entries, n=5, block=64):
        self.transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        with patch.object(unbound, "load_existing_logs", lambda: []), \
                patch.object(unbound, "_REVERSE_READ_BLOCK", block):
            return unbound.get_recent_user_prompts_for_session("sess", n, str(self.transcript))

    def test_returns_the_last_n_typed_prompts_oldest_first(self):
        entries = []
        for i in range(8):
            entries += [_prompt("prompt %d" % i), _tool_result(),
                        {"type": "assistant", "message": {"role": "assistant", "content": []}}]
        self.assertEqual(self._recent(entries, n=3), ["prompt 5", "prompt 6", "prompt 7"])

    def test_fewer_prompts_than_asked_returns_them_all(self):
        self.assertEqual(self._recent([_prompt("a"), _tool_result(), _prompt("b")]), ["a", "b"])

    def test_a_prompt_longer_than_a_block_is_read_whole(self):
        long_text = "y" * 500
        self.assertEqual(self._recent([_prompt("a"), _prompt(long_text)], block=16), ["a", long_text])

    def test_a_partial_last_line_is_skipped(self):
        self.transcript.write_text(json.dumps(_prompt("a")) + "\n" + '{"type": "user", "mess',
                                   encoding="utf-8")
        with patch.object(unbound, "load_existing_logs", lambda: []):
            out = unbound.get_recent_user_prompts_for_session("sess", 5, str(self.transcript))
        self.assertEqual(out, ["a"])

    def test_a_line_nested_too_deep_to_parse_is_skipped(self):
        self.transcript.write_text(json.dumps(_prompt("a")) + "\n" + "[" * 100000 + "]" * 100000 + "\n",
                                   encoding="utf-8")
        with patch.object(unbound, "load_existing_logs", lambda: []):
            out = unbound.get_recent_user_prompts_for_session("sess", 5, str(self.transcript))
        self.assertEqual(out, ["a"])


def _assistant(i):
    return {"type": "assistant", "requestId": "req-%d" % i,
            "message": {"id": "msg-%d" % i, "role": "assistant", "content": []}}


def _skill_load(slug):
    return {"type": "user", "toolUseResult": {"success": True, "commandName": unbound.UNBOUND_SKILL_PREFIX + slug},
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "loaded"}]}}


class TestSkillFactsAcrossBlocks(unittest.TestCase):
    def test_small_blocks_give_the_same_facts(self):
        entries = [_skill_load("before-compact"), {"type": "system", "subtype": "compact_boundary"},
                   _skill_load("out-of-window")]
        entries += [_assistant(i) for i in range(unbound.SKILL_LOADED_WINDOW + 1)]
        entries += [_prompt("filler " * 40), _skill_load("in-window"), _assistant(999)]
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "session.jsonl"
            transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
            for block in (16, 64, 300, 1 << 20):
                with self.subTest(block=block), patch.object(unbound, "_REVERSE_READ_BLOCK", block):
                    facts = unbound.read_skill_facts(str(transcript))
                    self.assertEqual(facts, {"loaded": {"in-window"}, "session_count": 3})


if __name__ == "__main__":
    unittest.main()
