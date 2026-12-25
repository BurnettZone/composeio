"""The backup script of the ComposeServer container (services/composeserver/composeserver_backup.py), and the
container files beside it. No Docker and no network: a store is made in a temporary folder."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import signal
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

SERVICE = Path(__file__).resolve().parent.parent / "services" / "composeserver"
_spec = importlib.util.spec_from_file_location("composeserver_backup", SERVICE / "composeserver_backup.py")
cb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cb)


@pytest.fixture()
def store(tmp_path):
    s = tmp_path / "store"
    (s / "assets" / "images").mkdir(parents=True)
    (s / "assets" / "images" / "a.png").write_bytes(b"png-bytes")
    (s / "configs").mkdir()
    (s / "configs" / "m.bin").write_bytes(b"cfg")
    con = sqlite3.connect(s / "docstore.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")  # keep the rows in the -wal file, as a busy server does
    con.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, body TEXT)")
    con.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO docs(body) VALUES (?)", [("x",)] * 7)
    con.commit()
    assert (s / "docstore.db-wal").stat().st_size > 0
    yield s, con
    con.close()


def test_backup_takes_the_wal_rows_and_the_files(store, tmp_path):
    s, _con = store
    dest = tmp_path / "dest"
    dest.mkdir()
    broker = tmp_path / "broker"
    broker.mkdir()
    (broker / "mosquitto.db").write_bytes(b"not sqlite")
    out = cb.backup(s, dest, broker)
    assert cb.integrity(out / "db" / "docstore.db") == "ok"
    assert cb.table_counts(out / "db" / "docstore.db") == {"docs": 7, "tags": 0}
    assert (out / "files" / "assets" / "images" / "a.png").read_bytes() == b"png-bytes"
    assert (out / "broker" / "mosquitto.db").read_bytes() == b"not sqlite"
    assert not list((out / "files").rglob("*.db*"))      # no raw copy of a live database
    assert stat.S_IMODE(out.stat().st_mode) == 0o700   # readable by its owner only


def test_two_backups_never_overwrite_and_the_store_is_unchanged(store, tmp_path):
    s, _con = store
    before = sorted((p.name, p.stat().st_size) for p in s.rglob("*") if p.is_file())
    dest = tmp_path / "dest"
    dest.mkdir()
    first = cb.backup(s, dest)
    assert first.exists()
    with pytest.raises(cb.BackupError):
        cb.online_copy(s / "docstore.db", first / "db" / "docstore.db")
    assert sorted((p.name, p.stat().st_size) for p in s.rglob("*") if p.is_file()) == before


def test_restore_test_counts_against_the_live_database(store, tmp_path):
    s, con = store
    dest = tmp_path / "dest"
    dest.mkdir()
    out = cb.backup(s, dest)
    con.execute("INSERT INTO docs(body) VALUES ('later')")
    con.commit()
    report = cb.restore_test(out, tmp_path / "scratch", s)
    text = "\n".join(report)
    assert "docstore.db: integrity_check ok" in text
    assert "docs: 7 rows in the backup  live 8" in text
    assert "tags: 0 rows in the backup  live 0" in text
    assert cb.table_counts(s / "docstore.db")["docs"] == 8     # nothing was put back


def test_restore_test_refuses_a_scratch_folder_that_is_not_empty(store, tmp_path):
    s, _con = store
    dest = tmp_path / "dest"
    dest.mkdir()
    out = cb.backup(s, dest)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "x").write_text("x")
    with pytest.raises(cb.BackupError, match="not empty"):
        cb.restore_test(out, scratch)


def test_restore_test_fails_on_a_damaged_database(store, tmp_path):
    s, _con = store
    dest = tmp_path / "dest"
    dest.mkdir()
    out = cb.backup(s, dest)
    db = out / "db" / "docstore.db"
    data = bytearray(db.read_bytes())
    for i in range(4096 + 100, len(data), 997):
        data[i] ^= 0xFF
    db.write_bytes(bytes(data))
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "s2")]) == 1


def test_a_store_with_no_database_still_backs_up(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    (s / "f").write_text("1")
    d = tmp_path / "d"
    d.mkdir()
    out = cb.backup(s, d)
    assert cb.restore_test(out, tmp_path / "sc")[0] == "no database in this backup"


def test_main_reports_a_missing_store(tmp_path):
    assert cb.main(["backup", "--store", str(tmp_path / "none"), "--dest", str(tmp_path)]) == 1


def _service():
    compose = yaml.safe_load((SERVICE / "docker-compose.yml").read_text())
    return compose["services"]["composeserver"]


def test_the_broker_is_reached_by_host_gateway_unless_the_user_sets_an_address():
    assert _service()["extra_hosts"] == ["${BROKER_NAME:-mqtt-broker.local}:${BROKER_ADDRESS:-host-gateway}"]
    env = (SERVICE / ".env.example").read_text()
    assert "BROKER_ADDRESS=host-gateway" in env


def test_logs_are_limited_and_a_health_check_only_marks():
    svc = _service()
    assert svc["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "5"}}
    hc = svc["healthcheck"]
    assert (hc["interval"], hc["retries"]) == ("30s", 3)
    assert "start_period" in hc and "/health" in hc["test"][-1]
    assert svc["container_name"] == "${CONTAINER_NAME:-composeserver}"
    assert svc["restart"] == "unless-stopped"   # a failed check marks the container; the restart policy is not about it


def test_ports_are_on_this_machine_only_by_default():
    assert _service()["ports"] == ["${BIND_ADDRESS:-127.0.0.1}:8420:8420"]
    assert "BIND_ADDRESS=127.0.0.1" in (SERVICE / ".env.example").read_text()


def test_the_example_files_name_no_real_host_or_address():
    for name in ("docker-compose.yml", ".env.example", "tenant.example.json", "README.md", "Dockerfile",
                 "Dockerfile.dockerignore", ".gitignore", "composeserver_backup.py"):
        text = (SERVICE / name).read_text()
        for bad in ("192.168.", "/users/", "/home/"):
            assert bad not in text.lower(), (name, bad)


def test_db_only_copies_the_databases_and_nothing_else(store, tmp_path):
    s, _con = store
    dest = tmp_path / "dest"
    dest.mkdir()
    out = cb.backup(s, dest, db_only=True)
    assert cb.table_counts(out / "db" / "docstore.db")["docs"] == 7
    assert not (out / "files").exists() and not (out / "broker").exists()
    assert cb.restore_test(out, tmp_path / "sc")[0] == "docstore.db: integrity_check ok"


# ---------------------------------------------------------------------------------------------------------------
# Container files, health check, backup and restore-test: each test below pins one behaviour.
# ---------------------------------------------------------------------------------------------------------------
REPO = SERVICE.parent.parent


def _rx(pattern: str) -> "re.Pattern":
    """A .dockerignore pattern as a regex over a path: `**` any depth, `*` and `?` inside one name."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile("^" + out + "$")


def _ignored(path: str, patterns: list) -> bool:
    """Docker's rule: the last pattern that matches the path or one of its parent folders decides."""
    parts = path.split("/")
    prefixes = ["/".join(parts[:k]) for k in range(1, len(parts) + 1)]
    verdict = False
    for pat in patterns:
        neg = pat.startswith("!")
        rx = _rx(pat[1:] if neg else pat)
        if any(rx.match(pre) for pre in prefixes):
            verdict = not neg
    return verdict


def _ignore_patterns() -> list:
    f = SERVICE / "Dockerfile.dockerignore"
    assert f.is_file(), "no Dockerfile.dockerignore beside the Dockerfile"
    return [l.strip() for l in f.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def _copy_sources() -> list:
    srcs = []
    for line in (SERVICE / "Dockerfile").read_text().splitlines():
        m = re.match(r"\s*COPY\s+(?:--\S+\s+)*(.+)$", line)
        if m:
            parts = m.group(1).split()
            srcs += [p.rstrip("/") for p in parts[:-1]]
    return srcs


def _in_image(path: str) -> bool:
    pats = _ignore_patterns()
    in_copy = any(path == s or path.startswith(s + "/") for s in _copy_sources())
    return in_copy and not _ignored(path, pats)


def test_the_image_cannot_take_in_the_users_settings_or_data():
    for secret in ("services/composeserver/.env", "services/composeserver/tenant.json",
                   "services/composeserver/store/docstore.db", "services/composeserver/store/assets/images/a.png",
                   "services/composeserver/docker-compose.override.yml", "services/composeserver/my-tenant.json",
                   "services/composeserver/backups/composeserver-1/db/x.db", "services/composeserver/.env.local"):
        assert not _in_image(secret), secret
    for needed in ("python/composeio/composeserver_host.py", "python/composebus/__init__.py",
                   "services/bus_storage/server.py", "services/time_service/plugin.py",
                   "services/composeserver/requirements.txt"):
        assert _in_image(needed), needed
    assert "services/composeserver/requirements.txt" in _copy_sources()


def test_the_image_test_can_fail_when_requirements_is_not_let_back_in():
    """Negative control: without the line that lets requirements.txt back in, the test's own check says so."""
    pats = [p for p in _ignore_patterns() if p != "!services/composeserver/requirements.txt"]
    assert _ignored("services/composeserver/requirements.txt", pats)
    assert not _ignored("services/composeserver/requirements.txt", _ignore_patterns())


def test_the_image_leaves_out_keys_certificates_secrets_and_a_virtualenv():
    for name in ("x.key", "x.pem", "secrets.yaml", "x.creds", ".venv/bin/python"):
        for folder in ("services/bus_storage", "python/composeio", "services/time_service/sub"):
            assert not _in_image(f"{folder}/{name}"), f"{folder}/{name}"


def test_the_dockerfile_copies_named_folders_not_the_whole_services_tree():
    text = (SERVICE / "Dockerfile").read_text()
    for line in text.splitlines():
        if line.strip().startswith("COPY"):
            src = line.split()[1:-1][-1].rstrip("/")
            assert src not in (".", "services", "python"), line
    # the folder that holds the user's data is not one of the sources
    assert not any(s == "services/composeserver" for s in _copy_sources())


def test_git_ignores_the_users_settings_and_data_of_the_service_folder():
    if not (REPO / ".git").exists() or shutil.which("git") is None:
        pytest.skip("not a git checkout")
    names = [".env", "tenant.json", "store/docstore.db", "docker-compose.override.yml", "backups/x"]
    r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "--no-index", "-v", *[f"services/composeserver/{n}" for n in names]],
                       capture_output=True, text=True, timeout=60)
    ignored = {l.split("\t")[1] for l in r.stdout.splitlines()}
    assert ignored == {f"services/composeserver/{n}" for n in names}, (ignored, r.stderr)
    r2 = subprocess.run(["git", "-C", str(REPO), "check-ignore", "--no-index", "services/composeserver/tenant.example.json",
                         "services/composeserver/.env.example"], capture_output=True, text=True, timeout=60)
    assert r2.stdout.strip() == ""    # the examples stay tracked


