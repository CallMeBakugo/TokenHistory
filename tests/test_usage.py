import json
import os
from contextlib import closing
from datetime import date, timedelta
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

    def snapshot(self, month=11):
        latest = usage.refresh(self.db)[1]
        first = date(2026, month, 1)
        last = first + timedelta(days=27)
        return latest | usage.period(self.db, first, last)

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
        with closing(sqlite3.connect(self.history)) as reopened:
            self.assertEqual(usage.period(reopened, date(2026, 11, 1), date(2026, 11, 30))["days"], expected)

    def test_reopen_clears_owners_even_for_deleted_logs(self):
        append(self.log, response("a", 15, 15, "2026-11-03T15:00:00Z"))
        self.snapshot()
        self.log.unlink()
        with self.db:
            self.db.execute("update files set owner=?", (self.log.name,))
            self.db.execute("insert into files (id,owner) values (?,?)", (b"old", "old-session-id"))
        self.db.close()
        with closing(usage.ledger(self.history)) as db:
            self.assertEqual(db.execute("select count(*),count(owner) from files").fetchone(), (2, 0))
            self.assertEqual(db.execute("select sum(tokens) from events").fetchone()[0], 15)
        history = self.history.read_bytes()
        self.assertNotIn(self.log.name.encode(), history)
        self.assertNotIn(b"old-session-id", history)

    def test_threadless_replay_after_resume_keeps_owners_private(self):
        first = response("a", 15, 15, "2026-11-03T15:00:00Z")
        second = response("b", 25, 10, "2026-11-03T15:01:00Z")
        del first["payload"]["thread_id"], second["payload"]["thread_id"]
        meta = {"type": "session_meta", "payload": {"id": "private-session-id"}}
        append(self.log, {}, meta, first)
        fallback = self.logs / "rollout-fallback.jsonl"
        append(fallback, first)
        self.assertEqual(self.snapshot()["days"], {"2026-11-03": 30})
        self.assertEqual(self.db.execute("select count(owner) from files").fetchone()[0], 0)
        self.db.close()
        self.db = self.enterContext(closing(usage.ledger(self.history)))
        append(self.log, first, second)
        append(fallback, first)
        with patch.object(usage, "BLOCK_BYTES", 16), patch.object(usage, "SCAN_BYTES", 32):
            self.assertEqual(self.snapshot()["days"], {"2026-11-03": 40})
        append(self.logs / "rollout-copy.jsonl", meta, first, second)
        self.assertEqual(self.snapshot()["days"], {"2026-11-03": 40})
        self.assertEqual(self.db.execute("select count(owner) from files").fetchone()[0], 0)
        history = self.history.read_bytes()
        self.assertNotIn(b"private-session-id", history)
        self.assertNotIn(fallback.name.encode(), history)

    def test_legacy_repeat_and_partial_write(self):
        append(self.log, legacy(100, 10, "2026-06-01T12:03:00Z"),
               legacy(100, 10, "2026-06-01T12:04:10Z"))
        event = json.dumps(legacy(110, 10, "2026-06-01T12:05:00Z")).encode()
        with self.log.open("ab") as stream:
            stream.write(event[:50])
        self.assertEqual(self.snapshot(6)["days"], {"2026-06-01": 10})
        with self.log.open("ab") as stream:
            stream.write(event[50:] + b"\n")
        self.assertEqual(self.snapshot(6)["days"], {"2026-06-01": 20})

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
        history = self.snapshot(12)
        self.assertEqual(history["days"], {"2026-12-04": 90})
        self.assertTrue(history["partial"])

    def test_bounded_records_for_plain_and_compressed_sources(self):
        event = json.dumps(response("small", 43, 43, "2026-11-03T15:00:00Z")).encode()
        records = b"x" * (usage.MAX_RECORD * 3) + b"\n" + event + b"\n"
        for compressed in (False, True):
            path = self.logs / ("rollout-archive.jsonl.zst" if compressed else "rollout-plain.jsonl")
            path.write_bytes(zstd.compress(records) if compressed else records)
            history = self.snapshot()
            self.assertTrue(history["partial"])
            self.assertEqual(history["days"], {"2026-11-03": 43})
            path.unlink()

    def test_nonregular_rollout_rejected(self):
        os.mkfifo(self.log)
        with self.assertRaises(ValueError):
            list(usage.scan_log(self.db, self.log))

    def test_archive_continues_across_batches_and_worker_restart(self):
        first = json.dumps(response("a", 10, 10, "2026-11-03T15:00:00Z")).encode() + b"\n"
        second = json.dumps(response("b", 30, 20, "2026-11-03T16:00:00Z")).encode() + b"\n"
        archive = self.logs / "rollout-archive.jsonl.zst"
        archive.write_bytes(zstd.compress(first) + zstd.compress(second))
        with patch.object(usage, "SCAN_BYTES", 1), patch.object(usage, "BLOCK_BYTES", 32):
            steps = usage.scan_log(self.db, archive)
            while not self.db.execute("select count(*) from events").fetchone()[0]:
                self.assertEqual(next(steps), (False, True))
            steps.close()
            self.assertFalse(self.db.in_transaction)
            with closing(sqlite3.connect(self.history)) as db:
                steps = list(usage.scan_log(db, archive))
                self.assertIn((False, True), steps)
                self.assertEqual(steps[-1], (False, False))
                self.assertEqual(db.execute("select sum(tokens) from events").fetchone()[0], 30)
                self.assertEqual(list(usage.scan_log(db, archive)), [(False, False)])

    def test_hermes_page_and_deltas_commit_together(self):
        self.hermes.mkdir()
        source = self.hermes / "state.db"
        with closing(sqlite3.connect(source)) as src, src:
            src.execute("""create table sessions(id, started_at, ended_at, api_call_count,
                        input_tokens,output_tokens,cache_read_tokens,cache_write_tokens)""")
            src.executemany("insert into sessions values (?, 1793718000, 1793718000, 1, 10, 0, 0, 0)",
                            [(str(i),) for i in range(7)])
        with patch.object(usage, "HERMES_ROWS", 2):
            steps = usage.scan_hermes(self.db, source)
            self.assertEqual(next(steps), (False, True))
            steps.close()
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.db.execute("select sum(tokens) from hermes_days").fetchone()[0], 20)
            with closing(sqlite3.connect(self.history)) as db:
                self.assertEqual(len(list(usage.scan_hermes(db, source))), 3)
                self.assertEqual(db.execute("select sum(tokens) from hermes_days").fetchone()[0], 70)
                with closing(sqlite3.connect(source)) as src, src:
                    src.execute("update sessions set input_tokens=11")
                list(usage.scan_hermes(db, source))
                self.assertEqual(db.execute("select sum(tokens) from hermes_days").fetchone()[0], 77)

    def test_old_ranges_and_totals_are_paged(self):
        base = date(2000, 1, 1)
        days = [(base + timedelta(days=i)).isoformat() for i in range(800)]
        with self.db:
            self.db.executemany("insert into hermes_days values (?, 10)", ((day,) for day in days))
            self.db.executemany("insert into uncertain values (?, ?)",
                                ((day, last) for i, day in enumerate(days) for last in days[i+1:i+12]))
        page = usage.period(self.db, base + timedelta(days=100), base + timedelta(days=130))
        self.assertEqual(len(page["days"]), 31)
        self.assertEqual(len(page["approx"]), 32)
        self.assertLess(len(json.dumps(page)), usage.MAX_REPLY)
        self.assertLess(page["approx"][0][0], page["start"])
        self.assertGreater(page["approx"][-1][1], page["end"])
        with self.assertRaises(ValueError):
            usage.period(self.db, base, base + timedelta(days=31))


if __name__ == "__main__":
    unittest.main()
