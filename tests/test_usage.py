import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from compression import zstd
from unittest.mock import patch

import usage


def response(response_id, cumulative, tokens, stamp):
    return {
        "type": "token_usage_record",
        "timestamp": stamp,
        "payload": {
            "thread_id": "example-thread",
            "response_id": response_id,
            "usage": {
                "input_tokens": tokens - 2,
                "cached_input_tokens": 4,
                "output_tokens": 2,
                "reasoning_output_tokens": 1,
                "total_tokens": tokens,
            },
            "thread_token_usage": {"total_tokens": cumulative},
        },
    }


def legacy(cumulative, tokens, stamp):
    return {
        "type": "event_msg",
        "timestamp": stamp,
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {"total_tokens": tokens},
                "total_token_usage": {"total_tokens": cumulative},
            },
        },
    }


def append(path, *records):
    with path.open("ab") as stream:
        for record in records:
            stream.write(json.dumps(record).encode() + b"\n")


class UsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.codex = root / "codex"
        self.hermes = root / "hermes"
        environment = {
            "HOME": str(root),
            "CODEX_HOME": str(self.codex),
            "HERMES_HOME": str(self.hermes),
            "TZ": "America/New_York",
        }
        self.addCleanup(time.tzset)
        self.enterContext(patch.dict(os.environ, environment))
        time.tzset()
        self.history = root / "state" / "history.sqlite3"
        self.db = usage.ledger(self.history)
        self.addCleanup(self.db.close)
        self.logs = self.codex / "sessions"
        self.logs.mkdir(parents=True)
        self.log = self.logs / "rollout-example.jsonl"

    def snapshot(self):
        return usage.refresh(self.db)[1]

    def test_responses_survive_copy_compression_and_deletion(self):
        first = response("a", 15, 15, "2026-11-03T04:59:00Z")
        second = response("a", 30, 15, "2026-11-03T05:01:00Z")
        append(self.log, first, legacy(15, 15, first["timestamp"]), first, second)
        self.assertEqual(self.snapshot()["days"], {"2026-11-02": 15, "2026-11-03": 15})

        fork = self.logs / "rollout-fork.jsonl"
        append(fork, first, second, response("b", 39, 9, second["timestamp"]))
        archive = self.codex / "archived_sessions"
        archive.mkdir()
        (archive / "rollout-example.jsonl.zst").write_bytes(zstd.compress(self.log.read_bytes()))
        self.log.unlink()
        expected = {"2026-11-02": 15, "2026-11-03": 24}
        self.assertEqual(self.snapshot()["days"], expected)
        fork.unlink()
        with sqlite3.connect(self.history) as reopened:
            self.assertEqual(usage.refresh(reopened)[1]["days"], expected)

    def test_legacy_repeat_and_partial_write(self):
        append(self.log, legacy(100, 10, "2026-06-01T12:03:00Z"),
               legacy(100, 10, "2026-06-01T12:04:10Z"))
        event = json.dumps(legacy(110, 10, "2026-06-01T12:05:00Z")).encode()
        with self.log.open("ab") as stream:
            stream.write(event[:50])
        self.assertEqual(self.snapshot()["days"], {"2026-06-01": 10})
        with self.log.open("ab") as stream:
            stream.write(event[50:] + b"\n")
        self.assertEqual(self.snapshot()["days"], {"2026-06-01": 20})

    def test_hermes_profile_with_counters_spanning_midnight(self):
        profile = self.hermes / "profiles" / "example"
        profile.mkdir(parents=True)
        source = sqlite3.connect(profile / "state.db")
        self.addCleanup(source.close)
        source.executescript("""
            CREATE TABLE sessions (id, started_at, ended_at, api_call_count, input_tokens,
                                   output_tokens, cache_read_tokens, cache_write_tokens);
            CREATE TABLE session_model_usage (session_id, model, billing_provider, billing_base_url,
                billing_mode, task, first_seen, last_seen, api_call_count, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens);
            INSERT INTO sessions VALUES ('s', unixepoch('2026-11-01T23:00:00-05:00'), NULL, 3, 90, 10, 20, 0);
            INSERT INTO session_model_usage VALUES ('s','model','provider','','','task',
                unixepoch('2026-11-01T23:00:00-05:00'), unixepoch('2026-11-02T12:00:00-05:00'),
                3, 90, 10, 20, 0);
        """)
        self.assertEqual(self.snapshot()["days"], {"2026-11-02": 120})
        self.assertEqual(self.snapshot()["approx"], [("2026-11-01", "2026-11-02")])
        with source:
            source.execute("""UPDATE session_model_usage SET last_seen=unixepoch('2026-11-03T15:00:00-05:00'),
                              api_call_count=4, input_tokens=120""")
        self.assertEqual(self.snapshot()["days"], {"2026-11-02": 120, "2026-11-03": 30})

    def test_bad_archive_keeps_other_sources_available(self):
        append(self.log, response("c", 90, 90, "2026-12-04T12:00:00Z"))
        (self.logs / "rollout-broken.jsonl.zst").write_bytes(b"invalid")
        history = self.snapshot()
        self.assertEqual(history["days"], {"2026-12-04": 90})
        self.assertTrue(history["partial"])


if __name__ == "__main__":
    unittest.main()