# --- the broker -------------------------------------------------------------------------------------------------
def test_the_broker_instructions_say_how_to_let_the_container_in():
    readme = (SERVICE / "README.md").read_text()
    compose = (SERVICE / "docker-compose.yml").read_text()
    for text in (readme, compose):
        assert "<docker-bridge-address>" in text
    assert "listener 1883 127.0.0.1" in readme
    assert "listener 1883 <docker-bridge-address>" in readme
    assert "password_file" in readme and "allow_anonymous true" in readme
    assert re.search(r"(?i)refus", readme) and re.search(r"(?i)anonymous", compose)
    # the broker section must not offer a bare `listener 1883` as the fix without saying what it does to anonymous clients
    broker = readme.split("## The broker", 1)[1].split("## Logs", 1)[0]
    assert "anyone who can reach" in broker.lower() or "whoever can reach" in broker.lower()
    assert "username" in broker and "tenant.json" in broker


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _mosquitto_pub(port: int, *auth: str) -> int:
    try:
        return subprocess.run(["mosquitto_pub", "-h", "127.0.0.1", "-p", str(port), "-t", "t", "-m", "x", "-q", "1",
                               *auth], capture_output=True, timeout=20).returncode
    except subprocess.TimeoutExpired:
        return 124


@pytest.mark.skipif(not (shutil.which("mosquitto") and shutil.which("mosquitto_pub") and shutil.which("mosquitto_passwd")),
                    reason="Mosquitto is not installed here")
def test_mosquitto_with_a_listener_refuses_anonymous_clients_unless_told_otherwise(tmp_path):
    """The README's three broker setups, run on loopback with a throw-away broker (Mosquitto 2.x)."""
    pw = tmp_path / "pw"
    subprocess.run(["mosquitto_passwd", "-b", "-c", str(pw), "bususer", "pw-for-the-test"], check=True,
                   capture_output=True, timeout=20)
    cases = {
        "listener": ("listener {p} 127.0.0.1\n", "anon-refused"),
        "open": ("listener {p} 127.0.0.1\nallow_anonymous true\n", "anon-ok"),
        "password": ("listener {p} 127.0.0.1\nallow_anonymous false\npassword_file " + str(pw) + "\n", "login"),
    }
    for name, (conf, expect) in cases.items():
        port = _free_port()
        cfg = tmp_path / f"{name}.conf"
        cfg.write_text(conf.format(p=port))
        proc = subprocess.Popen(["mosquitto", "-c", str(cfg)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.2).close()
                    break
                except OSError:
                    time.sleep(0.1)
            anon = _mosquitto_pub(port)
            if expect == "anon-refused":
                assert anon == 5
            elif expect == "anon-ok":
                assert anon == 0
            else:
                assert anon == 5
                assert _mosquitto_pub(port, "-u", "bususer", "-P", "pw-for-the-test") == 0
                assert _mosquitto_pub(port, "-u", "bususer", "-P", "wrong") == 5
        finally:
            proc.terminate()
            proc.wait(timeout=10)


# --- restore-test checks the whole manifest -----------------------------------------------------------------------
def _made(store, tmp_path, with_broker=True):
    s, _con = store
    dest = tmp_path / "dest"
    dest.mkdir(exist_ok=True)
    kw = {}
    if with_broker:
        b = tmp_path / "broker"
        b.mkdir(exist_ok=True)
        (b / "mosquitto.db").write_bytes(b"retained-bytes")
        kw["broker_data"] = b
    return cb.backup(s, dest, **kw)


def _restore(out, tmp_path, n=[0]):
    n[0] += 1
    return cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / f"sc{n[0]}")])


def test_restore_test_passes_on_a_whole_backup(store, tmp_path):
    out = _made(store, tmp_path)
    assert _restore(out, tmp_path) == 0


def test_restore_test_fails_when_a_database_is_missing(store, tmp_path):
    out = _made(store, tmp_path)
    (out / "db" / "docstore.db").unlink()
    assert _restore(out, tmp_path) == 1


def test_restore_test_fails_when_an_image_is_missing_short_or_changed(store, tmp_path):
    out = _made(store, tmp_path)
    img = out / "files" / "assets" / "images" / "a.png"
    original = img.read_bytes()
    img.write_bytes(b"")
    assert _restore(out, tmp_path) == 1                 # emptied
    img.write_bytes(original[:-1])
    assert _restore(out, tmp_path) == 1                 # shorter
    img.write_bytes(b"x" * len(original))
    assert _restore(out, tmp_path) == 1                 # same size, other bytes
    img.unlink()
    assert _restore(out, tmp_path) == 1                 # gone
    img.write_bytes(original)
    assert _restore(out, tmp_path) == 0                 # put back: passes again


def test_restore_test_fails_on_a_missing_or_changed_broker_file_and_on_an_unlisted_file(store, tmp_path):
    out = _made(store, tmp_path)
    mdb = out / "broker" / "mosquitto.db"
    keep = mdb.read_bytes()
    mdb.unlink()
    assert _restore(out, tmp_path) == 1
    mdb.write_bytes(b"X" * len(keep))
    assert _restore(out, tmp_path) == 1
    mdb.write_bytes(keep)
    (out / "files" / "stray.txt").write_text("not in the manifest")
    assert _restore(out, tmp_path) == 1


def test_restore_test_fails_when_the_database_copy_is_changed_but_still_valid(store, tmp_path):
    out = _made(store, tmp_path)
    db = out / "db" / "docstore.db"
    con = sqlite3.connect(db)
    con.execute("INSERT INTO docs(body) VALUES ('sneaked in')")
    con.commit()
    con.close()
    assert cb.integrity(db) == "ok"
    assert _restore(out, tmp_path) == 1


def test_restore_test_refuses_a_manifest_without_hashes(store, tmp_path):
    out = _made(store, tmp_path)
    (out / "MANIFEST").write_text("db/docstore.db  1 bytes  integrity_check ok\nfiles/  1 files\n")
    assert _restore(out, tmp_path) == 1


# --- backup does not leave data out ------------------------------------------------------------------------------
@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_backup_fails_on_a_folder_it_cannot_read(store, tmp_path):
    s, _con = store
    (s / "assets" / "images" / "sub").mkdir()
    (s / "assets" / "images" / "sub" / "b.png").write_bytes(b"b")
    (s / "assets" / "images" / "sub").chmod(0)
    dest = tmp_path / "dest"
    dest.mkdir()
    try:
        assert cb.main(["backup", "--store", str(s), "--dest", str(dest)]) == 1
    finally:
        (s / "assets" / "images" / "sub").chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_backup_fails_on_an_unreadable_broker_folder(store, tmp_path):
    s, _con = store
    b = tmp_path / "broker"
    b.mkdir()
    (b / "mosquitto.db").write_bytes(b"x")
    b.chmod(0)
    dest = tmp_path / "dest"
    dest.mkdir()
    try:
        assert cb.main(["backup", "--store", str(s), "--dest", str(dest), "--broker-data", str(b)]) == 1
    finally:
        b.chmod(0o755)


def test_symlinks_are_followed_not_dropped(store, tmp_path):
    s, _con = store
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "pic.png").write_bytes(b"linked-image")
    (s / "assets" / "linked").symlink_to(real, target_is_directory=True)
    (s / "assets" / "one.png").symlink_to(real / "pic.png")
    dest = tmp_path / "dest"
    dest.mkdir()
    out = cb.backup(s, dest)
    assert (out / "files" / "assets" / "linked" / "pic.png").read_bytes() == b"linked-image"
    assert (out / "files" / "assets" / "one.png").read_bytes() == b"linked-image"
    assert "assets/linked/pic.png" in (out / "MANIFEST").read_text()
    assert _restore(out, tmp_path) == 0


def test_a_broken_symlink_or_a_symlink_loop_fails_the_backup(store, tmp_path):
    s, _con = store
    dest = tmp_path / "dest"
    dest.mkdir()
    (s / "assets" / "gone.png").symlink_to(tmp_path / "does-not-exist")
    assert cb.main(["backup", "--store", str(s), "--dest", str(dest)]) == 1
    (s / "assets" / "gone.png").unlink()
    (s / "assets" / "loop").symlink_to(s / "assets")
    assert cb.main(["backup", "--store", str(s), "--dest", str(dest)]) == 1


# --- paths with # and ? ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("folder", ["a#b", "c?d", "e f%20g", "h#i?j"])
def test_a_hash_or_question_mark_in_the_path_still_backs_up_the_real_database(tmp_path, folder):
    s = tmp_path / folder / "store"
    s.mkdir(parents=True)
    con = sqlite3.connect(s / "docstore.db")
    con.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO docs(id) VALUES (?)", [(i,) for i in range(5)])
    con.commit()
    con.close()
    dest = tmp_path / "dest"
    dest.mkdir()
    before = sorted(p.name for p in tmp_path.iterdir() if p.name != "dest")
    out = cb.backup(s, dest)
    assert cb.table_counts(out / "db" / "docstore.db") == {"docs": 5}
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "dest") == before   # no stray file
    assert cb.integrity(s / "docstore.db") == "ok"
    assert cb.table_counts(s / "docstore.db") == {"docs": 5}
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "sc"), "--store", str(s)]) == 0


# --- README commands and restore steps ---------------------------------------------------------------------------
def test_the_readme_commands_work_from_one_folder():
    readme = (SERVICE / "README.md").read_text()
    blocks = re.findall(r"```\n(.*?)```", readme, re.S)
    uses = [b for b in blocks if "composeserver_backup.py" in b]
    assert len(uses) >= 2
    for b in uses:
        assert "services/composeserver/composeserver_backup.py" not in b or "--store ./store" not in b, b
        assert "--store ./store" in b and "python3 composeserver_backup.py" in b
    assert "cd services/composeserver" in readme


def test_the_readme_restore_steps_give_ownership_and_the_broker():
    restore = (SERVICE / "README.md").read_text().split("To restore for real", 1)[1]
    assert "chown -R 1000:1000" in restore
    assert "broker/" in restore and "mosquitto" in restore.lower()
    assert "stop" in restore.lower()


# --- the P3 items ------------------------------------------------------------------------------------------------
def test_env_example_names_only_the_port_that_is_published():
    line = next(l for l in (SERVICE / ".env.example").read_text().splitlines() if l.startswith("# 0.0.0.0"))
    assert "8423" not in line and "8420" in line


def test_backed_up_files_are_readable_by_their_owner_only(store, tmp_path):
    s, _con = store
    (s / "assets" / "images" / "a.png").chmod(0o644)
    b = tmp_path / "broker"
    b.mkdir()
    (b / "mosquitto.db").write_bytes(b"x")
    (b / "mosquitto.db").chmod(0o644)
    dest = tmp_path / "dest"
    dest.mkdir()
    out = cb.backup(s, dest, b)
    for p in out.rglob("*"):
        assert stat.S_IMODE(p.stat().st_mode) in (0o600, 0o700), (p, oct(p.stat().st_mode))


