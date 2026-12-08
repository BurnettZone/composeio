#!/usr/bin/env python3
"""singleton — the ONE host-level flock singleton every long-running console daemon uses.

[SPEC:CXC-IC-SINGLETON] (generalized from [SPEC:CXC-IC-CHANNEL] IC-C15).

The defect class this closes: a daemon's MQTT client-id was PID-suffixed
(`<role>-<os.getpid()>`), so two instances of the SAME daemon got DIFFERENT
client-ids and COEXISTED on the broker instead of colliding — each
publishing/relaying, DOUBLING the output (David's message reaching the
Intelligence twice; every thread bubble rendered twice). channel_bridge was
hardened with a per-`<id>` flock; this module is THAT implementation, extracted
so every daemon reuses it BY REFERENCE.

Why one shared module and not a copy per daemon: a copy in ~15 files is the exact
fork-divergence the subagent chip once had — a fix that
must be re-applied 15x is a fix that will drift. So this holds the ONLY host-lock
call site in the repo (grep-provable, asserted by
``compose_projects/intelligence/publisher/test_singleton_hardening.py``).

``acquire_singleton(name)`` is a NON-BLOCKING exclusive host lock keyed on the
daemon's ROLE. Whoever holds it is THE instance; any second instance — from ANY
launch path (a standalone process, an in-process console daemon-thread, or the
headless fallback) — gets ``None`` and must yield. flock is per
open-file-description, so a second acquire fails even from another THREAD of the
same process — which is exactly the in-process console case a broker rule and a
`pkill` sweep both miss.
"""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile

_LOG = logging.getLogger("singleton")
_LOGGED: set = set()                           # (path, pid, why) already logged: log each once


class LockDirMissing(RuntimeError):
    """A test asked for a singleton lock with no lock dir set. A RuntimeError that carries
    ``lock_dir_missing`` so a caller can tell it from any other lock fault and re-raise it."""
    lock_dir_missing = True


def singleton_lock_path(name: str, lock_dir: str | None = None) -> str:
    """The host lock file for the daemon role ``name``. Honors
    ``$COMPOSEIO_LOCK_DIR`` (test / multi-tenant override), else the system
    tempdir. Filename: ``composeio-<name>.lock``.

    In a TEST (``$PYTEST_CURRENT_TEST`` is set) with neither an argument nor
    ``$COMPOSEIO_LOCK_DIR`` this REFUSES (``RuntimeError``) instead of falling back to
    the system tempdir: that dir is shared by every process of the user, and a
    superseding launcher elsewhere on the machine would find a test's pid in it. The
    python test suite sets a private dir in its conftest, so it never gets here."""
    d = lock_dir or os.environ.get("COMPOSEIO_LOCK_DIR")
    if not d:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            msg = ("singleton lock refused: COMPOSEIO_LOCK_DIR is unset in a test, so the lock would land in "
                   "the shared system temp dir, where another run could supersede (kill) this process; "
                   "set COMPOSEIO_LOCK_DIR to a private directory before the process starts")
            _log_once("", 0, "lock-dir-missing", msg)     # said once; every caller re-raises, none swallows
            raise LockDirMissing(msg)
        d = tempfile.gettempdir()
    return os.path.join(d, f"composeio-{name}.lock")


def _flock_exclusive_nb(fh) -> bool:
    """THE one host-lock primitive: try a NON-BLOCKING exclusive ``flock`` on ``fh``.
    Returns ``True`` if we acquired it, ``False`` if another live holder has it.

    This is the SINGLE ``fcntl.flock`` CALL SITE in the whole repo (IC-C17,
    grep-proven by ``test_exactly_one_flock_call_site`` — which is why the prose here
    avoids the literal open-paren token it counts): ACQUIRE, RECLAIM, PROBE and
    SUPERSEDE all funnel through here so the lock semantics never fork. There is NO
    matching flock UNLOCK call anywhere — RELEASE is done by CLOSING the fh (the
    kernel frees the flock on close / process death), which is why a second
    flock-for-unlock call would break the single-call-site invariant. Callers on a
    non-POSIX platform (no ``fcntl``) must not reach here."""
    import fcntl
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False                           # a live holder has it


