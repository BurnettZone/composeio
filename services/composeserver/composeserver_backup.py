#!/usr/bin/env python3
"""Back up a ComposeServer's store, and test that a backup can be restored. Python standard library only.

    composeserver_backup.py backup --store DIR --dest DIR [--broker-data DIR] [--db-only] [--allow-root]
    composeserver_backup.py restore-test --backup DIR --scratch DIR [--store DIR]

`backup` makes one new folder, DEST/composeserver-<UTC time>/ (a second backup in the same second gets
composeserver-<UTC time>-2, and so on), and puts in it:
  db/       every SQLite database of the store, found by its header ("SQLite format 3"), not by its name, as an ONLINE
            copy: SQLite's own backup API reading the database through a normal read-only connection, so the copy is
            one consistent state even while a program writes the database, with its write-ahead log folded in. Each
            copy is checked with PRAGMA integrity_check. The -wal, -shm and -journal files of a database are not
            copied as files: SQLite reads them itself;
  files/    everything else in the store (documents, images, configs, assets; a file called *.db that does not begin
            with the SQLite header is one of these, and so is an empty one);
  broker/   the broker's data folder, when you give --broker-data (Mosquitto: /var/lib/mosquitto). It is copied
            as it lies; the broker writes it every so often, so it can be up to that interval behind;
  MANIFEST  every file copied, with its size and SHA-256.
A folder it cannot read, a link that points nowhere or loops, and a socket or pipe stop the run with an error: nothing
is left out without a word. Symbolic links are followed (a linked folder is backed up as a folder).
With --db-only it copies only the databases (small and quick): use that to put a safe copy into a folder that another
backup tool already saves, just before it runs.
It deletes nothing that was there before and overwrites nothing: old backups stay until you remove them. Its files and
folders are readable by the user who runs it only (mode 0600 and 0700). Copy the folder off the computer (to another
disk or machine) with the tool you already use.
If SQLite refuses a database the run stops with SQLite's own message and the name of the file, and removes the one
folder it made itself. The advice after the message depends on what SQLite returned and on the files present:
  - a folder without write rights (SQLite cannot make a side file there): the user who runs this needs write rights on
    the folder; run it as the user who owns the store. Trying again does not help;
  - a hot journal (a -journal file left by a crash): open the database once as its owner, with a program that may
    write (sqlite3 <file> "PRAGMA integrity_check"), then run the backup again. Trying again does not help;
  - locked or busy: stop the program that writes this database, or try again later;
  - any other error: SQLite's text alone, no advice.
SIGTERM and Ctrl-C end the run: the folder this run made is removed (after the same check that it is the folder this
run made) and the exit status is 143 or 130. The signal is seen between two steps of the database copy in progress (a
step is STEP_PAGES pages, 100 to 250 milliseconds on a busy computer), so the stop follows within a moment. Any other failure of the run removes
that folder too: no folder is left without a MANIFEST.

Every database is copied in steps of STEP_PAGES pages, never in one step, so that a stop is seen between steps. A
rollback-journal database (journal_mode DELETE, TRUNCATE, PERSIST) is first copied with a pause of STEP_SLEEP seconds
after each step and no lock between steps, so that a program that writes it can commit in between. SQLite starts such a
copy over when another connection commits between two steps. After MAX_RESTARTS restarts, or when the passes that were
started over have taken STEP_SECONDS seconds in all (a quiet database that is slow to copy never counts), the last pass
keeps its read lock from its first step to its last: it cannot be started over and it ends, but it holds that program's
writes while it runs (it says so on stderr). A WAL database is copied that way at once: its writers are not refused (they are slowed). The
README has the measured numbers. Python 3.10 or later; it needs nothing that is not in the standard library.

Run it as the user who owns the store (the container's user, 1000 by default); as root it refuses unless you pass
--allow-root. It writes no data into the files of the store, but SQLite, running as that user, may create or touch the
side files of a database it reads: a write-ahead-log (WAL) database that is closed cleanly has no -wal and -shm file, and
SQLite creates an empty -wal and a 32 KB -shm beside it and leaves them; a WAL database in use keeps the -wal and -shm
it has, and SQLite updates the bytes of the -shm; a rollback-journal database (journal_mode DELETE, TRUNCATE or PERSIST)
gets no new file and no change. In a folder where the user cannot create files, a WAL database that has no -wal and
-shm cannot be read, and SQLite says so.

`restore-test` first checks EVERY file of the backup against the MANIFEST (present, same size, same hash, and no
file the manifest does not list), then copies the databases into a NEW, empty SCRATCH folder, checks them, and prints
each table with its row count. With --store it prints the live count beside it (a live database moves on, so a small difference
is normal); it reads the live database the same way as `backup` does, so the same side files may appear. Nothing is
put back into the store.

Exit status: 0 all checks passed; 1 a check failed (integrity, a file missing, short or changed, a folder that is not empty,
SQLite refused a database); 2 bad use; 130 Ctrl-C; 143 SIGTERM.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import stat
import sys
import time
from pathlib import Path, PurePosixPath

SQLITE_HEADER = b"SQLite format 3\x00"
SIDE_SUFFIXES = ("-wal", "-shm", "-journal")
BUSY_WAIT_SECONDS = 30      # how long a copy waits for a database that another program has locked, in a row ...
SQLITE_WAIT_SECONDS = 5     # ... and SQLite itself waits this long inside each try before it says busy (so about 35 s)
STEP_PAGES = 1000           # pages per step of a copy: a stop is seen between two steps
STEP_SLEEP = 0.02           # seconds between two steps of the first, unlocked passes: the writers' chance
MAX_RESTARTS = 3            # restarts of a stepped copy allowed before the pass that keeps its read lock
STEP_SECONDS = 60           # the most time the passes that were started over may take, in all, before that pass

# SQLite's own result codes. Python 3.11 names them (sqlite3.SQLITE_BUSY ...); Python 3.10 has no such names and no
# e.sqlite_errorcode, so the numbers are used here. The extended codes tell the cases apart.
_DONE = 101
_READONLY, _READONLY_RECOVERY, _READONLY_ROLLBACK, _BUSY, _LOCKED = 8, 264, 776, 5, 6
_READONLY_NEEDS_FOLDER = (8, 520, 1288, 1544)       # READONLY, _CANTLOCK, _CANTINIT, _DIRECTORY: a side file cannot be made


class BackupError(Exception):
    """A check failed; the message says which, and what was not done."""


class Stopped(BaseException):
    """The run was ended from outside (SIGTERM, or Ctrl-C). A BaseException, so that no `except Exception` swallows it."""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _raise_stopped(signum, _frame):
    raise Stopped(signum)


def _stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _uri(db: Path) -> str:
    """A read-only SQLite URI for `db`; as_uri() percent-encodes `#`, `?` and `%` so they stay part of the path."""
    return db.resolve().as_uri() + "?mode=ro"


def _open_ro(db: Path) -> sqlite3.Connection:
    """A normal read-only connection (mode=ro, never immutable): SQLite takes its locks and sees every commit, so a
    program that writes the database while it is read cannot give a mix of old and new pages. SQLite may create or
    touch the side files (-wal, -shm) of the database as the user who runs this (see the top of this file)."""
    return sqlite3.connect(_uri(db), uri=True, timeout=SQLITE_WAIT_SECONDS)


def is_sqlite(path: Path) -> bool:
    """True when the file begins with the SQLite header. An empty file, and a *.db that is something else, are not.
    A file that is gone by now (the -wal of a database that a program has just closed) is not a database."""
    try:
        with open(path, "rb") as f:
            return f.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise BackupError(f"cannot read {path}: {exc.strerror or exc}") from exc


def is_wal(path: Path) -> bool:
    """True when the database file says it is in WAL mode: bytes 18 and 19 of the header (the file format version
    numbers) are 2. Read from the file, not asked of SQLite: a question to SQLite needs a lock, and beside a writer that
    commits all the time it can wait for seconds."""
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        return False                    # SQLite will say what is wrong when it opens the file
    return len(head) == 20 and head[18] == 2 and head[19] == 2


def integrity(db: Path) -> str:
    """The result of PRAGMA integrity_check on `db`, opened read-only: "ok" or the first problem."""
    con = _open_ro(db)
    try:
        row = con.execute("PRAGMA integrity_check").fetchone()
    finally:
        con.close()
    return str(row[0]) if row else "no answer"


def table_counts(db: Path, live: bool = False) -> dict:
    """{table name: row count} of `db`, opened read-only (`live`: a database of the live store; the same open)."""
    con = _open_ro(db)
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {n: con.execute('SELECT COUNT(*) FROM "%s"' % n.replace('"', '""')).fetchone()[0] for n in names}
    finally:
        con.close()


class _GiveUpStepping(Exception):
    """Internal: the stepped copy was started over more often than MAX_RESTARTS allows, or the passes that were started
    over have taken more than STEP_SECONDS."""


class _BusyForTooLong(sqlite3.OperationalError):
    """The database stayed locked for BUSY_WAIT_SECONDS (it has no SQLite error code: python's loop gave up)."""


def _progress(restarts_allowed: "int | None", pause: float = 0.0, seconds: "float | None" = None,
              on_exceed: "Exception | None" = None):
    """A progress callback for Connection.backup. SQLite calls it after every step. It does five things.

    1. Python retries a busy or locked database without end; after BUSY_WAIT_SECONDS of waiting in a row it stops with an
       error of its own. A step that worked ends the row.
    2. The last step (SQLITE_DONE) is only counted: a finished copy is never taken for a lost one.
    3. SQLite starts a stepped copy over from page 1 when ANOTHER connection changes the database between two steps.
       A step that worked normally leaves FEWER pages `remaining` than the one before; when it does not, the copy was
       started over. The callback counts that and, past `restarts_allowed`, raises _GiveUpStepping (or `on_exceed`, when
       one is given: the last pass uses it, see online_copy).
    4. It raises _GiveUpStepping too when the passes that were started over have taken more than `seconds` in all. Only
       a writer's restart makes a pass count: time on a quiet database, however long, never does.
    5. It sleeps `pause` seconds after a step that worked. The `sleep=` argument of Connection.backup only waits after a
       BUSY step, never between two good ones; with no pause the steps follow each other at once and a writer finds no
       gap. The source is not locked between two steps, so this sleep is the writers' chance.
    What it counted is in the dict it carries as `.stats`."""
    stats = {"restarts": 0, "steps": 0}
    last = [None]
    busy_since = [None]
    pass_began = [time.monotonic()]
    lost = [0.0]                                    # seconds spent in passes that were started over

    def progress(status, remaining, _total):
        now = time.monotonic()
        if status in (_BUSY, _LOCKED):
            busy_since[0] = now if busy_since[0] is None else busy_since[0]
            if now - busy_since[0] > BUSY_WAIT_SECONDS:
                raise _BusyForTooLong("database is locked")
            return
        busy_since[0] = None
        stats["steps"] += 1
        if status == _DONE:
            return
        if last[0] is not None and remaining >= last[0]:
            stats["restarts"] += 1
            lost[0] += now - pass_began[0]
            pass_began[0] = now
            if (restarts_allowed is not None and stats["restarts"] > restarts_allowed) or (
                    seconds is not None and lost[0] > seconds):
                raise on_exceed or _GiveUpStepping()
        last[0] = remaining
        if pause:
            time.sleep(pause)
    progress.stats = stats
    return progress


def _is_busy(exc: sqlite3.Error) -> bool:
    """True for "database is locked" and "database table is locked", with or without an error code (Python 3.10 has none)."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (_BUSY, _LOCKED)
    return isinstance(exc, _BusyForTooLong) or str(exc) in ("database is locked", "database table is locked")


def _hold_read_lock(s: sqlite3.Connection) -> None:
    """Start a read transaction on `s` and read the schema, so that SQLite takes its read lock now and keeps it (in WAL
    mode: a snapshot) until the transaction ends. A backup step that finds a read transaction already open uses it and
    does not end it, so the pass sees one state from its first step to its last and is never started over. A locked
    database is waited for BUSY_WAIT_SECONDS in a row, as in the copy itself."""
    s.execute("BEGIN")
    began = time.monotonic()
    while True:
        try:
            s.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            return
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc):
                raise
            if time.monotonic() - began > BUSY_WAIT_SECONDS:
                raise _BusyForTooLong("database is locked") from exc


def online_copy(src: Path, dst: Path, step_pages: "int | None" = None, step_sleep: "float | None" = None,
                max_restarts: "int | None" = None) -> dict:
    """SQLite's online backup of `src` (a read-only connection) into the new file `dst`, always in steps of `step_pages`
    pages (never in one step: a signal is seen between two steps). Returns what it did:
    {"mode": "steps" | "held" | "held after restarts", "restarts": N, "steps": N}.

    A rollback-journal database (DELETE, TRUNCATE, PERSIST) is first copied with `step_sleep` seconds between the steps
    and no lock held between them, so that a program that writes it can commit in between ("steps"). SQLite starts such a
    copy over whenever another connection commits between two steps, so with a busy writer it may never end: after
    `max_restarts` restarts, or when the passes that were started over have taken STEP_SECONDS in all, the last pass keeps
    its read lock from its first step to its last ("held after restarts"). It cannot be started over, so it ends and is
    one consistent state; it holds the writers while it runs. A WAL database is copied that way at once ("held"): its
    readers hold no writer back, and the snapshot is the same state from the first step to the last."""
    step_pages = STEP_PAGES if step_pages is None else step_pages
    step_sleep = STEP_SLEEP if step_sleep is None else step_sleep
    max_restarts = MAX_RESTARTS if max_restarts is None else max_restarts
    if step_pages < 1:
        raise ValueError("step_pages must be at least 1: a copy in one step cannot be stopped")
    if dst.exists():
        raise BackupError(f"{dst} exists already; nothing was overwritten")
    s = _open_ro(src)
    s.isolation_level = None
    try:
        d = sqlite3.connect(dst)
        try:
            result = _copy_in_steps(s, d, src, (step_pages, step_sleep, max_restarts))
            # The copy keeps the source's WAL mode; make it one self-contained file, so that opening it later leaves no
            # -wal or -shm file beside it (they would be files the MANIFEST does not list).
            d.execute("PRAGMA journal_mode=DELETE")
            return result
        finally:
            d.close()
    finally:
        s.close()


def _copy_in_steps(s: sqlite3.Connection, d: sqlite3.Connection, src: Path, how: tuple) -> dict:
    step_pages, step_sleep, max_restarts = how
    stepped = {"restarts": 0, "steps": 0}
    if not is_wal(src):
        prog = _progress(max_restarts, step_sleep, STEP_SECONDS)
        try:
            s.backup(d, pages=step_pages, progress=prog, sleep=0.05)
            return {"mode": "steps", **prog.stats}
        except _GiveUpStepping:
            stepped = prog.stats
    # backup() into a database that already holds pages replaces them all: nothing to delete first
    _hold_read_lock(s)
    try:
        # The last pass holds a read lock, so it cannot be started over. If it is anyway, something is wrong: it gets
        # the same bound on restarts, then it fails (the run's folder is removed) rather than looping for ever.
        last = _progress(max_restarts, on_exceed=BackupError(
            f"{src} was started over again and again in the last pass, which should hold a read lock and cannot be "
            f"started over. Something is wrong with the copy; nothing was kept. Stop the programs that write it, "
            f"then try again, and report this if it happens again."))
        s.backup(d, pages=step_pages, progress=last, sleep=0.05)
    finally:
        s.execute("ROLLBACK")
    return {"mode": "held after restarts" if stepped["steps"] else "held", "restarts": stepped["restarts"],
            "steps": stepped["steps"] + last.stats["steps"]}


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _walk(root: Path, _chain: "tuple | None" = None):
    """Yield (relative path, real file) for every file under `root`, in order.

    Symlinks are FOLLOWED (a linked image folder is backed up as a folder). A folder that cannot be read, a broken
    link, a link that loops back into a folder above it, and anything that is not a file or folder (a socket, a pipe)
    raise BackupError: nothing is dropped without a word."""
    chain = (_chain or ()) + (os.path.realpath(root),)
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError as exc:
        raise BackupError(f"cannot read the folder {root}: {exc.strerror or exc}") from exc
    for e in entries:
        p = Path(e.path)
        try:
            is_dir, is_file = e.is_dir(), e.is_file()
        except OSError as exc:
            raise BackupError(f"cannot look at {p}: {exc.strerror or exc}") from exc
        if is_dir:
            if os.path.realpath(p) in chain:
                raise BackupError(f"{p} is a link back into a folder above it (a loop)")
            for rel, real in _walk(p, chain):
                yield Path(e.name) / rel, real
        elif is_file:
            yield Path(e.name), p
        elif e.is_symlink():
            raise BackupError(f"{p} is a link to something that does not exist")
        else:
            raise BackupError(f"{p} is not an ordinary file or folder (a socket or pipe?); it cannot be backed up")


def _put(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    os.chmod(dst, 0o600)      # copy2 keeps the source's mode; a backup is for its owner only


def _entry(kind: str, rel: Path, f: Path) -> str:
    return "\t".join((kind, _sha256(f), str(f.stat().st_size), json.dumps(rel.as_posix())))


MANIFEST_HEADER = "# composeserver backup manifest, format 2: kind, sha256, bytes, path (JSON string), tab separated"
DB_COUNT_PREFIX = "# databases: "      # the second line: how many databases the store had; restore-test checks it
_KINDS = {"db": "db", "file": "files", "broker": "broker"}


def _plan(found: list) -> "tuple[list, set]":
    """(databases, side files): the relative paths of the files that begin with the SQLite header, and the -wal,
    -shm and -journal files that sit beside one of them (SQLite reads those itself; they are not copied)."""
    dbs = [rel for rel, real in found if is_sqlite(real)]
    names = set(dbs)
    side = {rel for rel, _real in found
            if any(rel.name.endswith(sfx) and rel.with_name(rel.name[:-len(sfx)]) in names for sfx in SIDE_SUFFIXES)}
    return dbs, side


def _new_folder(dest: Path) -> Path:
    """Make DEST/composeserver-<UTC time>, or -2, -3 ... when that name is taken (two backups in one second).
    mkdir fails on a name that exists, so an earlier backup is never reused or overwritten."""
    stamp = _stamp()
    for n in range(1, 1000):
        out = dest / (f"composeserver-{stamp}" if n == 1 else f"composeserver-{stamp}-{n}")
        try:
            out.mkdir()
            return out
        except FileExistsError:
            continue
    raise BackupError(f"{dest} already holds a thousand backups made in the same second")


def _remove_own_folder(out: Path, made: "tuple[int, int]", dest: Path) -> str:
    """Remove `out`, the folder this very run made, after checking that it still is that folder (same place, same
    device and inode, not a link). Returns a sentence that says what happened."""
    try:
        st = out.lstat()
        same = (stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == made and out.parent.resolve() == dest.resolve()
                and out.name.startswith("composeserver-"))
        if not same:
            return f"The folder {out} is not the one this run made, so it was left alone."
        shutil.rmtree(out)
        return f"The partial folder this run made ({out}) was removed."
    except OSError as exc:
        return f"The partial folder this run made ({out}) could not be removed ({exc.strerror or exc}); remove it yourself."


_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _ignore_signals() -> dict:
    try:
        return {sig: signal.signal(sig, signal.SIG_IGN) for sig in _STOP_SIGNALS}
    except ValueError:                                      # not the main thread: no handler to change
        return {}


def _restore_signals(old: dict) -> None:
    for sig, handler in old.items():
        signal.signal(sig, handler)


def backup(store: Path, dest: Path, broker_data: "Path | None" = None, db_only: bool = False) -> Path:
    if not store.is_dir():
        raise BackupError(f"store {store} is not a folder")
    if not dest.is_dir():
        raise BackupError(f"destination {dest} is not a folder (make it first)")
    if broker_data is not None and not db_only and not broker_data.is_dir():
        raise BackupError(f"broker data {broker_data} is not a folder")
    # Read the whole store's file list first: an unreadable folder stops the run before anything is written.
    found = list(_walk(store))
    plan = _plan(found)
    broker_found = list(_walk(broker_data)) if broker_data is not None and not db_only else []
    old = os.umask(0o077)
    try:
        out = _new_folder(dest)
        made = (out.stat().st_dev, out.stat().st_ino)
        try:
            return _write_backup(out, found, plan, broker_found, db_only)
        except (BackupError, sqlite3.Error, OSError) as exc:
            raise BackupError(f"{exc}\n{_remove_own_folder(out, made, dest)}") from exc
        except BaseException:
            # A signal (Stopped, Ctrl-C), or anything else that was not foreseen (a bug, SystemExit, MemoryError): the
            # folder this run made is never left without a MANIFEST. The error itself goes on.
            old_handlers = _ignore_signals()               # a second signal must not stop the clean-up half way
            try:
                print(_remove_own_folder(out, made, dest), file=sys.stderr)
            finally:
                _restore_signals(old_handlers)
            raise
    finally:
        os.umask(old)


def _error_code(exc: sqlite3.Error, db: Path) -> "int | None":
    """SQLite's (extended) result code of `exc`. Python 3.10 does not give it; then it is told from SQLite's own message
    and from the files that are there: "database is locked" is BUSY; "attempt to write a readonly database" is a hot
    journal when a -journal is beside the database, a log to recover when a -wal is, and else a folder without write
    rights (the advice for that case looks at the folder itself). Any other message gets no code and so no advice."""
    if isinstance(exc, _BusyForTooLong):
        return _BUSY
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code
    text = str(exc)
    if text in ("database is locked", "database table is locked"):
        return _BUSY if text == "database is locked" else _LOCKED
    if text == "attempt to write a readonly database":
        if Path(f"{db}-journal").exists():
            return _READONLY_ROLLBACK
        return _READONLY_RECOVERY if Path(f"{db}-wal").exists() else _READONLY
    return None


def _advice(exc: sqlite3.Error, db: Path) -> str:
    """What to do about `exc`, told from the error SQLite really returned and from the files that are there. A case it
    cannot place gets no advice at all (the caller prints SQLite's own text alone)."""
    code = _error_code(exc, db)
    if code is None:
        return ""
    primary = code & 0xFF
    if primary in (_BUSY, _LOCKED):
        return "Another program has it locked: stop the program that writes this database, or try again later."
    command = f'sqlite3 {db} "PRAGMA integrity_check"'
    if code == _READONLY_ROLLBACK and Path(f"{db}-journal").exists():
        return (f"A hot journal ({db.name}-journal) was left by a crash and SQLite cannot roll it back from a read-only "
                f"open. Open the database once as its owner, with a program that may write ({command}); then run the "
                "backup again. Retrying without that does not help.")
    if code == _READONLY_RECOVERY and Path(f"{db}-wal").exists():
        return (f"A write-ahead log ({db.name}-wal) left by a crash has to be recovered, and that needs write rights. "
                f"Open the database once as its owner ({command}); then run the backup again.")
    if code in _READONLY_NEEDS_FOLDER and not os.access(db.parent, os.W_OK):
        return (f"The user who runs this needs write rights on the folder {db.parent} (SQLite makes a side file there); "
                "run it as the user who owns the store. Retrying as this user does not help.")
    return ""


def _sqlite_refused(db: Path, exc: sqlite3.Error) -> BackupError:
    advice = _advice(exc, db)
    return BackupError(f"{db}: SQLite says: {exc}." + (f" {advice}" if advice else ""))


def _write_backup(out: Path, found: list, plan: tuple, broker_found: list, db_only: bool) -> Path:
    dbs, side = plan
    lines = [MANIFEST_HEADER, DB_COUNT_PREFIX + str(len(dbs))]
    real_of, is_db = dict(found), set(dbs)
    for rel in dbs:
        (out / "db" / rel).parent.mkdir(parents=True, exist_ok=True)
        try:
            made = online_copy(real_of[rel], out / "db" / rel)
        except sqlite3.Error as exc:
            raise _sqlite_refused(real_of[rel], exc) from exc
        if made["mode"] == "held after restarts":
            print(f"note: {real_of[rel]} was written to while it was copied, so the copy restarted {made['restarts']} "
                  "time(s); the last pass then kept its read lock from its first step to its last, which held that "
                  "program's writes for a while (a program with a short busy timeout may have seen 'database is "
                  "locked'). A store in WAL mode is not refused, but slowed; see the README.", file=sys.stderr)
        try:
            verdict = integrity(out / "db" / rel)
        except sqlite3.Error as exc:
            raise BackupError(f"the copy of {real_of[rel]} could not be checked: SQLite says: {exc}") from exc
        if verdict != "ok":
            raise BackupError(f"the copy of {rel} failed integrity_check: {verdict}")
        lines.append(_entry("db", rel, out / "db" / rel))
    if not db_only:
        for rel, real in found:
            if rel not in is_db and rel not in side:
                _put(real, out / "files" / rel)
                lines.append(_entry("file", rel, out / "files" / rel))
        for rel, real in broker_found:
            _put(real, out / "broker" / rel)
            lines.append(_entry("broker", rel, out / "broker" / rel))
    (out / "MANIFEST").write_text("\n".join(lines) + "\n")
    return out


def _read_manifest(backup_dir: Path) -> list:
    """[(kind, sha256, size, relative path)] from the MANIFEST; BackupError if it is not format 2."""
    text = (backup_dir / "MANIFEST").read_text().splitlines()
    if not text or text[0] != MANIFEST_HEADER:
        raise BackupError("the MANIFEST is not format 2 (it holds no hashes, so the backup cannot be checked): "
                          "make a new backup with this script")
    if len(text) < 2 or not text[1].startswith(DB_COUNT_PREFIX) or not text[1][len(DB_COUNT_PREFIX):].isdigit():
        raise BackupError("the MANIFEST does not say how many databases the store had, so a backup that lost them "
                          "cannot be told from one that had none: make a new backup with this script")
    entries = []
    for line in text[2:]:
        try:
            kind, sha, size, rel = line.split("\t")
            entries.append((kind, sha, int(size), json.loads(rel)))
        except ValueError as exc:
            raise BackupError(f"the MANIFEST has a line this script cannot read: {line!r}") from exc
        if kind not in _KINDS:
            raise BackupError(f"the MANIFEST has an unknown kind {kind!r}")
        parts = PurePosixPath(entries[-1][3]).parts
        if not parts or PurePosixPath(entries[-1][3]).is_absolute() or ".." in parts or "\\" in entries[-1][3]:
            raise BackupError(f"the MANIFEST lists a path that leaves the backup folder: {entries[-1][3]!r}")
    expected = int(text[1][len(DB_COUNT_PREFIX):])
    found = sum(1 for e in entries if e[0] == "db")
    if found != expected:
        raise BackupError(f"the MANIFEST says the store had {expected} database(s) but lists {found}: "
                          "the backup has lost database entries")
    return entries


def verify_manifest(backup_dir: Path, entries: list) -> list:
    """Every file the manifest lists must be there with its size and hash; no file may be there that it does not list."""
    bad = []
    listed = set()
    for kind, sha, size, rel in entries:
        p = backup_dir / _KINDS[kind] / rel
        listed.add(p)
        if not p.is_file():
            bad.append(f"missing: {_KINDS[kind]}/{rel}")
        elif p.stat().st_size != size:
            bad.append(f"size differs: {_KINDS[kind]}/{rel} is {p.stat().st_size} bytes, the manifest says {size}")
        elif _sha256(p) != sha:
            bad.append(f"changed: {_KINDS[kind]}/{rel} has the right size and other bytes")
    for folder in ("db", "files", "broker"):
        if (backup_dir / folder).is_dir():
            for _rel, real in _walk(backup_dir / folder):
                if real not in listed:
                    bad.append(f"not in the manifest: {real.relative_to(backup_dir)}")
    return bad


def _live_counts(db: Path, report: list) -> "dict | None":
    try:
        return table_counts(db, live=True)
    except (BackupError, sqlite3.Error) as exc:
        report.append(f"  (the live database {db} was not read: {exc})")
        return None


def restore_test(backup_dir: Path, scratch: Path, store: "Path | None" = None) -> list:
    """Check every file of the backup against its MANIFEST, copy its databases into the empty folder `scratch` and
    check them; returns the report lines. Raises BackupError on any difference."""
    if not (backup_dir / "MANIFEST").is_file():
        raise BackupError(f"{backup_dir} is not a backup made by this script (no MANIFEST)")
    if scratch.exists() and any(scratch.iterdir()):
        raise BackupError(f"scratch folder {scratch} is not empty; use a new one")
    entries = _read_manifest(backup_dir)
    failed = verify_manifest(backup_dir, entries)
    if failed:
        raise BackupError("the backup does not match its MANIFEST:\n  " + "\n  ".join(failed))
    old = os.umask(0o077)
    try:
        scratch.mkdir(parents=True, exist_ok=True)
        report, failed = [], []
        dbs = [e[3] for e in entries if e[0] == "db"]
        if not dbs:
            report.append("no database in this backup")      # the MANIFEST says the store had none
        for rel in dbs:
            (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup_dir / "db" / rel, scratch / rel)
            verdict = integrity(scratch / rel)
            report.append(f"{rel}: integrity_check {verdict}")
            if verdict != "ok":
                failed.append(str(rel))
            restored = table_counts(scratch / rel)
            live = _live_counts(store / rel, report) if store is not None and (store / rel).is_file() else None
            for name, count in restored.items():
                tail = "" if live is None else f"  live {live.get(name, 'missing')}"
                report.append(f"  {name}: {count} rows in the backup{tail}")
        counts = {k: sum(1 for e in entries if e[0] == k) for k in _KINDS}
        report.append(f"manifest: {len(entries)} files checked by size and hash "
                      f"({counts['db']} database, {counts['file']} store, {counts['broker']} broker)")
        if failed:
            raise BackupError("; ".join(failed) + "\n" + "\n".join(report))
        return report
    finally:
        os.umask(old)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--store", required=True, type=Path)
    b.add_argument("--dest", required=True, type=Path)
    b.add_argument("--broker-data", type=Path)
    b.add_argument("--db-only", action="store_true", help="copy the databases only")
    b.add_argument("--allow-root", action="store_true", help="run although the user is root (see the README)")
    r = sub.add_parser("restore-test")
    r.add_argument("--backup", required=True, type=Path)
    r.add_argument("--scratch", required=True, type=Path)
    r.add_argument("--store", type=Path)
    args = ap.parse_args(argv)
    old_handlers = {}
    try:
        old_handlers = {sig: signal.signal(sig, _raise_stopped) for sig in _STOP_SIGNALS}
    except ValueError:                                      # not the main thread (a test harness): python's own handlers stay
        pass
    try:
        if args.cmd == "backup":
            if os.geteuid() == 0 and not args.allow_root:
                print("refused: this is running as root. Run it as the user who owns the store (for example "
                      "`sudo -u <store owner> python3 composeserver_backup.py ...`), or pass --allow-root if you "
                      "must read a broker folder only root can read. Nothing was done.", file=sys.stderr)
                return 2
            if args.db_only and args.broker_data is not None:
                print("note: --db-only copies the databases only; --broker-data is left out of this backup",
                      file=sys.stderr)
            out = backup(args.store, args.dest, args.broker_data, args.db_only)
            print((out / "MANIFEST").read_text(), end="")
            print(f"backup written: {out}")
        else:
            for line in restore_test(args.backup, args.scratch, args.store):
                print(line)
            print("restore test passed; nothing was put back")
    except (BackupError, sqlite3.Error, OSError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    except (Stopped, KeyboardInterrupt) as exc:
        signum = exc.signum if isinstance(exc, Stopped) else signal.SIGINT
        print(f"STOPPED by {signal.Signals(signum).name}: the run did not finish", file=sys.stderr)
        return 128 + int(signum)
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    sys.exit(main())