def test_the_commands_in_comments_load_the_override_file():
    for name in ("Dockerfile", "docker-compose.yml", "README.md"):
        text = (SERVICE / name).read_text()
        assert "docker compose -f" not in text, name     # -f turns off the automatic docker-compose.override.yml
    assert "docker compose up -d --build" in (SERVICE / "docker-compose.yml").read_text()


def test_the_example_manifest_says_what_http_host_does_outside_docker():
    m = json.loads((SERVICE / "tenant.example.json").read_text())
    comment = m["_comment"].lower()
    assert "0.0.0.0" in comment and "every address" in comment and "outside" in comment


def test_db_only_with_broker_data_says_the_broker_data_is_left_out(store, tmp_path, capsys):
    s, _con = store
    b = tmp_path / "broker"
    b.mkdir()
    (b / "mosquitto.db").write_bytes(b"x")
    dest = tmp_path / "dest"
    dest.mkdir()
    assert cb.main(["backup", "--store", str(s), "--dest", str(dest), "--db-only", "--broker-data", str(b)]) == 0
    assert "broker" in capsys.readouterr().err.lower()


# ---------------------------------------------------------------------------------------------------------------
# Restore-test, links, folders that cannot be read, manifest checks: each test below pins one behaviour.
# ---------------------------------------------------------------------------------------------------------------
_TREE_FILES = ("services/composeserver", "tests/test_composeserver_backup.py", "python/README.md")


def _tracked_texts():
    for rel in _TREE_FILES:
        p = REPO / rel
        for f in ([p] if p.is_file() else sorted(q for q in p.rglob("*") if q.is_file() and "__pycache__" not in q.parts)):
            if f.name in ("tenant.json", ".env") or "store" in f.relative_to(REPO).parts[2:3]:
                continue
            try:
                yield f, f.read_text()
            except UnicodeDecodeError:
                continue


def test_no_literal_docker_bridge_or_other_private_172_address_remains():
    # The pattern is written in pieces so that this file does not hold the thing it forbids.
    rx = re.compile(r"\b172\.(?:1[6-9]|2[0-9]|3[01])\.\d{1,3}\.\d{1,3}\b")
    hits = [f"{f.relative_to(REPO)}: {m.group(0)}" for f, text in _tracked_texts() for m in rx.finditer(text)]
    assert not hits, hits


def test_the_readme_says_how_to_find_the_bridge_address_and_how_to_start_the_broker_after_docker():
    readme = (SERVICE / "README.md").read_text()
    assert "ip -4 addr show docker0" in readme
    assert "<docker-bridge-address>" in readme
    broker = readme.split("## The broker", 1)[1].split("## Logs", 1)[0]
    assert "After=docker.service" in broker
    assert "systemctl edit mosquitto" in broker
    assert re.search(r"(?i)does not exist|not there|no such address", broker)
    assert re.search(r"(?i)the .{0,30}127\.0\.0\.1.{0,30}listener.{0,40}(too|also)|localhost listener too", broker)
    assert "Docker Desktop" in broker


def _not_a_local_address() -> str:
    """An address of a documentation range that this computer does not have (a bind to it fails)."""
    for last in (10, 11, 12):
        addr = ".".join(("192", "0", "2", str(last)))
        with socket.socket() as s:
            try:
                s.bind((addr, 0))
            except OSError:
                return addr
    pytest.skip("this computer has every candidate address")


def _start_mosquitto(cfg):
    return subprocess.Popen(["mosquitto", "-c", str(cfg)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _answers(port: int, tries: int = 30) -> bool:
    for _ in range(tries):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


@pytest.mark.skipif(not (shutil.which("mosquitto") and shutil.which("mosquitto_pub")), reason="Mosquitto is not installed here")
def test_a_listener_on_an_address_that_does_not_exist_yet_stops_the_whole_broker(tmp_path):
    """The failure the README warns about, and the setup that avoids it, run with a throw-away broker on loopback."""
    gone = _not_a_local_address()
    port = _free_port()
    bad = tmp_path / "bad.conf"
    bad.write_text(f"listener {port} 127.0.0.1\nlistener {port} {gone}\nallow_anonymous true\n")
    proc = _start_mosquitto(bad)
    try:
        out, _ = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=10)
        pytest.fail("the broker kept running with a listener on an address that does not exist")
    assert proc.returncode != 0
    assert not _answers(port, 5), "the localhost listener answered although the broker should have stopped"
    assert re.search(r"(?i)assign requested address|cannot assign|can't assign", out), out
    # the same configuration without the missing address starts and answers
    good = tmp_path / "good.conf"
    good.write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
    proc = _start_mosquitto(good)
    try:
        assert _answers(port)
        assert _mosquitto_pub(port) == 0
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# --- the backup never writes into the live store ------------------------------------------------------------------
def _listing(root: Path) -> list:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _quiet_store(tmp_path):
    """A store whose database is in WAL mode but closed cleanly: only docstore.db, no -wal, no -shm."""
    s = tmp_path / "quiet"
    s.mkdir()
    con = sqlite3.connect(s / "docstore.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, body TEXT)")
    con.executemany("INSERT INTO docs(body) VALUES (?)", [("x",)] * 5)
    con.commit()
    con.close()
    assert _listing(s) == ["docstore.db"], _listing(s)
    return s


def _rollback_store(tmp_path, mode="DELETE"):
    """A store whose database is a rollback-journal database, closed cleanly."""
    s = tmp_path / f"rb-{mode.lower()}"
    s.mkdir()
    con = sqlite3.connect(s / "docstore.db")
    con.execute(f"PRAGMA journal_mode={mode}")
    con.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, body TEXT)")
    con.executemany("INSERT INTO docs(body) VALUES (?)", [("x",)] * 5)
    con.commit()
    con.close()
    return s


def _bytes_of(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_backup_of_a_quiet_wal_store_may_create_wal_and_shm_but_never_changes_the_database_file(tmp_path):
    # What SQLite really does (checked here): a WAL database closed cleanly has no side file; reading it read-only
    # makes an empty -wal and a 32 KB -shm. The README and the docstring say so; the database file is not changed.
    s = _quiet_store(tmp_path)
    d = tmp_path / "dest"
    d.mkdir()
    before = (s / "docstore.db").read_bytes()
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    assert (s / "docstore.db").read_bytes() == before
    assert set(_listing(s)) <= {"docstore.db", "docstore.db-wal", "docstore.db-shm"}
    if (s / "docstore.db-wal").exists():
        assert (s / "docstore.db-wal").stat().st_size == 0
    out = next(d.iterdir())
    assert cb.table_counts(out / "db" / "docstore.db") == {"docs": 5}


@pytest.mark.parametrize("mode", ["DELETE", "TRUNCATE", "PERSIST"])
def test_backup_of_a_rollback_journal_store_creates_and_changes_nothing(tmp_path, mode):
    s = _rollback_store(tmp_path, mode)
    d = tmp_path / "dest"
    d.mkdir()
    listing, content = _listing(s), _bytes_of(s)
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    assert (_listing(s), _bytes_of(s)) == (listing, content)
    assert cb.table_counts(next(d.iterdir()) / "db" / "docstore.db") == {"docs": 5}


def test_backup_of_a_wal_store_in_use_creates_no_file_and_leaves_database_and_wal_unchanged(store, tmp_path):
    s, _con = store
    d = tmp_path / "dest"
    d.mkdir()
    listing, content = _listing(s), _bytes_of(s)
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    assert _listing(s) == listing
    after = _bytes_of(s)
    for name in content:
        if not name.endswith("-shm"):          # SQLite updates the bytes of the -shm of a database in use
            assert after[name] == content[name], name


def test_restore_test_of_a_quiet_wal_store_leaves_the_database_file_unchanged(tmp_path):
    s = _quiet_store(tmp_path)
    d = tmp_path / "dest"
    d.mkdir()
    out = cb.backup(s, d)
    before = (s / "docstore.db").read_bytes()
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "sc"), "--store", str(s)]) == 0
    assert (s / "docstore.db").read_bytes() == before
    assert set(_listing(s)) <= {"docstore.db", "docstore.db-wal", "docstore.db-shm"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into any folder")
def test_a_wal_database_at_rest_in_a_folder_without_write_rights_stops_with_sqlites_message(tmp_path, capsys):
    s = _quiet_store(tmp_path)
    d = tmp_path / "dest"
    d.mkdir()
    s.chmod(0o555)
    try:
        before = (_listing(s), _bytes_of(s))
        assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 1
        assert (_listing(s), _bytes_of(s)) == before
    finally:
        s.chmod(0o755)
    err = capsys.readouterr().err
    assert "attempt to write a readonly database" in err and "docstore.db" in err
    assert "write rights on the folder" in err and str(s) in err and "owns the store" in err   # the advice that fits
    assert "try again" not in err and "Stop the program" not in err and "PRAGMA" not in err   # none that cannot work
    assert list(d.iterdir()) == []                      # the folder this run made is gone


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into any folder")
def test_a_rollback_journal_store_in_a_folder_without_write_rights_is_backed_up_whole(tmp_path):
    s = _rollback_store(tmp_path)
    d = tmp_path / "dest"
    d.mkdir()
    s.chmod(0o555)
    try:
        before = _listing(s)
        assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
        assert _listing(s) == before
        assert cb.table_counts(next(d.iterdir()) / "db" / "docstore.db") == {"docs": 5}
    finally:
        s.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into any folder")
def test_a_live_wal_store_in_a_folder_without_write_rights_is_backed_up_or_stopped_plainly(store, tmp_path, capsys):
    s, _con = store
    d = tmp_path / "dest"
    d.mkdir()
    s.chmod(0o555)
    try:
        before = _listing(s)
        rc = cb.main(["backup", "--store", str(s), "--dest", str(d)])
        assert _listing(s) == before
        err = capsys.readouterr().err
        if rc == 0:
            out = next(d.iterdir())
            assert cb.table_counts(out / "db" / "docstore.db") == {"docs": 7, "tags": 0}
        else:
            assert rc == 1 and err.startswith("FAILED: ") and "Traceback" not in err
    finally:
        s.chmod(0o755)


def test_a_wal_without_a_shm_is_no_longer_refused(tmp_path):
    s = _quiet_store(tmp_path)
    (s / "docstore.db-wal").write_bytes(b"")
    d = tmp_path / "dest"
    d.mkdir()
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    out = next(d.iterdir())
    assert cb.table_counts(out / "db" / "docstore.db") == {"docs": 5}
    assert not any(f.name.endswith(("-wal", "-shm")) for f in out.rglob("*"))     # the -wal is not copied as a file


def test_backup_refuses_to_run_as_root_without_allow_root(tmp_path, monkeypatch, capsys):
    s = _rollback_store(tmp_path)
    d = tmp_path / "dest"
    d.mkdir()
    monkeypatch.setattr(cb.os, "geteuid", lambda: 0)
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 2
    assert "--allow-root" in capsys.readouterr().err
    assert list(d.iterdir()) == []
    assert cb.main(["backup", "--store", str(s), "--dest", str(d), "--allow-root"]) == 0
    assert _listing(s) == ["docstore.db"]


def test_the_readme_says_to_run_the_backup_as_the_stores_owner():
    readme = (SERVICE / "README.md").read_text()
    assert "--allow-root" in readme
    assert re.search(r"(?i)as the (?:user who owns|owner of) the store", readme)
    assert "sudo -u" in readme


# --- restore-test and backup, the small ones ---------------------------------------------------------------------
def test_restore_test_refuses_a_manifest_path_that_leaves_the_backup(store, tmp_path):
    import hashlib
    out = _made(store, tmp_path)
    base = (out / "MANIFEST").read_text().splitlines()
    # keep the count of databases right, so only the path can make the restore test fail
    base = [("# databases: 2" if l.startswith("# databases:") else l) for l in base]
    (out / "db" / "a").mkdir()
    (out / "evil.db").write_bytes(b"")                 # what "../evil.db" and "a/../../evil.db" reach, with the right hash
    outside = tmp_path / "abs-evil.db"
    outside.write_bytes(b"")
    sha = hashlib.sha256(b"").hexdigest()
    for n, rel in enumerate(("../evil.db", "a/../../evil.db", str(outside))):
        (out / "MANIFEST").write_text("\n".join(base + ["\t".join(("db", sha, "0", json.dumps(rel)))]) + "\n")
        sc = tmp_path / f"sc-{n}"
        assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(sc)]) == 1, rel
    assert not (tmp_path / "evil.db").exists()
    assert not [p for p in tmp_path.glob("sc-*/**/*evil*")]


