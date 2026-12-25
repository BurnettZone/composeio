# ComposeServer in a container

Runs a ComposeServer tenant (the host in `python/composeio/composeserver_host.py`) from a JSON manifest, with its
store on a folder of the computer. Files here: `Dockerfile`, `docker-compose.yml`, `.env.example`,
`tenant.example.json`, `requirements.txt`, and `composeserver_backup.py` (backups, below).

## Deploy

```
cd services/composeserver
cp .env.example .env              # every line is optional
cp tenant.example.json tenant.json
mkdir -p store                    # it must belong to uid 1000, the user of the image
docker compose up -d --build
docker compose ps                 # "healthy" after about a minute
```

Edit `tenant.json` for the plug-ins you want; see `python/composeio/composeserver_host.py` and the manifest docs.
A port a plug-in opens needs a line under `ports:` in `docker-compose.yml`, and `http_host` set to `0.0.0.0` in its
config (see "What listens on the network" in `python/README.md`).

## The broker

Settings that belong to your installation, and not to the repository, go in `.env` (see `.env.example`: the broker, the
listen address, the store folder, the container name, the manifest file). Anything else your installation needs, for example a
second port or an environment variable, goes in a `docker-compose.override.yml` beside the compose file, which Compose
reads by itself; a list there is added to the one here, and `ports: !override` replaces it (Compose 2.24 or later).

For the broker, set `BROKER_ADDRESS` in `.env`; the name the manifest gives the broker is `BROKER_NAME` (the `broker` of the
connector in `tenant.json`).

| Your broker | `BROKER_ADDRESS` |
|---|---|
| on this computer | `host-gateway` (the default) |
| on another computer | its address, for example `192.0.2.10` |
| given by a name your DNS knows, not ending in `.local` | leave the default and set `broker` in the manifest to that name (the mapping is then not used) |

`host-gateway` is Docker's address for the computer the container runs on. The container then reaches the broker
over Docker's own bridge, not over the computer's network address, so a change of that address, or a network cable that
comes out, does not cut ComposeServer from a broker on the same computer. (A name pinned to the computer's LAN address
does: when the address goes away, so does the broker, as far as the container can tell.) Needs Docker 20.10 or later.

**The broker must listen on the bridge address as well as on `127.0.0.1`, and it must let ComposeServer log in.**
Mosquitto 2 with no `listener` line listens on the local computer only and accepts anonymous clients. The moment you
add a `listener` line it **refuses anonymous clients** ("not authorised", CONNACK 5) unless you also say otherwise
(tried here with Mosquitto 2.1.2). So `listener 1883` alone, or a second listener alone, gives a refused connection.
Give one listener for the local computer and one for the bridge address, then choose how clients are let in.

Find the bridge address on the computer that runs Docker (`<docker-bridge-address>` below; it is Docker's own
address on its default bridge, and it differs when Docker is set up differently):

```
ip -4 addr show docker0           # the "inet" line; or: docker network inspect bridge
```

Either, with a login (recommended). In `mosquitto.conf`:

```
listener 1883 127.0.0.1
listener 1883 <docker-bridge-address>
allow_anonymous false
password_file /etc/mosquitto/passwd
```

Make the file with `mosquitto_passwd -c /etc/mosquitto/passwd bususer` (readable by the broker only), restart the
broker, and add the same user to the connector in `tenant.json`:
`"username": "bususer", "password": "..."`. `tenant.json` holds that password: it is in `.gitignore` and
`Dockerfile.dockerignore`, so it stays out of git and out of the image; keep it readable by you only (`chmod 600`).
Every other client of the bus, on any computer, then needs the login too.

Or, without a login, only on a computer and a network you trust:

```
listener 1883 127.0.0.1
listener 1883 <docker-bridge-address>
allow_anonymous true
```

**Warning:** with `allow_anonymous true`, whoever can reach port 1883 can read and write the whole bus. Do not add a
listener on an address that other computers can reach (for example `listener 1883` with no address, which listens on
every address) unless you want that.