def _read_record(path: str) -> tuple[int, str | None, str | None]:
    """``(pid, start, command)`` a lock file records. The file is ``<pid>``, then
    ``start=<process start time>``, then ``cmd=<command line>``, one per line, written by
    the holder. ``pid`` is 0 when unreadable; ``start``/``command`` are None for a record
    that carries no identity (an older writer wrote the pid alone)."""
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return 0, None, None
    try:
        pid = int(lines[0].strip()) if lines else 0
    except ValueError:
        return 0, None, None
    start = cmd = None
    for line in lines[1:]:
        if line.startswith("start="):
            start = line[len("start="):]
        elif line.startswith("cmd="):
            cmd = line[len("cmd="):]
    return pid, start, cmd


def _recorded_pid(path: str) -> int | None:
    """The pid a lock file records (its holder wrote it), or None if unreadable."""
    return _read_record(path)[0] or None


def _ps_field(pid: int, field: str) -> str | None:
    """One ``ps`` field of ``pid``: the text, ``""`` if there is no such process, or None
    if ``ps`` cannot be run (then nothing can be verified)."""
    try:
        out = subprocess.run(["ps", "-ww", "-o", f"{field}=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5, env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else ""


def _live_identity(pid: int) -> tuple[str, str] | tuple[()] | None:
    """``(start time, command line)`` of the live process ``pid``; ``()`` if there is
    none; None if it cannot be told."""
    start, cmd = _ps_field(pid, "lstart"), _ps_field(pid, "command")
    if start is None or cmd is None:
        return None
    return (start, cmd.replace("\n", " ")) if start and cmd else ()


_OWN_IDENTITY: dict = {}


def _own_identity() -> tuple[str, str] | None:
    """This process's identity as ``_live_identity`` reports it (cached per pid)."""
    pid = os.getpid()
    if pid not in _OWN_IDENTITY:
        ident = _live_identity(pid)
        _OWN_IDENTITY.clear()
        _OWN_IDENTITY[pid] = ident or None
    return _OWN_IDENTITY[pid]


def _own_record() -> str:
    """The text of this process's lock record: its pid, start time and command line. Runs
    ``ps`` (once per process, cached), so call it BEFORE taking a lock, never while holding
    one that a superseding launcher may be reading."""
    lines = [str(os.getpid())]
    ident = _own_identity()
    if ident:
        lines += [f"start={ident[0]}", f"cmd={ident[1]}"]
    return "\n".join(lines) + "\n"


def _write_record(fh, record: str | None = None) -> None:
    """Write this process's record into the held lock."""
    fh.write(_own_record() if record is None else record)


def _holder_state(record: tuple[int, str | None, str | None]) -> str:
    """Is the recorded pid still the process that wrote the lock?

    ``"ok"`` same start time and command line; ``"different"`` a live process that is not
    the writer (a recycled pid, another program); ``"gone"`` no such process;
    ``"unverifiable"`` the record carries no identity, or ``ps`` cannot be run. Only
    ``"ok"`` licenses a signal."""
    pid, start, cmd = record
    if start is None or cmd is None:
        return "unverifiable"
    live = _live_identity(pid)
    if live is None:
        return "unverifiable"
    if not live:
        return "gone"
    return "ok" if live == (start, cmd) else "different"


def _log_once(path: str, pid: int, why: str, message: str) -> None:
    key = (path, pid, why)
    if key not in _LOGGED:
        _LOGGED.add(key)
        _LOG.warning(message)


def _unverifiable_line(path: str, record: tuple[int, str | None, str | None]) -> str:
    """The one line logged when the recorded holder cannot be verified: names the pid and
    its command line, says it is an older version holding the singleton, and what to do."""
    pid = record[0]
    live = _ps_field(pid, "command")
    if live is None:
        return (f"singleton {path}: pid {pid} holds the lock but ps cannot be run, so it cannot be "
                f"verified; not signalling it")
    if not live:
        return (f"singleton {path}: the lock is held, but its record (an older version's: pid only) names "
                f"pid {pid}, which is not running; not signalling anything. Close the older launcher "
                f"processes that still run, then start again")
    return (f"singleton {path}: pid {pid} ({live}) is an older version holding the singleton; its lock "
            f"records no process identity, so it cannot be verified and is not signalled. To take over, "
            f"close it (quit that launcher yourself), then start again")


def _pid_alive(pid: int | None) -> bool:
    """Best-effort 'is this pid a live process?' — the non-POSIX probe fallback."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                            # exists, just not ours to signal
    except OSError:
        return False
    return True


def acquire_singleton(name: str, lock_dir: str | None = None):
    """Try to become THE instance for role ``name``. Returns the held lock file
    object on success (KEEP A REFERENCE for the process/thread lifetime — the
    lock releases when the fh is closed or the process dies) or ``None`` if
    another instance already owns it (the caller must then yield).

    Uses a non-blocking exclusive ``flock`` (the shared ``_flock_exclusive_nb``
    primitive — the ONE call site); on a platform without ``fcntl`` (non-POSIX) it
    degrades to always-acquire so the daemon still runs (the broker-level stable
    client-id then remains the sole guard). Writes the pid, the process start time and the
    command line into the lock file (the identity a superseding caller verifies, and
    operator visibility)."""
    try:
        import fcntl  # noqa: F401 — presence check for the non-POSIX degrade
    except ImportError:                       # non-POSIX: no host lock available
        return open(os.devnull, "w")
    path = singleton_lock_path(name, lock_dir)
    # "a+" (create, NEVER truncate on open): a FAILED acquire must leave the
    # holder's pid intact in the file so a superseding caller can read + reap it.
    # A "w" open truncated it on every contended attempt — the pid vanished and
    # SUPERSEDE had nobody to signal.
    record = _own_record()                     # BEFORE the lock: two `ps` runs must not sit between lock and record
    fh = open(path, "a+")
    if not _flock_exclusive_nb(fh):
        fh.close()
        return None                            # another instance holds it — yield
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(record)                       # ONE write, straight after the truncate: no `ps`, no wait
        fh.flush()
    except OSError:
        pass
    return fh


def acquire_singleton_reclaiming(name: str, lock_dir: str | None = None,
                                 poll_s: float = 5.0, should_stop=None,
                                 on_yield=None):
    """RECLAIM-ON-RELEASE variant ([SPEC:CXC-IC-SINGLETON] publisher bounce-safety,
    IC-C27 2026-08-05, after the channel bridge stayed offline): for a
    console PUBLISHER (yield-if-held) that must SURVIVE A BOUNCE.

    The plain ``acquire_singleton`` is a ONE-SHOT: a daemon that loses the boot
    race (the fresh console's relay racing the DYING old console's relay across a
    /bounce-console) yields and NEVER re-attempts — so when the predecessor finally
    dies and the flock FREES, the successor has already given up and the feed stays
    DARK though nothing owns the lock. This closes that gap WITHOUT reaping a live
    incumbent (that is SUPERSEDE, wrong for a healthy publisher you must not kill):
    it WAITS — re-attempting the SAME non-blocking ``acquire_singleton`` every
    ``poll_s`` — and returns the held fh the MOMENT the incumbent releases (flock
    releases on the holder's death, kernel-guaranteed; no LWT/retained message).
    While the incumbent lives it never relays (anti-doubling, IC-C15/IC-C17 intact).

    Reuses the ONE ``acquire_singleton`` (hence the single shared lock call site) —
    this is a retry loop, not a second lock implementation. ``on_yield()`` (optional)
    fires ONCE, the first time it must wait (so the log says "yielding" once, not
    every poll). ``should_stop()`` (optional) breaks the wait and returns ``None``
    (a stop signal / test hook); absent, it waits until it can reclaim. Returns the
    held lock fh (KEEP A REFERENCE — see ``acquire_singleton``)."""
    import time
    fh = acquire_singleton(name, lock_dir)
    if fh is not None:
        return fh                                  # won it outright — no wait
    if on_yield is not None:
        on_yield()                                 # log the yield ONCE
    while should_stop is None or not should_stop():
        time.sleep(poll_s)
        fh = acquire_singleton(name, lock_dir)
        if fh is not None:
            return fh                              # incumbent released — RECLAIMED
    return None                                    # stop signalled before reclaim


def acquire_singleton_superseding(name: str, lock_dir: str | None = None,
                                  grace_s: float = 5.0, poll_s: float = 0.1):
    """SUPERSEDE variant ([SPEC:CXC-IC-SINGLETON] launcher case, D5): for a
    single-instance daemon whose NEWEST launch must WIN — the launcher / PTY
    proxy, where a resume/restart INTENDS the fresh instance to re-host and a
    plain yield-if-held (``acquire_singleton``) would make the new launcher exit
    and SILENTLY fail the restart.

    Try to acquire; if another instance holds the lock, read the identity it
    recorded (pid, start time, command line), SIGTERM it, and poll until it
    releases (up to ``grace_s``); escalate to SIGKILL if it will not exit. Returns
    the held lock fh once acquired, or ``None`` if it could not be (holder pid
    unreadable, not ours to signal, or not verifiable).

    NEVER SIGNALS A PID IT HAS NOT VERIFIED. Before SIGTERM, and again before
    SIGKILL, the recorded pid must still be the process that wrote the lock (same
    start time, same command line). If a live process with that pid is NOT the
    writer (a recycled pid, another program) nothing is signalled: the lock is
    treated as stale, taken, and one line is logged. A record with no identity
    (written by an older version) cannot be verified: nothing is signalled and the
    call returns ``None`` (yield), one line logged: it names the pid and its command
    line, says an older version holds the singleton, and that the user can close it.
    KNOWN LIMIT: the record is a local file, trusted as far as its owner's permissions
    (a writer of the lock dir can name any same-user pid with its true start time and
    command line); the check proves the record's claim, not that the pid holds the lock.

    Use ONLY where superseding an incumbent is the intended semantic. For a
    console PUBLISHER the incumbent should keep serving — use ``acquire_singleton``
    (yield-if-held) there, NOT this. flock releases on process death, so a crashed
    predecessor never blocks; this handles the LIVE-overlap case a bare flock
    can't (the new launcher started before the old finished tearing down)."""
    fh = acquire_singleton(name, lock_dir)
    if fh is not None:
        return fh                                  # no predecessor — clean acquire
    path = singleton_lock_path(name, lock_dir)
    record = _await_record(path, name, lock_dir, (grace_s, poll_s))
    if not isinstance(record, tuple):
        return record                              # the holder let go while we waited: ``record`` is the lock
    if record[0] <= 0 or record[0] == os.getpid():
        return acquire_singleton(name, lock_dir)   # no distinct holder to reap
    return _supersede_verified(name, lock_dir, path, record, (grace_s, poll_s))


RECORD_WAIT_S = 2.0          # how long a superseder waits for a holder that has the lock but no record yet


def _await_record(path: str, name: str, lock_dir: str | None, timing: tuple):
    """The record of the holder of ``path``. A holder takes the lock and then writes its
    record, so for an instant a held lock has an EMPTY file: that is a holder not yet
    ready to be read, not a lock with nobody to reap. Wait for the record (re-trying the
    lock on each poll: the holder may be gone); the held lock fh if it came free; the
    record read last (pid 0) if none appeared within ``RECORD_WAIT_S`` or the grace."""
    import time
    grace_s, poll_s = timing
    record = _read_record(path)
    deadline = time.time() + min(RECORD_WAIT_S, grace_s)
    while record[0] <= 0 and time.time() < deadline:
        time.sleep(poll_s)
        fh = acquire_singleton(name, lock_dir)
        if fh is not None:
            return fh
        record = _read_record(path)
    if record[0] <= 0:
        _log_once(path, 0, "no-record", f"singleton {path}: the lock is held but its file names no holder "
                  f"after {RECORD_WAIT_S:g}s; nothing to signal, yielding")
    return record


def _signal_holder(pid: int, sig) -> bool:
    """Send ``sig`` to a VERIFIED holder; False when it is not ours to signal."""
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass                                       # already gone — fall to re-acquire
    except PermissionError:
        return False
    return True


def _open_guard(path: str):
    """The guard of the stale take: an exclusive flock on ``<lock>.take``, or None when
    another taker holds it (that taker is the one; this one yields)."""
    try:
        fh = os.fdopen(os.open(path + ".take", os.O_RDWR | os.O_CREAT, 0o600), "a+")
    except OSError:
        return None
    if _flock_exclusive_nb(fh):
        return fh
    fh.close()
    return None


def _replace_lock_file(path: str, judged: tuple):
    """Swap a fresh, already-locked file in for the lock file at ``path`` (``rename`` is
    atomic: ``path`` is never missing), after reading the record once more. Returns the
    held fh, or None if the record changed or the file could not be made."""
    tmp = f"{path}.new.{os.getpid()}"
    record_text = _own_record()
    try:
        fh = os.fdopen(os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), "a+")
    except OSError:
        return None
    try:
        if not _flock_exclusive_nb(fh) or _read_record(path) != judged:
            raise OSError("the lock changed under the take")
        _write_record(fh, record_text)
        fh.flush()
        os.replace(tmp, path)
        return fh
    except OSError:
        fh.close()
        try:
            os.unlink(tmp)                         # our own temp file, never the lock
        except OSError:
            pass
        return None


def _take_stale(name: str, lock_dir: str | None, path: str, judged: tuple):
    """The holder ``judged`` recorded is not the process that wrote the lock. Try the lock
    once more; else replace the lock file, but ONLY under the take guard and only if the
    record is read AGAIN and is still ``judged`` and still not its writer. A record that
    now names a live, verified process (a new instance took the lock meanwhile) is never
    replaced; of several racing takers exactly one replaces, the rest yield (None)."""
    fh = acquire_singleton(name, lock_dir)
    if fh is not None:
        return fh
    guard = _open_guard(path)
    if guard is None:
        return None                                # another taker is mid-take: it is the one
    try:
        current = _read_record(path)
        if current != judged or _holder_state(current) != "different":
            _log_once(path, current[0], "owned", f"singleton {path}: the lock is now owned by pid "
                      f"{current[0]}; not replacing it")
            return acquire_singleton(name, lock_dir)
        return _replace_lock_file(path, judged)
    finally:
        guard.close()


def _supersede_verified(name: str, lock_dir: str | None, path: str, record, timing: tuple):
    import time
    import signal
    grace_s, poll_s = timing
    pid = record[0]
    for sig, window in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 1.0)):
        state = _holder_state(record)              # verified before EACH signal
        if state == "different":
            _log_once(path, pid, state, f"singleton {path}: pid {pid} is no longer the process that "
                      f"wrote the lock (start time or command line differ); treating the lock as "
                      f"stale, not signalling")
            return _take_stale(name, lock_dir, path, record)
        if state == "unverifiable":
            _log_once(path, pid, state, _unverifiable_line(path, record))
            return None
        if state == "ok" and not _signal_holder(pid, sig):
            return None                            # not ours to reap
        deadline = time.time() + window
        while time.time() < deadline:
            fh = acquire_singleton(name, lock_dir)
            if fh is not None:
                return fh
            time.sleep(poll_s)
    return acquire_singleton(name, lock_dir)       # final try after SIGKILL