def test_a_failed_backup_removes_the_folder_it_made_and_says_so(store, tmp_path, capsys, monkeypatch):
    s, _con = store
    d = tmp_path / "dest"
    d.mkdir()
    def boom(src, dst):
        raise OSError(13, "Permission denied", str(src))
    monkeypatch.setattr(cb, "_put", boom)
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 1
    err = capsys.readouterr().err
    assert list(d.iterdir()) == []
    assert "was removed" in err and "Nothing was written" not in err


def test_a_backup_that_lost_its_database_entries_fails_restore_test(store, tmp_path):
    out = _made(store, tmp_path)
    shutil.rmtree(out / "db")
    lines = [l for l in (out / "MANIFEST").read_text().splitlines() if not l.startswith("db\t")]
    (out / "MANIFEST").write_text("\n".join(lines) + "\n")
    assert _restore(out, tmp_path) == 1


def test_a_store_that_really_has_no_database_still_passes_restore_test(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    (s / "f").write_text("1")
    d = tmp_path / "d"
    d.mkdir()
    out = cb.backup(s, d)
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "sc")]) == 0


def test_the_readme_has_no_repeated_sentence_and_no_run_together_paragraph():
    readme = (SERVICE / "README.md").read_text()
    assert "remove old ones yourself" not in readme or "Old ones are yours to remove" not in readme
    assert "Nothing is put back. To restore for real" not in readme
    assert "Old ones are yours to remove: remove" not in readme


# --- SQLite's online backup, a concurrent writer, headers, errors --------------------------------------
_WRITER = r"""
import os, sqlite3, sys, time
db, log, mode, hold, deadline, pace, timeout, parent = sys.argv[1:9]
deadline = time.monotonic() + float(deadline)       # its own end: a writer never runs on for ever
parent, pace, timeout = int(parent), float(pace), float(timeout)
fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
def connect():
    c = sqlite3.connect(db, timeout=timeout, isolation_level=None)
    c.execute("PRAGMA journal_mode=" + mode)
    if mode == "WAL":
        c.execute("PRAGMA wal_autocheckpoint=10")      # the log is folded into the database file all the time
    return c
held = connect() if hold == "1" else None
while time.monotonic() < deadline and os.getppid() == parent:   # ... and it ends when the test process is gone
    t0 = time.monotonic()
    try:
        c = held or connect()
        c.execute("BEGIN IMMEDIATE")
        c.execute("UPDATE t SET v = v + 1 WHERE id IN (1, (SELECT MAX(id) FROM t))")   # first and last row, one transaction
        c.execute("COMMIT")
        os.write(fd, b"%d\n" % time.monotonic_ns())                                    # after the commit returned
        if held is None:
            c.close()
    except sqlite3.Error as exc:
        os.write(fd, b"E:%s\n" % str(exc).replace(" ", "_").encode())                  # a writer's error, in the log
    if pace:
        time.sleep(max(0.0, pace - (time.monotonic() - t0)))
"""
RACE_ROWS = 30000
RACE_RUNS = 25           # copies that count: the writer committed inside the window of the copy
WRITER_SECONDS = 300     # the writer ends itself after this long, whatever the test does
CONTROL_TRIES = 400      # the negative control tries this often, then fails with a text


@dataclass
class Writer:
    """How the test writer (a process of its own) is started: the database, the log it commits into, the journal mode,
    whether it keeps one connection open, the pause between commits, its busy timeout and its own deadline."""
    db: Path
    log: Path
    mode: str
    hold: bool
    pace: float = 0.0
    timeout: float = 60
    seconds: float = WRITER_SECONDS


def _start_writer(w: Writer):
    return subprocess.Popen([sys.executable, "-I", "-c", _WRITER, str(w.db), str(w.log), w.mode, "1" if w.hold else "0",
                             str(w.seconds), str(w.pace), str(w.timeout), str(os.getpid())])


def _stop_writer(proc):
    """Stop the writer this test started, by its pid; kill it if it does not end (never wait for it without a limit)."""
    proc.terminate()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=30)


def _wait_for_writer(log: Path, proc, commits: int = 20, seconds: float = 60) -> None:
    end = time.monotonic() + seconds
    while len(_commit_times(log)) < commits:
        assert proc.poll() is None, f"the writer ended with {proc.returncode}"
        assert time.monotonic() < end, f"the writer made {len(_commit_times(log))} commits in {seconds} s"
        time.sleep(0.05)


def _writer_errors(log: Path) -> list:
    return [x for x in log.read_text().split() if x.startswith("E:")] if log.exists() else []


def _race_store(tmp_path, mode):
    s = tmp_path / "racestore"
    s.mkdir()
    con = sqlite3.connect(s / "race.db")
    con.execute("PRAGMA journal_mode=" + mode)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, pad TEXT)")
    con.executemany("INSERT INTO t(v, pad) VALUES (0, ?)", [("p" * 100,)] * RACE_ROWS)
    con.commit()
    con.close()
    return s


def _commit_times(log: Path) -> list:
    return [int(x) for x in log.read_text().split() if x.isdigit()] if log.exists() else []


def _immutable_copy(src: Path, dst: Path) -> None:
    """The wrong open, kept as a negative control: read-only AND immutable. It reads the file as it is on disk and takes no lock."""
    s = sqlite3.connect(src.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


@dataclass
class Race:
    """What `_race` does: the journal mode of the store, whether the writer keeps one connection open, the copier (default:
    the script's online_copy), how many counted copies to make, or (want_torn_ok) how many torn copies that pass
    integrity_check to look for, the most copies to try, and the writer's pause between commits."""
    mode: str
    hold: bool
    copier: object = None
    want_counted: int = RACE_RUNS
    want_torn_ok: "int | None" = None
    max_runs: int = CONTROL_TRIES
    pace: float = 0.0


def _race(tmp_path, r: Race):
    """Run the copier again and again beside a writer in its OWN process. A copy is
    `counted` only when the writer's commit log has a commit stamped inside the time the copy ran. With `want_torn_ok`
    it goes on until that many torn copies that still PASS integrity_check were seen (or `max_runs` tries are used up).
    Returns (counted, torn, uncounted, torn_but_integrity_ok)."""
    s = _race_store(tmp_path, r.mode)
    log = tmp_path / "commits.log"
    proc = _start_writer(Writer(s / "race.db", log, r.mode, r.hold, pace=r.pace))
    counted = torn = uncounted = torn_ok = 0
    try:
        _wait_for_writer(log, proc)
        copy = r.copier or cb.online_copy
        for n in range(r.max_runs):
            dst = tmp_path / f"copy-{n}.db"
            t0 = time.monotonic_ns()
            copy(s / "race.db", dst)
            t1 = time.monotonic_ns()
            inside = sum(1 for t in _commit_times(log) if t0 < t < t1)
            con = sqlite3.connect(dst.resolve().as_uri() + "?mode=ro", uri=True)
            first, last = (con.execute("SELECT v FROM t WHERE id=?", (i,)).fetchone()[0] for i in (1, RACE_ROWS))
            integrity_ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            con.close()
            consistent = first == last
            if inside == 0:
                uncounted += 1
                torn += not consistent
                continue
            counted += 1
            if not consistent:
                torn += 1
                torn_ok += integrity_ok
            if r.want_torn_ok is None and counted >= r.want_counted:
                break
            if r.want_torn_ok is not None and torn_ok >= r.want_torn_ok:
                break
    finally:
        _stop_writer(proc)
    return counted, torn, uncounted, torn_ok


_STEPPED_RESULTS: list = []


def _stepped(src: Path, dst: Path) -> None:
    """The copy of a rollback-journal database in 9 steps, so that a copy beside a fast writer restarts."""
    _STEPPED_RESULTS.append(cb.online_copy(src, dst, step_pages=100, step_sleep=0.002, max_restarts=1))


_MODES = [("WAL", False), ("WAL", True), ("DELETE", True)]
_IDS = ["wal-opened-for-each-write", "wal-held-open", "rollback-journal-held-open"]


@pytest.mark.parametrize("mode, hold", _MODES, ids=_IDS)
def test_a_copy_made_while_another_process_commits_is_always_consistent(tmp_path, mode, hold):
    counted, torn, uncounted, _ok = _race(tmp_path, Race(mode, hold))
    assert counted >= RACE_RUNS, f"only {counted} copies had a commit inside them ({uncounted} had none)"
    assert torn == 0, f"{torn} torn copies in {counted + uncounted}"


def test_a_stepped_copy_that_restarts_beside_a_constant_writer_is_always_consistent(tmp_path):
    """The rollback-journal copy in 9 steps, with a bound of 1 restart: beside a writer in its own process that commits
    (every 10 ms) it restarts, gives up and makes a last pass that keeps its read lock; every copy is one state."""
    _STEPPED_RESULTS.clear()
    counted, torn, uncounted, _ok = _race(tmp_path, Race("DELETE", True, copier=_stepped, want_counted=10, pace=0.01))
    modes = {r["mode"] for r in _STEPPED_RESULTS}
    assert "held after restarts" in modes, modes              # the bound was reached and the last pass kept its read lock
    assert counted >= 10, f"only {counted} copies had a commit inside them ({uncounted} had none)"
    assert torn == 0, f"{torn} torn copies in {counted + uncounted}"


def _torn_copy_that_passes_integrity_check(tmp_path, mode, hold, copier=_immutable_copy, tries=CONTROL_TRIES):
    """The negative control: go on, up to `tries` copies, until one is torn AND still passes integrity_check. A torn
    copy that fails the check is one of the kinds of torn copy; it is not a failure of this control to meet one first."""
    counted, torn, uncounted, torn_ok = _race(tmp_path, Race(mode, hold, copier=copier, want_torn_ok=1, max_runs=tries))
    assert torn_ok >= 1, (f"negative control: no torn copy that passed integrity_check in {tries} tries "
                          f"({counted + uncounted} copies made, {torn} torn): this control proves nothing")


@pytest.mark.parametrize("mode, hold", _MODES, ids=_IDS)
def test_negative_control_the_old_immutable_open_gives_a_torn_copy(tmp_path, mode, hold):
    _torn_copy_that_passes_integrity_check(tmp_path, mode, hold)


def test_the_negative_control_fails_with_a_clear_text_when_its_tries_are_used_up(tmp_path):
    with pytest.raises(AssertionError, match=r"no torn copy that passed integrity_check in 3 tries"):
        _torn_copy_that_passes_integrity_check(tmp_path, "WAL", False, copier=cb.online_copy, tries=3)


def test_the_whole_backup_command_is_consistent_beside_a_writer(tmp_path):
    s = _race_store(tmp_path, "WAL")
    log = tmp_path / "commits.log"
    d = tmp_path / "dest"
    d.mkdir()
    proc = _start_writer(Writer(s / "race.db", log, "WAL", False))
    try:
        _wait_for_writer(log, proc)
        for _ in range(5):
            assert cb.main(["backup", "--store", str(s), "--dest", str(d), "--db-only"]) == 0
    finally:
        _stop_writer(proc)
    for out in d.iterdir():
        con = sqlite3.connect(_uri_ro(out / "db" / "race.db"), uri=True)
        assert con.execute("SELECT v FROM t WHERE id=1").fetchone() == con.execute("SELECT v FROM t WHERE id=?", (RACE_ROWS,)).fetchone()
        con.close()
        assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / ("sc-" + out.name))]) == 0