**Start order: the broker must start after Docker.** Mosquitto binds every `listener` address when it starts. If
`<docker-bridge-address>` does not exist yet (the computer has just booted and Docker has not made its bridge, or Docker is
stopped), the address is not there and Mosquitto **exits at start with "Can't assign requested address", and the
`127.0.0.1` listener is lost too**: your broker is down, for every client. Tried here with Mosquitto 2.1.2
and a listener on an address this computer does not have: the broker exited and the localhost listener too; without
that line it started. (This is tested in `tests/test_composeserver_backup.py`; the Linux boot order itself was not run.)

Recommended: keep the `listener` lines above and make the broker wait for Docker. On a systemd computer, run
`sudo systemctl edit mosquitto` and put in the drop-in:

```
[Unit]
After=docker.service
Wants=docker.service
```

then `sudo systemctl restart mosquitto`. Why this one: it keeps the broker closed to every address but the two, and
needs no change to Docker. `After=` alone does not start Docker; `Wants=` does. Two things it does not cover:

- Docker making its bridge later than its service reports started (check with `ip -4 addr show docker0` after a
  boot).
- Docker being stopped by hand while the broker keeps running (the broker keeps its address until it restarts;
  restart Docker first, then the broker).

Not recommended: `listener 1883 0.0.0.0`, which needs no address but lets every computer that can reach the port
in; and pinning Docker's address (`bip` in Docker's `daemon.json`), which does not make the address exist before
Docker starts.

On Docker Desktop (macOS, Windows) there is no `docker0` on the computer. There `host-gateway` is an address, not a
name, and it is one inside Docker's virtual machine, so the instructions above do not apply. This was not checked;
set `BROKER_ADDRESS` to the broker's own address, or use a broker the container reaches by a name your DNS knows.

Your firewall must let the container reach port 1883 of the computer on the bridge address.

To check from the running container, without changing it:
`docker exec <CONTAINER_NAME> python -c "import socket; socket.create_connection(('<BROKER_NAME>', 1883), 3); print('reachable')"`.

## Logs

`docker-compose.yml` keeps five log files of 10 MB at most per container, and drops the oldest
(`logging: json-file`, `max-size`, `max-file`). Read them with `docker compose logs`. Changing these options needs
the container to be created again (`docker compose up -d`).

## Health

The check asks bus_storage's `/health` on port 8420 from inside the container, every 30 s; three failures in a row
mark the container `unhealthy` (`docker ps`, or `docker inspect --format '{{.State.Health.Status}}' <CONTAINER_NAME>`). It
**only marks**: Docker does not restart a container because of a failed check. The check does not need the broker.
Keep the port equal to the `http_port` of the `bus_storage` plug-in; if you run no `bus_storage`, change the check
to another port you serve.

To have a lost broker mark the container too, run the host's own check instead: set
`COMPOSESERVER_HEALTH_FILE=/tmp/health.json` under `environment:` and use
`["CMD", "python", "-m", "composeio.composeserver_host", "--healthcheck"]` as the `test`. It exits 1 when a connector
the manifest declares is not connected, so a lost broker shows as `unhealthy` until ComposeServer has reconnected.

## Backups

What to save: the **store** (the folder mounted at `/var/lib/composeio`: documents, configs, the SQLite database or
databases, and `assets/`, which holds your images) and the **broker's data** (for Mosquitto `/var/lib/mosquitto`: the
retained messages). The manifest and `.env` are small; keep them in your own version control.

**Do not copy a live SQLite file with `cp` or `tar`.** A database in write-ahead-log mode (`-wal` file) can be
copied without rows, or broken. `composeserver_backup.py` copies every SQLite database with SQLite's own online
backup, reading it through a normal read-only connection, so the copy is one consistent state even while a program
writes the database, and checks the copy. It finds a database by its first bytes (`SQLite format 3`), not by its
name: `x.sqlite3` is backed up as a database, and its `-wal`, `-shm` and `-journal` files are not copied (SQLite reads
them itself). A file called `*.db` that does not start so (an empty one too) is an ordinary file and goes under `files/`.

Run these from `services/composeserver` (`cd services/composeserver`), where `./store` is. The script needs Python 3.10
or later and nothing that is not in its standard library:

```
python3 composeserver_backup.py backup \
    --store ./store --dest /path/to/backups --broker-data /var/lib/mosquitto
```