def probe_singleton_path(path: str) -> tuple[bool | None, int | None]:
    """NON-DESTRUCTIVE liveness probe of a singleton lock FILE — the shared
    primitive the daemon-liveness watcher (`daemon_watch.probe_flock`) reuses so it
    no longer hand-rolls its own ``fcntl.flock`` (restoring the single-call-site
    invariant, IC-C17). Returns ``(held_by_a_live_process, recorded_pid)``.

    Reuses ``_flock_exclusive_nb`` (the ONE flock call site): a TRY-acquire that
    SUCCEEDS proves nobody was holding it (DOWN) — we release AT ONCE by closing the
    fh (no ``LOCK_UN`` call, so no second flock site); a try-acquire that FAILS means
    a live holder has it (UP). NEVER disturbs a real holder — we only ever hold it in
    the instant it was free. The file's absence is DOWN. On a non-POSIX platform (no
    ``fcntl``) it degrades to a pid-alive check on the recorded pid, exactly as the
    old hand-rolled probe did."""
    pid = _recorded_pid(path)
    try:
        import fcntl  # noqa: F401 — presence check for the non-POSIX degrade
    except ImportError:
        return (_pid_alive(pid) if pid else False), pid
    try:
        fh = open(path, "r+")                       # r+ : never create, never truncate
    except OSError:
        return False, None                          # no lock file -> down
    try:
        if _flock_exclusive_nb(fh):
            return False, pid                        # WE took it -> nobody held it -> down
        return True, pid                             # a live holder has it -> up
    finally:
        fh.close()                                   # release (if held) / just close