# --- the test writer ends by itself ---------------------------------------------------------------------------------
def test_the_test_writer_ends_at_its_own_deadline(tmp_path):
    s = _race_store(tmp_path, "DELETE")
    proc = _start_writer(Writer(s / "race.db", tmp_path / "w.log", "DELETE", False, seconds=1))
    assert proc.wait(timeout=30) == 0                                 # nobody stopped it


def test_a_killed_test_process_leaves_no_writer_running(tmp_path):
    """The process that started the writer is killed (as a killed pytest is): the writer ends within seconds."""
    s = _race_store(tmp_path, "DELETE")
    log = tmp_path / "w.log"
    code = ("import os, signal, subprocess, sys, time\n"
            f"w = subprocess.Popen([sys.executable, '-I', '-c', {_WRITER!r}, {str(s / 'race.db')!r}, {str(log)!r},\n"
            f"                      'DELETE', '0', '300', '0', '60', str(os.getpid())])\n"
            f"end = time.monotonic() + 60\n"
            f"while not os.path.exists({str(log)!r}) or not open({str(log)!r}).read().strip():\n"
            "    assert time.monotonic() < end; time.sleep(0.05)\n"
            "print(w.pid, flush=True)\n"
            "os.kill(os.getpid(), signal.SIGKILL)\n")
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=90)
    assert out.returncode == -9, out.stderr
    pid = int(out.stdout.split()[0])
    end = time.monotonic() + 30
    try:
        while time.monotonic() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return                                                # the writer is gone
            time.sleep(0.1)
        pytest.fail(f"the writer (pid {pid}) is still running 30 s after its parent was killed")
    finally:
        try:
            os.kill(pid, 15)                                          # only the pid this test started
        except ProcessLookupError:
            pass


def _uri_ro(p: Path) -> str:
    return p.resolve().as_uri() + "?mode=ro"


@pytest.mark.parametrize("kind", ["wal-in-use", "wal-at-rest", "rollback-at-rest"])
def test_no_database_is_opened_immutable_by_backup_or_restore_test(request, tmp_path, monkeypatch, kind):
    if kind == "wal-in-use":
        s, _con = request.getfixturevalue("store")
    else:
        s = _quiet_store(tmp_path) if kind == "wal-at-rest" else _rollback_store(tmp_path)
    seen = []
    real = sqlite3.connect
    def spy(target, *a, **k):
        seen.append(str(target))
        return real(target, *a, **k)
    monkeypatch.setattr(cb.sqlite3, "connect", spy)
    d = tmp_path / "dest"
    d.mkdir()
    out = cb.backup(s, d)
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "sc"), "--store", str(s)]) == 0
    uris = [t for t in seen if t.startswith("file:")]
    assert uris and all("immutable" not in t and "mode=ro" in t for t in uris), uris
    assert any("docstore.db?" in t and str(s.name) in t for t in uris)       # the live database was opened this way


# --- a database is found by its header ----------------------------------------------------------------------------
def test_a_database_with_another_name_is_backed_up_as_a_database_and_its_side_files_are_not_copied(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    con = sqlite3.connect(s / "y.sqlite3")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE t (id INTEGER)")
    con.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(9)])
    con.commit()
    assert (s / "y.sqlite3-wal").stat().st_size > 0 and (s / "y.sqlite3-shm").exists()
    d = tmp_path / "d"
    d.mkdir()
    try:
        out = cb.backup(s, d)
    finally:
        con.close()
    assert cb.table_counts(out / "db" / "y.sqlite3") == {"t": 9}
    assert not (out / "files").exists() or not list((out / "files").rglob("*"))
    assert "# databases: 1" in (out / "MANIFEST").read_text().splitlines()
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "sc")]) == 0


@pytest.mark.parametrize("mode", ["TRUNCATE", "PERSIST"])
def test_a_journal_file_beside_a_database_is_not_refused_and_not_copied(tmp_path, mode):
    s = _rollback_store(tmp_path, mode)
    assert (s / "docstore.db-journal").exists()
    d = tmp_path / "d"
    d.mkdir()
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    out = next(d.iterdir())
    assert cb.table_counts(out / "db" / "docstore.db") == {"docs": 5}
    assert not any(f.name.endswith("-journal") for f in out.rglob("*"))


def test_a_db_file_without_the_header_is_an_ordinary_file_and_so_is_an_empty_one(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    (s / "notes.db").write_bytes(b"this is text, not a database")
    (s / "empty.db").write_bytes(b"")
    (s / "notes.db-wal").write_bytes(b"also text")          # beside a file that is not a database: ordinary too
    d = tmp_path / "d"
    d.mkdir()
    out = cb.backup(s, d)
    assert (out / "files" / "notes.db").read_bytes() == b"this is text, not a database"
    assert (out / "files" / "empty.db").read_bytes() == b""
    assert (out / "files" / "notes.db-wal").read_bytes() == b"also text"
    assert not (out / "db").exists() or not list((out / "db").rglob("*"))
    assert "# databases: 0" in (out / "MANIFEST").read_text().splitlines()
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "sc")]) == 0


def test_a_text_file_called_db_beside_a_real_database_does_not_fail_the_backup(store, tmp_path):
    s, _con = store
    (s / "assets" / "notes.db").write_text("hello")
    d = tmp_path / "d"
    d.mkdir()
    out = cb.backup(s, d)
    assert (out / "files" / "assets" / "notes.db").read_text() == "hello"
    assert cb.table_counts(out / "db" / "docstore.db") == {"docs": 7, "tags": 0}


# --- SQLite refuses a database ------------------------------------------------------------------------------------
def _hot_journal_store(tmp_path):
    """A store whose database has a hot -journal: a process that wrote in the middle of a transaction was killed."""
    s = tmp_path / "hot"
    s.mkdir()
    con = sqlite3.connect(s / "docstore.db")
    con.execute("CREATE TABLE t (i, pad)")
    con.executemany("INSERT INTO t VALUES (1, ?)", [("x" * 200,)] * 2000)
    con.commit()
    con.close()
    code = ("import sqlite3, os\n"
            f"c = sqlite3.connect({str(s / 'docstore.db')!r}, isolation_level=None)\n"
            "c.execute('PRAGMA cache_size=2'); c.execute('BEGIN'); c.execute(\"UPDATE t SET i=2, pad=pad||'y'\")\n"
            "os._exit(0)\n")
    subprocess.run([sys.executable, "-I", "-c", code], check=True)
    assert (s / "docstore.db-journal").stat().st_size > 4096
    return s


def test_a_hot_journal_gives_sqlites_message_names_the_file_and_leaves_no_folder(tmp_path, capsys):
    s = _hot_journal_store(tmp_path)
    d = tmp_path / "d"
    d.mkdir()
    before = (_listing(s), _bytes_of(s))
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 1
    err = capsys.readouterr().err
    assert "docstore.db" in err and "SQLite says" in err and "readonly database" in err
    assert "docstore.db-journal" in err and "hot journal" in err and 'sqlite3 ' in err and '"PRAGMA integrity_check"' in err
    assert str(s / "docstore.db") in err                    # the command names the file
    assert "try again" not in err and "Stop the program" not in err and "write rights on the folder" not in err
    assert "Nothing was written" not in err and "partial backup left" not in err
    assert list(d.iterdir()) == [] and (_listing(s), _bytes_of(s)) == before
    # the remedy the README gives: open it once with a program that may write; then the backup works
    con = sqlite3.connect(s / "docstore.db")
    assert con.execute("SELECT COUNT(*), SUM(i) FROM t").fetchone() == (2000, 2000)       # rolled back, not half done
    con.close()
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0