It writes one new folder `composeserver-<UTC time>` (a second backup in the same second gets `-2`, and so on): the
databases under `db/`, every other file of the store under `files/`, the broker data under `broker/`, and a `MANIFEST`
with the size and SHA-256 of every file and the number of databases. Its files are readable by their owner only
(files 0600, folders 0700), and it deletes nothing that was there before. It stops with an error, and a non-zero exit
status, if a folder cannot be read or a link points nowhere; symbolic links are followed. `--db-only` copies the
databases and leaves the broker data out (it says so). Keep `--dest` outside the store, or each backup copies the
earlier ones. Old backups are yours to remove; copy the folders to another disk or computer with your own tool. Run it
before each run of your backup tool, for example from cron or a systemd timer, and let that tool save the destination
folder.

If SQLite refuses a database the backup stops, prints SQLite's own message and the name of the file, and removes the
one folder it made in that run (never an older one). The advice after the message fits the error SQLite returned:

- A folder without write rights (a read-only mount, or a store that another user owns): the user who runs the script
  needs write rights on the folder, because SQLite makes a side file there. Run it as the user who owns the store.
  Running it again as the same user never helps.
- A hot journal, a `-journal` file left behind by a program that crashed in the middle of a write: SQLite will not roll
  it back from a read-only open. Open the database once as its owner with a program that may write
  (`sqlite3 <file> "PRAGMA integrity_check"`), which rolls the journal back, then run the backup again. Running it
  again without that never helps.
- Locked or busy: stop the program that writes the database, or try again later. A locked database is waited for
  about 35 seconds: the script counts 30 seconds of "busy" answers in a row, and SQLite itself waits up to 5 seconds
  inside each try before it says busy (measured: the run ended after 35.4 seconds).
- Any other error (a damaged file, a file that is not a database, a missing collation): SQLite's own text and no advice.

Ctrl-C and `kill` (SIGTERM) end the run with exit status 130 or 143. The folder this run made is removed first, by the
same check as for an error (only the folder this very run made, never a link or an older backup). The signal is seen
between two steps of the database copy that is running (a step is 1000 pages: 100 to 250 milliseconds on a busy computer), so the stop follows
within a moment, also for a database in WAL mode (0.3 s measured on a 410 MB database). A failure that nobody foresaw removes that folder too:
a backup folder with no `MANIFEST` is never left behind. (`kill -9` cannot be caught; it leaves its folder, and
`restore-test` refuses a folder with no `MANIFEST`.)

**A store in WAL mode is the one to use.** Every database is copied in steps of 1000 pages, never in one step, so that a
stop is seen between two steps. A database in write-ahead-log (WAL) mode is copied with its read lock held from the first
step to the last: that gives one consistent state, and a program that writes it is not refused (WAL readers and writers
do not wait for each other), but it is slowed while that pass runs: it made about 12 commits a
second in one measurement, against about one a millisecond outside the copy. A rollback-journal database
(`journal_mode` DELETE, the SQLite default, TRUNCATE or PERSIST) cannot be
read and written at once: while the copy holds its read lock, a program that writes it waits. The script
therefore copies it first in steps with 20 ms between two steps and no lock held between them, so a writer can commit in
between. SQLite starts such a copy over from the beginning whenever another connection commits between two steps, so a
copy beside a busy writer may never end. The script allows 3 restarts, and 60 seconds in all spent in passes that were
started over (time on a quiet database, however slow, does not count). Then the last pass keeps its read lock from its first
step to its last: it cannot be started over, it ends, and it holds the writers while it runs (the script says so on
stderr). It does not stop instead, because a backup that fails every night on a busy store is worse than one that holds
a writer for a while. What that means, measured on a 400 MB database (410 MB on disk, 100 steps), a writer in its own
process with Python's default busy timeout (5 s), a loaded Mac (load average 5 to 18; the plain copy of the whole file in
one step took 15 to 34 s, so these times are not those of a quiet computer). "x of y fail" are commits that got
"database is locked" while the copy ran:

| writer | rollback journal, plain copy in one step (not what the script does) | rollback journal, steps then the held pass | WAL, held steps |
|---|---|---|---|
| none | 19 s | 30 s and 22 s, 0 restarts | 32 s and 22 s |
| rarely (one commit, 4 s into the copy) | 1 of 1 fails, longest 5.4 s (16 s) | 1 restart, no failure, longest commit 1.1 s and 3.5 s (50 s and 79 s) | not measured |
| one commit a second | 2 of 2 fail, longest 5.4 s (15 s) | 4 restarts, then the held pass: 2 of 6 and 3 of 7 fail, longest 5.8 s and 5.4 s (20 s and 24 s) | 0 of 16 and 0 of 13 fail, longest 0.2 s and 0.1 s (17 s and 13 s) |
| commits all the time | 5 of 51 fail, longest 5.6 s (34 s) | 4 restarts, then the held pass: 3 of 95 and 2 of 270 fail, longest 5.5 s (23 s and 26 s) | 0 of 313 and 0 of 195 fail, longest 0.9 s and 0.3 s (17 s and 15 s) |

So the steps help a program that writes rarely (less than once in the time a copy takes), and then the copy costs one
more pass. A program that commits often, on a database that takes more than a few seconds to copy, loses a write to
"database is locked" either way, unless its own busy timeout is longer than the copy. A store in WAL mode holds nobody,
and its copy ends beside a writer that commits all the time. Every copy was consistent (first and last row equal) in
every run. The stop: a SIGTERM during the copy of the 410 MB database ended the run after 0.3 s for WAL and 0.2 s for a
rollback journal (a copy in one step cannot be interrupted: of a WAL database it took 26.8 s to end). To make a store safe for both, put it in WAL mode once
(`sqlite3 <file> "PRAGMA journal_mode=WAL"` as its owner; the mode stays in the file). Until then, run the backup when the
program that writes it is idle, or give that program a busy timeout longer than a backup takes.

**Run it as the user who owns the store** (uid 1000 unless you changed it): `sudo -u <owner> python3 composeserver_backup.py ...`.
It does not write data into the store's files, but SQLite, running as that user, may create or touch the side files of
a database it reads. What happens:

- A database in write-ahead-log mode that is closed cleanly (only `x.db` there): SQLite creates an empty `x.db-wal` and
  a 32 KB `x.db-shm` beside it, and they stay. The database file itself is not changed.
- A write-ahead-log database in use (it has a `-wal` and a `-shm`): nothing is created; SQLite updates the bytes of the
  `-shm`. The database file and the `-wal` are not changed.
- A rollback-journal database (`journal_mode` DELETE, TRUNCATE or PERSIST): nothing is created or changed, whether a
  `-journal` is there or not.
- A write-ahead-log database at rest in a folder where the owner cannot create files (a read-only mount, a folder
  without write rights): SQLite cannot make the `-shm`, and the backup stops with SQLite's message
  ("attempt to write a readonly database").

Run as root it refuses unless you pass `--allow-root`: use that only to read a broker folder that its own user alone can
read, and then fix nothing by hand in the store afterwards without checking who owns the files.

**Test a restore** now and then; a backup nobody has restored is a guess:

```
python3 composeserver_backup.py restore-test \
    --backup /path/to/backups/composeserver-20260101T000000Z --scratch /path/to/new-empty-folder --store ./store
```

It checks every file of the backup against the `MANIFEST` (present, same size, same SHA-256, and no file the manifest
does not list; a missing database, image or broker file fails it), copies the databases of that backup into the new
folder (it refuses a folder that is not empty), runs `PRAGMA integrity_check`, and lists every table with its rows in
the backup and in the live database (read as `backup` reads it, so the same side files may appear). A live database
has moved on since the backup, so a few more live rows are normal. Nothing is put back.

**To restore for real**, run `restore-test` on the backup first, then, in this order:

1. Stop the container: `docker compose stop`. Stop the broker too if you restore its data (`sudo systemctl stop mosquitto`).
2. Store: copy `db/*` and `files/*` of the backup into an empty store folder (`cp -a` keeps the layout; a database file
   goes back to the place its path under `db/` shows). Then give the store to the container's user:
   `sudo chown -R 1000:1000 ./store`. Copies made as root stay root-owned and the databases are mode 0600, so without
   this the container (uid 1000) cannot open them.
3. Broker (only if you want its retained messages back): copy `broker/*` into the broker's data folder
   (`/var/lib/mosquitto`) while the broker is stopped, and give it to the broker's own user
   (`sudo chown -R mosquitto:mosquitto /var/lib/mosquitto`; the user name may differ on your system).
4. Start the broker, then the container: `docker compose up -d`.
