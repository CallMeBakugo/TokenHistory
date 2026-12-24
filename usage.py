#!/usr/bin/env python3
"""Collect local token counters without storing conversation text."""
import hashlib
import json
import os
import stat
import sqlite3
import sys
from compression import zstd
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from time import monotonic, time


def key(*parts):
    return hashlib.blake2b(json.dumps(parts, separators=(",", ":")).encode(), digest_size=20).digest()


def local_day(stamp):
    try:
        when = datetime.fromisoformat(stamp).astimezone() if isinstance(stamp, str) else datetime.fromtimestamp(stamp)
        return when.date().isoformat() if 2000 <= when.year <= 2100 else None
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def count(value):
    return value if type(value) is int and 0 <= value < 2**53 else 0


def codex_total(usage):
    if not isinstance(usage, dict):
        return 0
    # Codex already includes cached input and reasoning in the main counts.
    return count(usage.get("total_tokens")) or count(usage.get("input_tokens")) + count(usage.get("output_tokens"))


MAX_RECORD = 256 * 1024
SCAN_BYTES = 128 * 1024 * 1024
SCAN_SECONDS = 2
MAX_REPLY = 8192


BLOCK_BYTES = 64 * 1024
HERMES_ROWS = 256


def read_blocks(source, compressed, remaining):
    """Yield bounded work even for concatenated frames with no decoded bytes."""
    decoder = None
    data = b""
    while remaining or data or (decoder is not None and not decoder.needs_input):
        if not data and (decoder is None or decoder.needs_input):
            data = source.read(min(BLOCK_BYTES, remaining))
            if not data:
                break
            remaining -= len(data)
        if not compressed:
            yield data
            data = b""
            continue
        if decoder is None:
            decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 25})
        chunk = decoder.decompress(data, max_length=BLOCK_BYTES)
        data = b""
        if decoder.eof:
            data = decoder.unused_data
            decoder = None
        yield chunk
    if remaining or decoder is not None:
        raise EOFError("Incomplete rollout")