def test_a_database_that_is_locked_gives_sqlites_message_and_leaves_no_folder(tmp_path, capsys, monkeypatch):
    rb = _rollback_store(tmp_path)
    holder = sqlite3.connect(rb / "docstore.db", isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(cb, "BUSY_WAIT_SECONDS", 0.3)
    d = tmp_path / "d"
    d.mkdir()
    try:
        t0 = time.monotonic()
        assert cb.main(["backup", "--store", str(rb), "--dest", str(d)]) == 1
        assert time.monotonic() - t0 < 20
    finally:
        holder.close()
    err = capsys.readouterr().err
    assert "database is locked" in err and "docstore.db" in err
    assert "stop the program that writes this database, or try again later" in err
    assert "write rights" not in err and "PRAGMA" not in err
    assert list(d.iterdir()) == []


def test_a_file_that_has_the_header_but_is_not_a_database_is_named_and_stops_the_backup(tmp_path, capsys):
    s = tmp_path / "s"
    s.mkdir()
    (s / "bad.db").write_bytes(cb.SQLITE_HEADER + b"\x00" * 5000)
    d = tmp_path / "d"
    d.mkdir()
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 1
    err = capsys.readouterr().err
    assert "bad.db" in err and "SQLite says" in err and "file is not a database" in err and "Traceback" not in err
    assert "try again" not in err and "write rights" not in err and "PRAGMA" not in err and "Stop the program" not in err
    assert list(d.iterdir()) == []                          # an error it cannot place: SQLite's text, no invented advice


def test_a_failed_backup_removes_only_the_folder_it_made(tmp_path, capsys, monkeypatch):
    s = tmp_path / "s"
    s.mkdir()
    (s / "bad.db").write_bytes(cb.SQLITE_HEADER + b"\x00" * 5000)
    d = tmp_path / "d"
    d.mkdir()
    monkeypatch.setattr(cb, "_stamp", lambda: "20260101T000000Z")
    older = d / "composeserver-20260101T000000Z"          # an earlier backup with the very same name
    older.mkdir()
    (older / "MANIFEST").write_text("keep me")
    other = d / "other-folder"
    other.mkdir()
    (other / "f").write_text("keep me too")
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 1
    assert sorted(p.name for p in d.iterdir()) == ["composeserver-20260101T000000Z", "other-folder"]
    assert (older / "MANIFEST").read_text() == "keep me" and (other / "f").read_text() == "keep me too"
    assert "-2" in capsys.readouterr().err                # it says which folder it removed: the one it made


def test_the_removal_checks_that_the_folder_is_the_one_this_run_made(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    out = d / "composeserver-1"
    out.mkdir()
    (out / "f").write_text("x")
    # wrong identity: the folder is not the one that was made
    msg = cb._remove_own_folder(out, (0, 0), d)
    assert out.is_dir() and "not the one this run made" in msg
    # the right identity but another destination
    made = (out.stat().st_dev, out.stat().st_ino)
    elsewhere = tmp_path / "e"
    elsewhere.mkdir()
    assert "not the one this run made" in cb._remove_own_folder(out, made, elsewhere) and out.is_dir()
    # the folder was replaced by a link to another folder: the link target is never touched
    target = tmp_path / "target"
    target.mkdir()
    (target / "precious").write_text("x")
    shutil.rmtree(out)
    out.symlink_to(target)
    assert "not the one this run made" in cb._remove_own_folder(out, made, d)
    assert (target / "precious").read_text() == "x"
    out.unlink()
    out.mkdir()
    made = (out.stat().st_dev, out.stat().st_ino)
    assert "was removed" in cb._remove_own_folder(out, made, d) and not out.exists()


# --- two backups in one second --------------------------------------------------------------------------------------
def test_two_backups_in_the_same_second_both_succeed_each_in_its_own_folder(store, tmp_path, monkeypatch):
    s, _con = store
    d = tmp_path / "d"
    d.mkdir()
    monkeypatch.setattr(cb, "_stamp", lambda: "20260101T000000Z")
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 0
    names = sorted(p.name for p in d.iterdir())
    assert names == ["composeserver-20260101T000000Z", "composeserver-20260101T000000Z-2",
                     "composeserver-20260101T000000Z-3"]
    for n, name in enumerate(names):
        assert cb.main(["restore-test", "--backup", str(d / name), "--scratch", str(tmp_path / f"sc{n}")]) == 0


# --- the words ---------------------------------------------------------------------------------------------------
def test_no_text_says_the_store_is_not_written_and_each_says_what_sqlite_does():
    readme = (SERVICE / "README.md").read_text()
    code = (SERVICE / "composeserver_backup.py").read_text()
    for text in (readme, code):
        assert not re.search(r"(?i)writes nothing into the store", text)
        assert not re.search(r"(?i)opened `?immutable`?|Nothing was written", text)
    for needle in ("-shm", "-wal", "journal_mode", "read-only", "attempt to write a readonly database"):
        assert needle in readme, needle
    for needle in ("-shm", "-wal", "journal_mode", "read-only"):
        assert needle in code, needle
    assert "SQLite format 3" in readme and "SQLite format 3" in code


def test_the_readme_says_host_gateway_is_an_address_and_keeps_its_lines_short():
    readme = (SERVICE / "README.md").read_text()
    assert "points to a name" not in readme
    assert re.search(r"host-gateway` is an address, not a\s+name", readme)
    long_lines = [(n, len(l)) for n, l in enumerate(readme.splitlines(), 1)
                  if len(l) > 160 and not l.startswith(("|", "`docker exec"))]
    assert not long_lines, long_lines


# --- advice that fits the error ---------------------------------------------------------------------------
def _fake_error(code: int, name: str, text: str = "attempt to write a readonly database") -> sqlite3.OperationalError:
    exc = sqlite3.OperationalError(text)
    exc.sqlite_errorcode, exc.sqlite_errorname = code, name
    return exc


def test_the_advice_is_told_from_sqlites_error_code_and_the_files_present(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    db = folder / "x.db"
    db.write_bytes(b"")
    hot = _fake_error(776, "SQLITE_READONLY_ROLLBACK")
    assert cb._advice(hot, db) == ""                                       # no -journal there: no advice made up
    (folder / "x.db-journal").write_bytes(b"j")
    assert "hot journal" in cb._advice(hot, db) and "PRAGMA integrity_check" in cb._advice(hot, db)
    plain_readonly = _fake_error(8, "SQLITE_READONLY")
    assert cb._advice(plain_readonly, db) == ""                            # the folder is writable: SQLite's text only
    assert cb._advice(_fake_error(1032, "SQLITE_READONLY_DBMOVED"), db) == ""
    for code, name in ((5, "SQLITE_BUSY"), (6, "SQLITE_LOCKED"), (261, "SQLITE_BUSY_RECOVERY"), (262, "SQLITE_LOCKED_SHAREDCACHE")):
        assert "try again later" in cb._advice(_fake_error(code, name, "database is locked"), db), name
    assert cb._advice(_fake_error(26, "SQLITE_NOTADB", "file is not a database"), db) == ""
    assert cb._advice(sqlite3.OperationalError("no code at all"), db) == ""
    assert "try again later" in cb._advice(cb._BusyForTooLong("database is locked"), db)   # our own wait that ran out


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into any folder")
def test_the_advice_for_a_folder_without_write_rights_names_the_folder(tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir()
    db = folder / "x.db"
    db.write_bytes(b"")
    folder.chmod(0o555)
    try:
        for code, name in ((1544, "SQLITE_READONLY_DIRECTORY"), (1288, "SQLITE_READONLY_CANTINIT"), (8, "SQLITE_READONLY")):
            text = cb._advice(_fake_error(code, name), db)
            assert str(folder) in text and "write rights on the folder" in text and "owns the store" in text, name
    finally:
        folder.chmod(0o755)


def test_a_folder_that_a_wal_recovery_cannot_write_gets_the_command_when_a_wal_is_there(tmp_path):
    db = tmp_path / "x.db"
    db.write_bytes(b"")
    err = _fake_error(264, "SQLITE_READONLY_RECOVERY")
    assert cb._advice(err, db) == ""                                       # no -wal beside it: nothing to recover
    (tmp_path / "x.db-wal").write_bytes(b"w")
    assert "PRAGMA integrity_check" in cb._advice(err, db)


def test_the_docstring_and_the_readme_give_the_advice_that_fits_each_case():
    for text in ((SERVICE / "README.md").read_text(), cb.__doc__):
        flat = " ".join(text.split())
        assert "write rights on the folder" in flat, "readonly folder"
        assert "hot journal" in flat or "-journal left by a crash" in flat, "hot journal"
        assert "try again later" in flat, "locked"
        assert "stop the program that writes the database and try again" not in flat   # the advice for every error
        assert not re.search(r"Stop the program that writes that database and run it again\.", flat)


def test_an_integrity_check_that_raises_names_the_file(tmp_path, capsys):
    s = tmp_path / "s"
    s.mkdir()
    con = sqlite3.connect(s / "custom.db")
    con.create_collation("mine", lambda a, b: (a > b) - (a < b))
    con.execute("CREATE TABLE t (name TEXT COLLATE mine)")
    con.execute("CREATE INDEX i ON t(name)")
    con.execute("INSERT INTO t VALUES ('a')")
    con.commit()
    con.close()
    d = tmp_path / "d"
    d.mkdir()
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 1
    err = capsys.readouterr().err
    assert "custom.db" in err and "no such collation sequence: mine" in err and "Traceback" not in err
    assert "try again" not in err and "write rights" not in err
    assert list(d.iterdir()) == []


# --- the copy of a rollback-journal database goes in steps --------------------------------------------------
def _busy_store(tmp_path, rows=30000):
    s = tmp_path / "busy"
    s.mkdir()
    con = sqlite3.connect(s / "race.db")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, pad TEXT)")
    con.executemany("INSERT INTO t(v, pad) VALUES (0, ?)", [("p" * 100,)] * rows)
    con.commit()
    con.close()
    return s / "race.db", rows


def _writer_between_steps(monkeypatch, db, commit_at):
    """Another connection to `db` (timeout 0, so it never waits) commits from inside the copy's progress callback, which
    SQLite calls between two steps. `commit_at(n)` says whether it commits after step n. Returns {commits, errors}."""
    seen = {"commits": 0, "errors": [], "steps": 0}
    real = cb._progress

    def patched(*a, **k):
        prog = real(*a, **k)

        def wrapped(status, remaining, total):
            if status not in (cb._BUSY, cb._LOCKED):
                seen["steps"] += 1
                if commit_at(seen["steps"]):
                    try:
                        c = sqlite3.connect(db, timeout=0, isolation_level=None)
                        c.execute("UPDATE t SET v = v + 1 WHERE id IN (1, (SELECT MAX(id) FROM t))")
                        c.close()
                        seen["commits"] += 1
                    except sqlite3.Error as exc:
                        seen["errors"].append(str(exc))
            prog(status, remaining, total)
        wrapped.stats = prog.stats
        return wrapped
    monkeypatch.setattr(cb, "_progress", patched)
    return seen


def _ends(db: Path):
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        return con.execute("SELECT v FROM t WHERE id=1").fetchone()[0], con.execute("SELECT v FROM t WHERE id=?", (rows,)).fetchone()[0]
    finally:
        con.close()


def test_a_rollback_journal_database_is_copied_in_many_steps_and_a_writer_gets_in_between(tmp_path, monkeypatch):
    db, _rows = _busy_store(tmp_path)
    seen = _writer_between_steps(monkeypatch, db, lambda n: n == 4)         # one commit, after the fourth step
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.001)
    assert res["mode"] == "steps" and res["steps"] > 10, res                 # many steps, not one
    assert seen["commits"] == 1 and seen["errors"] == [], seen              # the writer got in, with no wait at all
    assert res["restarts"] == 1                                             # SQLite started the copy over once
    first, last = _ends(tmp_path / "c.db")
    assert first == last == 1                                               # and the copy holds that commit, whole


def test_a_quiet_store_is_copied_in_steps_without_a_restart(tmp_path):
    db, _rows = _busy_store(tmp_path)
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.0)
    assert res["mode"] == "steps" and res["restarts"] == 0 and res["steps"] > 10, res
    assert _ends(tmp_path / "c.db") == (0, 0)


def test_a_wal_database_is_copied_in_bounded_steps_with_its_read_lock_held(tmp_path):
    db, _rows = _busy_store(tmp_path)
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.close()
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.0)
    assert res["mode"] == "held" and res["restarts"] == 0 and res["steps"] > 10, res     # many steps, never one


