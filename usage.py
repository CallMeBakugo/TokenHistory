#!/usr/bin/env python3
"""Collect local token counters without storing conversation text."""
import hashlib
import json
import io
import os
import stat
import sqlite3
import sys
from compression import zstd
from contextlib import closing, contextmanager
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


class ArchiveReader:
    """Check the deadline even when compressed frames produce no output."""
    def __init__(self, source, deadline):
        self.source = source
        self.deadline = deadline

    def read(self, size):
        if monotonic() >= self.deadline:
            raise TimeoutError("Archive time limit")
        return self.source.read(size)

    def seekable(self):
        return False


@contextmanager
def open_log(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb", buffering=0) as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular rollout file")
        deadline = monotonic() + SCAN_SECONDS
        if path.suffix == ".zst":
            options = {zstd.DecompressionParameter.window_log_max: 25}
            with zstd.ZstdFile(ArchiveReader(source, deadline), "rb", options=options) as stream:
                yield info, stream, deadline
        else:
            with io.BufferedReader(source) as stream:
                yield info, stream, deadline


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
        CREATE TABLE IF NOT EXISTS tracking (since TEXT PRIMARY KEY) WITHOUT ROWID;
    """)
    if not db.execute("select 1 from tracking limit 1").fetchone():
        db.execute("insert or ignore into tracking values(?)", (date.today().isoformat(),))
        db.commit()
    return db


def scan_log(db, path):
    compressed = path.suffix == ".zst"
    file_id = key(path.name.removesuffix(".zst"))
    cached = db.execute("select inode,size,modified,offset,owner,modern,last_total from files where id=?", (file_id,)).fetchone()
    limits = db.execute("select more,skipping,partial from scan_limits where id=?", (file_id,)).fetchone()
    more, skipping, partial = limits or (False, False, False)
    with open_log(path) as (info, stream, deadline):
        fingerprint = (info.st_ino, info.st_size, info.st_mtime_ns)
        if cached and cached[:3] == fingerprint and not more:
            return partial, False
        offset, owner, modern, last_total = 0, path.name.removesuffix(".zst"), False, -1
        if cached and not compressed and cached[0] == info.st_ino and (
                info.st_size > cached[1] or (more and cached[:3] == fingerprint)):
            offset, owner, modern, last_total = cached[3:]
            stream.seek(offset)
        else:
            partial = skipping = False
        consumed = 0
        more = False
        while True:
            if consumed >= SCAN_BYTES or monotonic() >= deadline:
                more = not compressed
                partial = partial or compressed
                break
            try:
                raw = stream.readline(MAX_RECORD + 1)
            except TimeoutError:
                partial = True
                break
            if not raw:
                break
            consumed += len(raw)
            complete = raw.endswith(b"\n")
            if skipping or len(raw) > MAX_RECORD:
                skipping = not complete
                partial = True
                offset += len(raw)
                continue
            if not complete and not compressed:
                break  # retry a partially written record on append
            offset += len(raw)
            prefix = raw[:300]
            if not any(marker in prefix for marker in (b'"session_meta"', b'"token_usage_record"', b'"token_count"')):
                continue
            try:
                row = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                continue
            kind, data = row.get("type"), row["payload"]
            if kind == "session_meta":
                if owner == path.name.removesuffix(".zst"):
                    owner = str(data.get("id") or owner)
                continue
            stamp = row.get("timestamp")
            day = local_day(stamp)
            if not day:
                continue
            if kind == "token_usage_record":
                modern = True
                tokens = codex_total(data.get("usage"))
                cumulative = codex_total(data.get("thread_token_usage"))
                response = data.get("response_id")
                identity = key("response", data.get("thread_id") or owner, response or stamp, cumulative)
            elif kind == "event_msg" and data.get("type") == "token_count" and not modern:
                info = data.get("info") or {}
                if not isinstance(info, dict):
                    continue
                tokens = codex_total(info.get("last_token_usage"))
                cumulative = codex_total(info.get("total_token_usage"))
                if not tokens or (cumulative and cumulative == last_total):
                    continue
                last_total = cumulative
                # A fork copies timestamps and counters along with the event.
                identity = key("legacy", stamp, cumulative, tokens)
            else:
                continue
            if tokens:
                db.execute("insert or ignore into events values (?,?,?)", (identity, day, tokens))
    db.execute("insert or replace into files values (?,?,?,?,?,?,?,?)",
               (file_id, *fingerprint, offset, owner, modern, last_total))
    if more or partial:
        db.execute("insert or replace into scan_limits values (?,?,?,?)", (file_id, more, skipping, partial))
    elif limits:
        db.execute("delete from scan_limits where id=?", (file_id,))
    return partial, more


def scan_hermes(db, path):
    source = key(str(path.resolve()))
    previous = db.execute("select checked from scans where id=?", (source,)).fetchone()
    now = time()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as src:
        src.execute("pragma query_only=on")
        src.execute("begin")
        fields = "input_tokens,output_tokens,cache_read_tokens,cache_write_tokens"
        has_usage = src.execute("select 1 from sqlite_master where type='table' and name='session_model_usage'").fetchone()
        if has_usage:
            query = f"""select session_id,model,billing_provider,billing_base_url,billing_mode,task,
                               first_seen,last_seen,api_call_count,{fields} from session_model_usage"""
            for session, model, provider, url, mode, task, first, last, calls, *parts in src.execute(query):
                record_delta(db, key(session, model, provider, url, mode, task), first, last,
                             calls, sum(map(count, parts)), previous)
        fallback = "where not exists(select 1 from session_model_usage u where u.session_id=s.id)" if has_usage else ""
        query = f"select id,started_at,coalesce(ended_at,started_at),api_call_count,{fields} from sessions s {fallback}"
        for session, first, last, calls, *parts in src.execute(query):
            record_delta(db, key("session", session), first, last, calls, sum(map(count, parts)), previous)
    db.execute("insert or replace into scans values (?,?)", (source, now))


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


def scan_batches(db):
    deadline = monotonic() + SCAN_SECONDS
    watches, logs, databases = discover()
    partial = pending = False
    for reader, paths in ((scan_log, logs), (scan_hermes, databases)):
        for path in paths:
            try:
                with db:
                    db.execute("begin immediate")
                    if reader is scan_log:
                        skipped, more = reader(db, path)
                        partial |= bool(skipped)
                        pending |= bool(more)
                    else:
                        reader(db, path)
            except (OSError, sqlite3.Error, EOFError, ValueError, zstd.ZstdError) as error:
                print(f"Token history: {type(error).__name__} while reading a usage source", file=sys.stderr)
                partial = True
            if monotonic() >= deadline:
                yield watches, recent(db, partial, True), False
                deadline = monotonic() + SCAN_SECONDS
    yield watches, recent(db, partial, pending), True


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
    def publish():
        nonlocal batches
        if batches is None:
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
        if result["pending"]:
            updates.start(1000)
        tomorrow = datetime.combine(date.today() + timedelta(days=1), datetime.min.time()).timestamp()
        midnight.start(max(1000, round((tomorrow - time()) * 1000) + 250))
    def schedule(_):
        if not updates.isActive():
            updates.start(12000)
    # A click after suspend also refreshes the day and any missed file events.
    stdin = QSocketNotifier(sys.stdin.fileno(), QSocketNotifier.Type.Read)
    def request_refresh(*_):
        if os.read(sys.stdin.fileno(), 4096):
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