def ledger(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=15)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS events (id BLOB PRIMARY KEY, day TEXT, tokens INTEGER) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS files (id BLOB PRIMARY KEY, inode INTEGER, size INTEGER, modified INTEGER,
            offset INTEGER, owner TEXT, modern INTEGER, last_total INTEGER) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS counters (id BLOB PRIMARY KEY, total INTEGER, calls INTEGER) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS hermes_days (day TEXT PRIMARY KEY, tokens INTEGER) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS uncertain (first TEXT, last TEXT, PRIMARY KEY(first,last)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS scans (id BLOB PRIMARY KEY, checked REAL) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS events_day ON events(day);
        CREATE INDEX IF NOT EXISTS uncertain_end ON uncertain(last,first);
        CREATE TABLE IF NOT EXISTS scan_limits (id BLOB PRIMARY KEY, more INTEGER, skipping INTEGER,
            partial INTEGER) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS hermes_progress (id BLOB PRIMARY KEY, inode INTEGER, started REAL,
            phase INTEGER, cursor INTEGER, model_end INTEGER, session_end INTEGER, stamp BLOB) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS hermes_inputs (id BLOB PRIMARY KEY, stamp BLOB) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS model_sessions (source BLOB, session BLOB, sweep REAL,
            PRIMARY KEY(source,session)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS tracking (since TEXT PRIMARY KEY) WITHOUT ROWID;
    """)
    if db.execute("pragma user_version").fetchone()[0] == 0:
        # Revisit archives that older collectors cached after reaching a budget.
        with db:
            db.execute("update scan_limits set more=1 where partial=1")
            db.execute("pragma user_version=1")
    # Older checkpoints kept raw session IDs or filenames, even for deleted logs.
    if db.execute("select 1 from files where owner is not null limit 1").fetchone():
        with db:
            db.execute("pragma secure_delete=on")
            db.execute("update files set owner=null where owner is not null")
    if not db.execute("select 1 from tracking limit 1").fetchone():
        db.execute("insert or ignore into tracking values(?)", (date.today().isoformat(),))
        db.commit()
    return db


class Rollout:
    def __init__(self, name):
        self.default_owner = self.owner = name
        self.modern = False
        self.last_total = -1
        self.remainder = bytearray()
        self.skipping = self.partial = False

    def feed(self, db, block):
        start = 0
        while start < len(block):
            end = block.find(b"\n", start)
            stop = len(block) if end == -1 else end + 1
            if len(self.remainder) + stop - start > MAX_RECORD:
                self.skipping = self.partial = True
                self.remainder.clear()
            if not self.skipping:
                self.remainder.extend(block[start:stop])
            if end != -1:
                if not self.skipping:
                    self.record(db, self.remainder)
                self.remainder.clear()
                self.skipping = False
            start = stop

    def record(self, db, raw):
        prefix = raw[:300]
        if db is None and b'"session_meta"' not in prefix:
            return
        if not any(marker in prefix for marker in (b'"session_meta"', b'"token_usage_record"', b'"token_count"')):
            return
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
            return
        kind, data = row.get("type"), row["payload"]
        if kind == "session_meta":
            if self.owner == self.default_owner:
                self.owner = str(data.get("id") or self.owner)
            return
        if db is None:
            return
        stamp = row.get("timestamp")
        day = local_day(stamp)
        if not day:
            return
        if kind == "token_usage_record":
            self.modern = True
            tokens = codex_total(data.get("usage"))
            cumulative = codex_total(data.get("thread_token_usage"))
            response = data.get("response_id")
            identity = key("response", data.get("thread_id") or self.owner, response or stamp, cumulative)
        elif kind == "event_msg" and data.get("type") == "token_count" and not self.modern:
            info = data.get("info") or {}
            if not isinstance(info, dict):
                return
            tokens = codex_total(info.get("last_token_usage"))
            cumulative = codex_total(info.get("total_token_usage"))
            if not tokens or (cumulative and cumulative == self.last_total):
                return
            self.last_total = cumulative
            # A fork copies timestamps and counters along with the event.
            identity = key("legacy", stamp, cumulative, tokens)
        else:
            return
        if tokens:
            db.execute("insert or ignore into events values (?,?,?)", (identity, day, tokens))


def scan_log(db, path):
    """Keep the decoder alive across bounded passes. A restart can safely replay events."""
    compressed = path.suffix == ".zst"
    state = Rollout(path.name.removesuffix(".zst"))
    file_id = key(state.owner)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular rollout file")
        fingerprint = (info.st_ino, info.st_size, info.st_mtime_ns)
        cached = db.execute("select inode,size,modified,offset,modern,last_total from files where id=?", (file_id,)).fetchone()
        limits = db.execute("select more,skipping,partial from scan_limits where id=?", (file_id,)).fetchone()
        more, skipping, partial = limits or (False, False, False)
        if cached and cached[:3] == fingerprint and not more:
            yield bool(partial), False
            return
        offset = 0
        if cached and not compressed and cached[0] == info.st_ino and (
                info.st_size > cached[1] or (more and cached[:3] == fingerprint)):
            offset, state.modern, state.last_total = cached[3:]
            state.skipping, state.partial = skipping, partial
            # Recover the fallback for threadless responses without replaying usage.
            header = Rollout(state.default_owner)
            consumed, deadline = 0, monotonic() + SCAN_SECONDS
            for block in read_blocks(source, False, offset):
                header.feed(None, block)
                if header.owner != header.default_owner:
                    state.owner = header.owner
                    break
                consumed += len(block)
                if consumed >= SCAN_BYTES or monotonic() >= deadline:
                    yield bool(partial), True
                    consumed, deadline = 0, monotonic() + SCAN_SECONDS
            source.seek(offset)
        blocks = read_blocks(source, compressed, info.st_size - offset)
        more = True
        while more:
            deadline = monotonic() + SCAN_SECONDS
            consumed = 0
            with db:
                db.execute("begin immediate")
                for block in blocks:
                    state.feed(db, block)
                    offset += len(block)
                    consumed += len(block)
                    if consumed >= SCAN_BYTES or monotonic() >= deadline:
                        break
                else:
                    more = False
                    if compressed and state.remainder and not state.skipping:
                        state.record(db, state.remainder)
                        state.remainder.clear()
                db.execute("insert or replace into files values (?,?,?,?,?,null,?,?)",
                           (file_id, *fingerprint, offset - len(state.remainder),
                            state.modern, state.last_total))
                if more or state.partial:
                    db.execute("insert or replace into scan_limits values (?,?,?,?)",
                               (file_id, more, state.skipping, state.partial))
                else:
                    db.execute("delete from scan_limits where id=?", (file_id,))
            yield bool(state.partial), more


def scan_hermes(db, path):
    """Checkpoint each rowid page together with the counter deltas it contributed."""
    source = key(str(path.resolve()))
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular Hermes database")
    inode = info.st_ino
    def stamp_of(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    try:
        wal = stamp_of(path.with_name(path.name + "-wal").stat())
    except FileNotFoundError:
        wal = None
    stamp = key(stamp_of(info), wal)
    previous = db.execute("select checked from scans where id=?", (source,)).fetchone()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as src:
        src.execute("pragma query_only=on")
        src.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
        deadline = monotonic() + SCAN_SECONDS
        src.set_progress_handler(lambda: int(monotonic() >= deadline), 500)
        progress = db.execute("""select started,phase,cursor,model_end,session_end,stamp from hermes_progress
                                 where id=? and inode=?""", (source, inode)).fetchone()
        if progress:
            started, phase, cursor, model_end, session_end, stamp = progress
        else:
            if db.execute("select 1 from hermes_inputs where id=? and stamp=?", (source, stamp)).fetchone():
                yield False, False
                return
            has_models = src.execute("select 1 from sqlite_master where type='table' and name='session_model_usage'").fetchone()
            model_end = src.execute("select max(rowid) from session_model_usage").fetchone()[0] if has_models else None
            session_end = src.execute("select max(rowid) from sessions").fetchone()[0]
            started, phase, cursor = time(), int(model_end is None), None
        fields = "api_call_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens"
        while phase < 2:
            deadline = monotonic() + SCAN_SECONDS
            if phase == 0:
                query = f"""select rowid,session_id,model,billing_provider,billing_base_url,billing_mode,task,
                                   first_seen,last_seen,{fields} from session_model_usage"""
                upper = model_end
            else:
                query = f"select rowid,id,started_at,coalesce(ended_at,started_at),{fields} from sessions"
                upper = session_end
            lower = "rowid > ? and " if cursor is not None else ""
            params = (cursor, upper, HERMES_ROWS) if cursor is not None else (upper, HERMES_ROWS)
            query += f" where {lower}rowid <= ? order by rowid limit ?"
            processed = 0
            with db:
                db.execute("begin immediate")
                try:
                    with closing(src.execute(query, params)) as rows:
                        for row in rows:
                            if phase == 0:
                                rowid, session, model, provider, url, mode, task, first, last, calls, *parts = row
                                identity = key(session, model, provider, url, mode, task)
                                db.execute("insert or replace into model_sessions values (?,?,?)",
                                           (source, key(session), started))
                            else:
                                rowid, session, first, last, calls, *parts = row
                                covered = model_end is not None and db.execute(
                                    "select 1 from model_sessions where source=? and session=? and sweep=?",
                                    (source, key(session), started)).fetchone()
                                identity = None if covered else key("session", session)
                            if identity is not None:
                                record_delta(db, identity, first, last, calls, sum(map(count, parts)), previous)
                            cursor = rowid
                            processed += 1
                            if monotonic() >= deadline:
                                break
                        else:
                            if processed < HERMES_ROWS or cursor == upper:
                                phase, cursor = phase + 1, None
                except sqlite3.OperationalError as error:
                    if error.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT or not processed:
                        raise
                if phase == 2:
                    db.execute("insert or replace into scans values (?,?)", (source, started))
                    db.execute("delete from hermes_progress where id=?", (source,))
                    db.execute("insert or replace into hermes_inputs values (?,?)", (source, stamp))
                else:
                    db.execute("insert or replace into hermes_progress values (?,?,?,?,?,?,?,?)",
                               (source, inode, started, phase, cursor, model_end, session_end, stamp))
            yield False, phase < 2


def record_delta(db, identity, first, last, calls, total, previous):
    old = db.execute("select total,calls from counters where id=?", (identity,)).fetchone()
    added = total - (old[0] if old else 0)
    day = local_day(last)
    if added <= 0 or day is None:
        return
    earliest = first or last
    if old and previous:
        earliest = min(last, max(earliest, previous[0]))
    begin = local_day(earliest)
    if begin and begin < day and count(calls) - (old[1] if old else 0) != 1:
        db.execute("insert or ignore into uncertain values (?,?)", (begin, day))
    db.execute("""insert into hermes_days values (?,?)
                  on conflict(day) do update set tokens=tokens+excluded.tokens""", (day, added))
    db.execute("insert or replace into counters values (?,?,?)", (identity, total, count(calls)))


def discover():
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home/".codex").expanduser()
    hermes = Path(os.path.expandvars(os.environ.get("HERMES_HOME") or str(home/(".hermes" + os.environ.get("HERMES_DATA_DIR_SUFFIX", ""))))).expanduser()
    roots = {hermes, home/".hermes"}
    if hermes.parent.name == "profiles":
        roots.add(hermes.parent.parent)
    watches, databases, logs = set(), set(), []
    def watch(path):
        while not path.exists() and path.parent != path:
            path = path.parent
        watches.add(str(path))
    for base in (codex/"sessions", codex/"archived_sessions"):
        watch(base)
        if base.is_dir():
            for directory, _, names in os.walk(base):
                watches.add(directory)
                for name in names:
                    if name.endswith((".jsonl", ".jsonl.zst")) and name.startswith("rollout-"):
                        p = Path(directory)/name
                        if name.endswith(".zst") and p.with_suffix("").is_file():
                            continue
                        logs.append(p)
                        watches.add(str(p))
    for root in roots.copy():
        watch(root/"profiles")
        roots.update(p for p in (root/"profiles").glob("*") if p.is_dir())
    for root in roots:
        p = root/"state.db"
        watch(root)
        if p.is_file():
            databases.add(p.resolve())
            watch(p)
            wal = root/"state.db-wal"
            if wal.exists():
                watch(wal)
    return watches, logs, databases


def source_batches(db, reader, paths):
    for path in paths:
        try:
            yield from reader(db, path)
        except (OSError, sqlite3.Error, EOFError, ValueError, zstd.ZstdError) as error:
            print(f"Token history: {type(error).__name__} while reading a usage source", file=sys.stderr)
            yield True, False


def scan_batches(db):
    watches, logs, databases = discover()
    # Alternate source types. At most one rollout decoder and one Hermes
    # reader remain open between updates, even for a large archive tree.
    readers = [source_batches(db, scan_hermes, databases), source_batches(db, scan_log, logs)]
    partial = False
    deadline = monotonic() + SCAN_SECONDS
    while readers:
        for reader in readers.copy():
            step = next(reader, None)
            if step is None:
                readers.remove(reader)
                continue
            skipped, more = step
            partial |= skipped
            if more or monotonic() >= deadline:
                yield watches, recent(db, partial, True), False
                deadline = monotonic() + SCAN_SECONDS
    yield watches, recent(db, partial, False), True


def refresh(db):
    for watches, result, finished in scan_batches(db):
        if finished:
            return watches, result


def recent(db, partial, pending):
    today = date.today()
    result = period(db, today - timedelta(days=6), today)
    result.update(today=today.isoformat(), partial=partial or pending, pending=pending)
    return result


def period(db, start, end):
    if not 0 <= (end - start).days < 31:
        raise ValueError("Expected at most one month")
    first, last = start.isoformat(), end.isoformat()
    totals = dict(db.execute("""select day,sum(tokens) from
        (select day,tokens from events where day between ? and ?
         union all select day,tokens from hermes_days where day between ? and ?) group by day""",
                             (first, last, first, last)))
    # For equal start dates the longest interval contains the others. At most
    # one earlier interval plus one per visible day can affect this page.
    ranges = []
    earlier = db.execute("""select last from uncertain where first < ? and last >= ?
                            order by last desc limit 1""", (first, first)).fetchone()
    if earlier:
        ranges.append(((start - timedelta(days=1)).isoformat(), earlier[0]))
    for n in range((end - start).days + 1):
        day = (start + timedelta(days=n)).isoformat()
        finish = db.execute("select max(last) from uncertain where first=?", (day,)).fetchone()[0]
        if finish:
            ranges.append((day, finish))
    earliest = db.execute("""select min(day) from (select min(day) as day from events union all
        select min(day) from hermes_days union all select min(first) from uncertain union all
        select min(since) from tracking)""").fetchone()[0]
    return {"days": totals, "approx": ranges, "first": earliest, "start": first, "end": last}


def send(result):
    line = json.dumps(result, separators=(",", ":"))
    if len(line) > MAX_REPLY:
        raise ValueError("History reply too large")
    print(line, flush=True)


def main():
    os.umask(0o077)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home()/".local/state")
    path = state/"omarchy/token-usage/history.sqlite3"
    if sys.argv[1:2] == ["--period"] and len(sys.argv) == 4:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("begin")
            send(period(db, date.fromisoformat(sys.argv[2]), date.fromisoformat(sys.argv[3])))
        return
    db = ledger(path)
    if "--watch" not in sys.argv:
        send(refresh(db)[1])
        return
    from PySide6.QtCore import QCoreApplication, QFileSystemWatcher, QSocketNotifier, QTimer
    app = QCoreApplication([])
    watcher = QFileSystemWatcher()
    updates = QTimer(singleShot=True, interval=12000)
    midnight = QTimer(singleShot=True)
    batches = None
    dirty = False
    def publish():
        nonlocal batches, dirty
        if batches is None:
            dirty = False
            batches = scan_batches(db)
        paths, result, finished = next(batches)
        if finished:
            batches = None
        previous = set(watcher.files()) | set(watcher.directories())
        if paths - previous:
            failed = watcher.addPaths(sorted(paths - previous))
            if failed:
                result["partial"] = True
        if previous - paths:
            watcher.removePaths(sorted(previous - paths))
        send(result)
        if result["pending"] or dirty:
            updates.start(50)
        tomorrow = datetime.combine(date.today() + timedelta(days=1), datetime.min.time()).timestamp()
        midnight.start(max(1000, round((tomorrow - time()) * 1000) + 250))
    def schedule(_):
        nonlocal dirty
        dirty = True
        if not updates.isActive():
            updates.start(12000)
    # A click after suspend also refreshes the day and any missed file events.
    stdin = QSocketNotifier(sys.stdin.fileno(), QSocketNotifier.Type.Read)
    def request_refresh(*_):
        nonlocal dirty
        if os.read(sys.stdin.fileno(), 4096):
            dirty = True
            updates.start(150)
        else:
            stdin.setEnabled(False)
    stdin.activated.connect(request_refresh)
    watcher.fileChanged.connect(schedule)
    watcher.directoryChanged.connect(schedule)
    updates.timeout.connect(publish)
    midnight.timeout.connect(publish)
    publish()
    app.exec()


if __name__ == "__main__":
    main()