def test_a_constant_writer_makes_it_give_up_stepping_and_finish_in_a_held_last_pass(tmp_path, monkeypatch, capsys):
    db, _rows = _busy_store(tmp_path)
    seen = _writer_between_steps(monkeypatch, db, lambda n: n <= 5)         # a commit after each of the first five steps
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.0, max_restarts=3)
    assert res["mode"] == "held after restarts" and res["restarts"] == 4, res   # the fourth restart is one too many
    assert seen["errors"] == []
    first, last = _ends(tmp_path / "c.db")
    assert first == last == seen["commits"]                                 # one state, with every commit up to then


def test_a_last_pass_that_is_started_over_again_and_again_fails_plainly_and_does_not_hang(tmp_path, monkeypatch, capsys):
    """If the last pass did not keep its read lock, a constant writer would start it over for ever. It has the same bound
    on restarts as the first passes: then it fails with a plain message and the run's folder is removed. The lock is taken
    out here on purpose. The test has a deadline, so that this failure ends as a named failure and not as a hang."""
    db, _rows = _busy_store(tmp_path)
    monkeypatch.setattr(cb, "_hold_read_lock", lambda s: s.execute("BEGIN"))  # the fault: a transaction, but no read lock
    seen = _writer_between_steps(monkeypatch, db, lambda n: n <= 400)        # a commit after every step, then it stops
    monkeypatch.setattr(cb, "STEP_PAGES", 50)
    monkeypatch.setattr(cb, "STEP_SLEEP", 0.0)
    d = tmp_path / "d"
    d.mkdir()

    def too_late(_signum, _frame):
        raise AssertionError("the last pass was started over without a bound (deadline of 60 s passed)")
    old = signal.signal(signal.SIGALRM, too_late)
    signal.alarm(60)
    try:
        rc = cb.main(["backup", "--store", str(db.parent), "--dest", str(d)])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "race.db" in err and "started over" in err and "last pass" in err and "Traceback" not in err
    assert list(d.iterdir()) == []                                           # the folder this run made is gone
    assert seen["steps"] < 400, "the last pass ran until the writer stopped: no bound on its restarts"


def test_the_last_pass_of_a_database_that_is_written_to_ends_with_its_lock_and_is_not_counted_as_started_over(tmp_path, monkeypatch):
    db, _rows = _busy_store(tmp_path)
    _writer_between_steps(monkeypatch, db, lambda n: n <= 400)
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.0, max_restarts=3)
    assert res["mode"] == "held after restarts" and res["restarts"] == 4, res


def test_the_stepping_has_a_time_bound_that_counts_the_passes_a_writer_made_start_over(tmp_path, monkeypatch):
    db, _rows = _busy_store(tmp_path)
    monkeypatch.setattr(cb, "STEP_SECONDS", 0.0)
    seen = _writer_between_steps(monkeypatch, db, lambda n: n == 3)         # one commit: the first pass is lost time
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.0, max_restarts=1000)
    assert res["mode"] == "held after restarts" and res["restarts"] == 1, res
    assert _ends(tmp_path / "c.db") == (seen["commits"],) * 2 == (1, 1)


class _Clock:
    """A clock that jumps `jump` seconds at every reading, and a sleep that does not wait (put in place of cb.time)."""
    def __init__(self, jump):
        self.now, self.jump = 0.0, jump

    def monotonic(self):
        self.now += self.jump
        return self.now

    def sleep(self, _seconds):
        pass


def test_a_quiet_database_that_takes_longer_than_the_bound_is_still_copied_once_in_steps(tmp_path, monkeypatch):
    """No writer, so no pass is lost: a long copy must not count against the bound (nor start over, nor be made twice)."""
    db, _rows = _busy_store(tmp_path)
    monkeypatch.setattr(cb, "time", _Clock(jump=100.0))                      # every step "takes" 100 s
    made = []
    real = cb._progress
    monkeypatch.setattr(cb, "_progress", lambda *a, **k: made.append(1) or real(*a, **k))
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.01)
    assert res["mode"] == "steps" and res["restarts"] == 0, res
    assert len(made) == 1, "the copy was made more than once"
    assert _ends(tmp_path / "c.db") == (0, 0)


def test_the_last_step_of_a_copy_is_never_taken_for_a_lost_pass(tmp_path, monkeypatch):
    """A two-page database with a time bound of 0 s: its last step is not a lost pass, so it is copied once and not twice."""
    db = tmp_path / "tiny.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
    con.execute("INSERT INTO t VALUES (1, 0)")
    con.commit()
    con.close()
    monkeypatch.setattr(cb, "STEP_SECONDS", 0.0)
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=1, step_sleep=0.0)
    assert res["mode"] == "steps" and res["restarts"] == 0, res


def test_the_default_bounds_are_the_measured_ones():
    assert (cb.STEP_PAGES, cb.STEP_SLEEP, cb.MAX_RESTARTS, cb.STEP_SECONDS) == (1000, 0.02, 3, 60)


def test_a_backup_says_when_it_had_to_hold_the_writers_for_its_last_pass(tmp_path, monkeypatch, capsys):
    db, _rows = _busy_store(tmp_path)
    _writer_between_steps(monkeypatch, db, lambda n: n <= 100)
    monkeypatch.setattr(cb, "STEP_PAGES", 50)
    monkeypatch.setattr(cb, "STEP_SLEEP", 0.0)
    monkeypatch.setattr(cb, "MAX_RESTARTS", 2)
    d = tmp_path / "d"
    d.mkdir()
    assert cb.main(["backup", "--store", str(db.parent), "--dest", str(d)]) == 0
    err = capsys.readouterr().err
    assert "race.db" in err and "restarted" in err and "read lock" in err and "WAL" in err
    out = next(d.iterdir())
    assert cb.main(["restore-test", "--backup", str(out), "--scratch", str(tmp_path / "sc")]) == 0


def test_a_writer_with_the_default_timeout_and_a_commit_a_second_sees_no_locked_database(tmp_path, monkeypatch):
    """A real writer process: Python's default 5 s busy timeout, one commit a second, beside a rollback-journal
    backup that takes a few seconds in small steps (a slow disk, modelled by a pause after each step)."""
    db, _rows = _busy_store(tmp_path)
    log = tmp_path / "w.log"
    proc = _start_writer(Writer(db, log, "DELETE", False, pace=1.0, timeout=5.0, seconds=120))
    monkeypatch.setattr(cb, "STEP_PAGES", 20)
    monkeypatch.setattr(cb, "STEP_SLEEP", 0.06)
    d = tmp_path / "d"
    d.mkdir()
    try:
        _wait_for_writer(log, proc, commits=2)
        before = len(_commit_times(log))
        t0 = time.monotonic()
        assert cb.main(["backup", "--store", str(db.parent), "--dest", str(d)]) == 0
        took = time.monotonic() - t0
        assert took > 1.0, f"the copy took {took:.1f} s: too quick to show that writers get in"
        end = time.monotonic() + 30
        while len(_commit_times(log)) < before + 2 and time.monotonic() < end:
            time.sleep(0.05)
    finally:
        _stop_writer(proc)
    assert _writer_errors(log) == [], _writer_errors(log)
    assert len(_commit_times(log)) >= before + 2                           # and it went on committing


# --- a signal ends the run and removes the folder it made --------------------------------------------------
_SIGNAL_DRIVER = r"""
import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("cb", sys.argv[1]); cb = importlib.util.module_from_spec(spec); spec.loader.exec_module(cb)
marker = sys.argv[2]
def stuck(src, dst, *a, **k):          # the copy of the first database: stands still, so the test can signal it
    open(marker, "w").write(str(os.getpid()))
    time.sleep(120)
cb.online_copy = stuck
sys.exit(cb.main(["backup", "--store", sys.argv[3], "--dest", sys.argv[4]]))
"""


@pytest.mark.parametrize("sig, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)], ids=["SIGTERM", "SIGINT"])
def test_a_signal_removes_the_folder_this_run_made_and_ends_with_a_non_zero_exit_code(store, tmp_path, sig, code):
    s, _con = store
    d = tmp_path / "dest"
    d.mkdir()
    older = d / "composeserver-20200101T000000Z"
    older.mkdir()
    (older / "MANIFEST").write_text("keep me")
    marker = tmp_path / "marker"
    proc = subprocess.Popen([sys.executable, "-I", "-c", _SIGNAL_DRIVER, str(SERVICE / "composeserver_backup.py"),
                             str(marker), str(s), str(d)], stderr=subprocess.PIPE, text=True)
    try:
        end = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < end:
            assert proc.poll() is None, proc.stderr.read()
            time.sleep(0.05)
        assert marker.exists(), "the child never reached its copy"
        assert len([p for p in d.iterdir() if p != older]) == 1             # the run's own folder is there ...
        proc.send_signal(sig)
        rc = proc.wait(timeout=30)
        err = proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
    assert rc == code and rc != 0, (rc, err)
    assert sorted(p.name for p in d.iterdir()) == [older.name]              # ... and now gone; the older one is not
    assert (older / "MANIFEST").read_text() == "keep me"
    assert "was removed" in err and "Traceback" not in err


def test_a_signal_never_removes_a_folder_that_is_not_the_one_this_run_made(store, tmp_path, monkeypatch):
    s, _con = store
    d = tmp_path / "dest"
    d.mkdir()
    swapped = tmp_path / "other"
    swapped.mkdir()
    (swapped / "precious").write_text("x")

    def swap_then_interrupt(src, dst, *a, **k):
        folder = dst.parent.parent                                          # the run folder
        shutil.rmtree(folder)
        folder.symlink_to(swapped)
        raise KeyboardInterrupt
    monkeypatch.setattr(cb, "online_copy", swap_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        cb.backup(s, d)
    assert (swapped / "precious").read_text() == "x"


@pytest.mark.parametrize("mode, wal", [("WAL", True), ("DELETE", False), ("TRUNCATE", False), ("PERSIST", False)])
def test_the_journal_mode_is_read_from_the_file_header_without_a_lock(tmp_path, mode, wal):
    s = _rollback_store(tmp_path, mode)
    con = sqlite3.connect(s / "docstore.db")
    con.execute(f"PRAGMA journal_mode={mode}")
    con.close()
    holder = sqlite3.connect(s / "docstore.db", isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")                  # SQLite itself could not answer now; the header can
    try:
        assert cb.is_wal(s / "docstore.db") is wal
    finally:
        holder.close()
    assert cb.is_wal(tmp_path / "missing.db") is False


# --- the last pass keeps its read lock, in bounded steps; a stop is seen between steps ------------------------------------
def test_the_last_pass_keeps_its_read_lock_from_its_first_step_to_its_last(tmp_path, monkeypatch):
    """After the restarts are used up, a writer that comes between two steps is refused (it cannot commit): the pass is
    not started over, it ends, and it holds the one state of its first step."""
    db, _rows = _busy_store(tmp_path)
    seen = _writer_between_steps(monkeypatch, db, lambda n: True)           # a commit attempt after EVERY step
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.0, max_restarts=3)
    assert res["mode"] == "held after restarts" and res["restarts"] == 4, res
    assert seen["commits"] == 4 + 1 and seen["errors"], seen                # 5 got in (while stepping), then none could
    assert all("locked" in e for e in seen["errors"]), seen["errors"]
    assert _ends(tmp_path / "c.db") == (seen["commits"],) * 2               # one state, the one of the pass's first step


def test_a_wal_copy_ends_beside_a_writer_that_commits_after_every_step_and_is_one_state(tmp_path, monkeypatch):
    db, _rows = _busy_store(tmp_path)
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.close()
    seen = _writer_between_steps(monkeypatch, db, lambda n: True)
    res = cb.online_copy(db, tmp_path / "c.db", step_pages=50, step_sleep=0.0)
    assert res["mode"] == "held" and res["restarts"] == 0 and res["steps"] > 10, res
    assert seen["commits"] > 10 and seen["errors"] == [], seen              # the writer was never held, and it went on
    assert _ends(tmp_path / "c.db") == (0, 0)                               # the copy is the state at its first step
    assert cb.integrity(tmp_path / "c.db") == "ok"


_BIG = {}


@pytest.fixture(scope="session")
def big_wal_store(tmp_path_factory):
    """One WAL database of about 160 MB, made once for the whole run (the stop tests copy it, they never change it)."""
    if "wal" not in _BIG:
        s = tmp_path_factory.mktemp("bigwal")
        con = sqlite3.connect(s / "big.db")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, pad TEXT)")
        for _ in range(6):
            con.executemany("INSERT INTO t(v, pad) VALUES (0, ?)", [("p" * 500,)] * 50000)
            con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        _BIG["wal"] = s
    return _BIG["wal"]


def test_a_stop_signal_is_seen_between_steps_when_a_wal_database_is_copied(big_wal_store, tmp_path):
    """A WAL copy is made of many steps, so a stop signal is seen between two of them (a copy in one step took 13 s on a 257 MB database)."""
    d = tmp_path / "dest"
    d.mkdir()
    proc = subprocess.Popen([sys.executable, "-I", str(SERVICE / "composeserver_backup.py"), "backup", "--store",
                             str(big_wal_store), "--dest", str(d)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        end = time.monotonic() + 60
        while time.monotonic() < end and not any(f.stat().st_size > (8 << 20) for f in d.glob("composeserver-*/db/big.db")):
            assert proc.poll() is None, proc.stderr.read()
            time.sleep(0.02)
        assert proc.poll() is None, "the copy ended before it could be signalled (make the database bigger)"
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=60)
        latency = time.monotonic() - t0
        err = proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
    assert rc == 143, (rc, err)
    assert latency < 2.0, f"the stop took {latency:.1f} s"
    assert list(d.iterdir()) == [] and "was removed" in err


def test_the_busy_timer_starts_again_after_a_step_that_worked(monkeypatch):
    """Locked 20 s, a good step, locked 20 s: no 30 s in a row. (Without the reset the second lock counted 40 s.)"""
    clock = _Clock(jump=0.0)
    monkeypatch.setattr(cb, "time", clock)
    prog = cb._progress(None)
    clock.now = 0.0
    prog(cb._BUSY, 100, 100)
    clock.now = 20.0
    prog(cb._BUSY, 100, 100)
    prog(0, 90, 100)                                                        # a step that worked
    clock.now = 40.0
    prog(cb._LOCKED, 90, 100)                                               # 0 s since the good step ...
    clock.now = 60.0
    prog(cb._LOCKED, 90, 100)                                               # ... 20 s since it: still waiting
    clock.now = 71.0
    with pytest.raises(cb._BusyForTooLong):
        prog(cb._LOCKED, 90, 100)                                           # 31 s in a row


# --- Python 3.10: SQLite's result codes and the error code have no names there ---------------------------------------
_NAMES_OF_3_10 = re.compile(r"^SQLITE_(OK|DENY|IGNORE|CREATE_.*|DELETE|DROP_.*|INSERT|PRAGMA|READ|SELECT|TRANSACTION|UPDATE|"
                            r"ATTACH|DETACH|ALTER_TABLE|REINDEX|ANALYZE|FUNCTION|SAVEPOINT|RECURSIVE)$")


def _take_away_the_names_of_python_3_11(monkeypatch):
    for name in dir(sqlite3):
        if name.startswith("SQLITE_") and not _NAMES_OF_3_10.match(name):
            monkeypatch.delattr(sqlite3, name)


def _without_the_error_code(real):
    def wrapped(*a, **k):
        try:
            return real(*a, **k)
        except sqlite3.Error as exc:
            raise sqlite3.OperationalError(str(exc)) from None            # the same text, and no sqlite_errorcode
    return wrapped


@pytest.mark.parametrize("writer_after", [None, 3], ids=["quiet", "writer-restarts-it"])
def test_a_backup_runs_where_sqlite3_has_none_of_the_result_code_names(tmp_path, monkeypatch, writer_after):
    db, _rows = _busy_store(tmp_path)
    if writer_after:
        _writer_between_steps(monkeypatch, db, lambda n: n <= writer_after)
    _take_away_the_names_of_python_3_11(monkeypatch)
    assert not hasattr(sqlite3, "SQLITE_BUSY") and not hasattr(sqlite3, "SQLITE_DONE")
    monkeypatch.setattr(cb, "STEP_PAGES", 50)
    monkeypatch.setattr(cb, "STEP_SLEEP", 0.0)
    d = tmp_path / "d"
    d.mkdir()
    assert cb.main(["backup", "--store", str(db.parent), "--dest", str(d)]) == 0
    assert cb.main(["restore-test", "--backup", str(next(d.iterdir())), "--scratch", str(tmp_path / "sc")]) == 0


def test_the_advice_is_told_from_sqlites_message_and_the_files_when_there_is_no_error_code(tmp_path):
    folder = tmp_path / "f"
    folder.mkdir()
    db = folder / "x.db"
    db.write_bytes(b"")
    readonly = sqlite3.OperationalError("attempt to write a readonly database")
    assert cb._advice(readonly, db) == ""                                   # nothing there that tells the case
    for text in ("database is locked", "database table is locked"):
        assert "try again later" in cb._advice(sqlite3.OperationalError(text), db), text
    (folder / "x.db-journal").write_bytes(b"j")
    assert "hot journal" in cb._advice(readonly, db)
    (folder / "x.db-journal").unlink()
    (folder / "x.db-wal").write_bytes(b"w")
    assert "PRAGMA integrity_check" in cb._advice(readonly, db)
    assert cb._advice(sqlite3.OperationalError("file is not a database"), db) == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into any folder")
def test_a_folder_without_write_rights_gets_its_advice_when_there_is_no_error_code(tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir()
    db = folder / "x.db"
    db.write_bytes(b"")
    folder.chmod(0o555)
    try:
        assert "write rights on the folder" in cb._advice(sqlite3.OperationalError("attempt to write a readonly database"), db)
    finally:
        folder.chmod(0o755)


def test_a_hot_journal_gets_its_advice_when_the_error_has_no_code(tmp_path, capsys, monkeypatch):
    s = _hot_journal_store(tmp_path)
    monkeypatch.setattr(cb, "online_copy", _without_the_error_code(cb.online_copy))
    d = tmp_path / "d"
    d.mkdir()
    assert cb.main(["backup", "--store", str(s), "--dest", str(d)]) == 1
    err = capsys.readouterr().err
    assert "hot journal" in err and '"PRAGMA integrity_check"' in err and list(d.iterdir()) == []


def test_a_locked_database_gets_its_advice_when_the_error_has_no_code(tmp_path, capsys, monkeypatch):
    rb = _rollback_store(tmp_path)
    holder = sqlite3.connect(rb / "docstore.db", isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(cb, "BUSY_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(cb, "online_copy", _without_the_error_code(cb.online_copy))
    d = tmp_path / "d"
    d.mkdir()
    try:
        assert cb.main(["backup", "--store", str(rb), "--dest", str(d)]) == 1
    finally:
        holder.close()
    assert "try again later" in capsys.readouterr().err and list(d.iterdir()) == []


# --- no folder is ever left without a MANIFEST ------------------------------------------------------------------------
@pytest.mark.parametrize("error", [AttributeError("x"), KeyError("k"), ValueError("v"), RuntimeError("r"), MemoryError()],
                         ids=lambda e: type(e).__name__)
def test_any_failure_removes_the_folder_this_run_made_and_nothing_else(store, tmp_path, monkeypatch, error):
    s, _con = store
    d = tmp_path / "dest"
    d.mkdir()
    older = d / "composeserver-20200101T000000Z"
    older.mkdir()
    (older / "MANIFEST").write_text("keep me")

    def fails(*a, **k):
        raise error
    monkeypatch.setattr(cb, "online_copy", fails)
    with pytest.raises(type(error)):
        cb.backup(s, d)
    assert [p.name for p in d.iterdir()] == [older.name] and (older / "MANIFEST").read_text() == "keep me"


def test_a_failure_while_the_files_are_copied_removes_the_folder_too(store, tmp_path, monkeypatch):
    s, _con = store
    d = tmp_path / "dest"
    d.mkdir()
    monkeypatch.setattr(cb, "_put", lambda *a: (_ for _ in ()).throw(AttributeError("x")))
    with pytest.raises(AttributeError):
        cb.backup(s, d)
    assert list(d.iterdir()) == []


# --- the words of the README ---------------------------------------------------------------------------------------
def test_the_readme_speaks_of_your_broker_and_of_no_other():
    flat = " ".join((SERVICE / "README.md").read_text().split())
    assert "hou" + "se" not in flat.lower()
    assert "your broker" in flat


def test_the_readme_gives_the_real_waiting_time_on_a_locked_database():
    flat = " ".join((SERVICE / "README.md").read_text().split())
    assert "about 35 seconds" in flat and "30 seconds in a row" not in flat
    assert cb.BUSY_WAIT_SECONDS == 30 and cb.SQLITE_WAIT_SECONDS == 5        # the 35 are these two, one after the other


def test_the_readme_says_that_a_stop_comes_between_steps_and_that_python_3_10_works():
    flat = " ".join((SERVICE / "README.md").read_text().split())
    assert "at once" not in flat.split("Ctrl-C and")[1].split("**")[0]
    assert "between two steps" in flat and "Python 3.10" in flat
