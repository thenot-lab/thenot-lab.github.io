#!/usr/bin/env python3
"""Survivable-instance snapshots: local runtime <-> OneDrive durable core.

Every write into the synced folder is a whole file moved into place with an
atomic rename, stamped <host>-<utc-ts> so concurrent machines never collide.
Hot files (live SQLite, telemetry being appended) never live in the core.

Usage:
    python3 snapshot.py snapshot [--repo DIR]      # DBs + telemetry + bundle -> core
                                                   # exits 1, and removes no older snapshot, if it
                                                   # misses the memory DB or can't save another one
    python3 snapshot.py restore [--force]          # newest state snapshot -> local runtime
                                                   # keeps a live DB; --force copies it aside first
    python3 snapshot.py handoff --write FILE       # save a handoff in the core
    python3 snapshot.py handoff --read             # print newest handoff
    python3 snapshot.py status                     # core + runtime inventory

Paths (all overridable by env):
    ONEDRIVE_DIR   OneDrive root      (default: %OneDrive%)
    ELI_CORE       durable core       (default: <OneDrive>/DominionLabs/eli-instance)
    ELI_RUNTIME    local runtime dir  (default: %LOCALAPPDATA%/EliOS, else ~/.eli-os)
    ELI_MEMORY_DB  memory database    (default: eli_memory.db in the runtime dir)
    The last two must be full paths; ~ is allowed.
"""

import errno
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KEEP_PER_HOST = 5  # newest snapshots kept per host per kind, beside each database's largest

# `handoff --push` ran `git add -A` here and pushed every loose file. This repo is a public
# website, so anything pushed is published. Nothing in this file may stage, commit or push.
PUSH_REMOVED = """error: nothing was saved or sent: --push is gone, because this repo is public.
Save the note with `handoff --write FILE`. To reach a cloud session, commit that one file to a
private repo with plain git."""


# memory.py's default until 2027-01-01. A database still there is not in the runtime folder.
OLD_MEMORY_DB = Path(__file__).resolve().parent.parent / "memory" / "eli_memory.db"


def env_path(var):
    """A full path from the environment, or None if unset. Same as memory.py's _env_path()."""
    value = os.environ.get(var)
    if not value:
        return None
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        raise SystemExit(f"error: {var} is {value!r}, which is not a full path. It would mean another "
                         "place in every folder a program is started from, so nothing was done")
    return path


def onedrive_root():
    for var in ("ONEDRIVE_DIR", "OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        v = os.environ.get(var)
        if v and Path(v).is_dir():
            return Path(v)
    raise SystemExit("error: OneDrive root not found — set ONEDRIVE_DIR or sign in to OneDrive")


def core_dir():
    c = Path(os.environ.get("ELI_CORE") or onedrive_root() / "DominionLabs" / "eli-instance")
    for sub in ("state", "telemetry", "repo", "handoffs"):
        (c / sub).mkdir(parents=True, exist_ok=True)
    return c


def runtime_dir():
    p = env_path("ELI_RUNTIME")
    if not p:
        local = os.environ.get("LOCALAPPDATA")
        p = Path(local) / "EliOS" if local else Path.home() / ".eli-os"
    p.mkdir(parents=True, exist_ok=True)
    return p


def stamp():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def host():
    # single token: no dashes/dots, so snapshot names split unambiguously
    h = socket.gethostname().split(".")[0].lower().replace("-", "").replace("_", "")
    return h or "host"


def atomic_publish(tmp_path, dest):
    """Move a fully-written temp file into the core in one rename."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(tmp_path, dest)
    return dest


def prune(directory, names, keep=KEEP_PER_HOST, and_largest=False):
    """Keep the newest few files of each kind that `names` holds. Call it only after a complete
    snapshot: incomplete ones must not push out the last complete one. `and_largest` also keeps
    the largest: a database that was lost and started again is a small one."""
    for name in names:
        kind = name.rsplit("-", 1)[0]  # all but the stamp; "x-box" on host "box" must not pass for "x"
        mine = sorted(p for p in directory.iterdir() if p.name.rsplit("-", 1)[0] == kind and p.is_file())
        largest = max(mine, key=lambda p: (p.stat().st_size, p.name)) if and_largest else None
        for old in mine[:-keep]:
            if old != largest:
                old.unlink()


def backups(core):
    """{database stem: its backups from every host, oldest first}. `restore` takes the last one."""
    groups = {}
    for p in (core / "state").glob("state-*.db"):  # state-<stem>-<host>-<ts>.db
        parts = p.stem.split("-")
        if len(parts) >= 4:
            groups.setdefault("-".join(parts[1:-2]), []).append(p)
    for snaps in groups.values():
        snaps.sort(key=lambda p: (p.stem.rsplit("-", 1)[-1], p.name))
    return groups


def missing_dbs(core, runtime, chosen, saved, skipped):
    """Say what this snapshot left out. Empty when nothing is missing. `chosen` is ELI_MEMORY_DB."""
    missing = [f"{db} {why}" for db, why in skipped.items()]
    want = chosen or runtime / OLD_MEMORY_DB.name
    log = Path(f"{OLD_MEMORY_DB}-wal")
    if log.exists() and log.stat().st_size and (OLD_MEMORY_DB.is_symlink() or not OLD_MEMORY_DB.exists()):
        missing.append(f"{log} was left behind when its database was moved, and the newest memory is in "
                       "it. Stop what uses the database and copy both files somewhere safe. Then, if "
                       "nothing was written since the move, put this one beside the database, named "
                       "like it with -wal at the end. If something was, or you can't tell, don't: it no "
                       "longer fits and could damage the database. Move it out of that folder to the safe "
                       "place instead. Everything then works again, without what only this log holds")
    if not chosen and OLD_MEMORY_DB.exists() and OLD_MEMORY_DB.resolve() != want.resolve():
        missing.append(f"the memory database is still in its old place, {OLD_MEMORY_DB}. Stop what uses "
                       f"it, then move it, with any -wal and -shm file beside it, to {runtime}. "
                       "If there is one there already, look at both first")
    elif want.resolve() in {db.resolve() for db in (*saved, *skipped)}:
        pass
    elif want.exists():
        missing.append(f"ELI_MEMORY_DB is {want}, and only *.db files in {runtime} are backed up")
    else:
        kept = len(backups(core).get(want.stem, []))
        hint = ""
        if kept:
            hint = f". The {kept} database backup(s) made earlier are untouched; `restore` brings the newest back"
        elif not missing and want.parent.resolve() == runtime.resolve():
            hint = (". On a new machine that is expected until something has used the memory store. To "
                    f"start an empty one now, go to the folder {OLD_MEMORY_DB.parent} and run: "
                    f'{"python" if os.name == "nt" else "python3"} -c "import memory; memory.connect()"')
        missing.append(f"there is no memory database at {want}{hint}")
    return missing


def _has_rows(con):
    tables = con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return any(con.execute('SELECT 1 FROM "{}" LIMIT 1'.format(n.replace('"', '""'))).fetchone()
               for (n,) in tables)


def _file_has_rows(path):
    con = sqlite3.connect(path)
    try:
        return _has_rows(con)
    finally:
        con.close()


def _emptied(new_copy, core, db):
    """True when the new copy of this database has no rows and the backup `restore` would take has some, or
    can't be read: it was replaced, and its copy would stand in for the real one."""
    older = backups(core).get(db.stem)
    if not older or _file_has_rows(new_copy):
        return False
    try:  # on a copy, because SQLite may leave files beside what it opens
        with tempfile.TemporaryDirectory(prefix="check-", dir=db.parent) as tmp:
            copy = Path(tmp) / "newest.db"
            shutil.copyfile(older[-1], copy)
            return not _is_sound_db(copy) or _file_has_rows(copy)
    except (OSError, sqlite3.Error):
        return True


def snapshot_dbs(core, runtime, memory_db):
    """Returns what was saved, {database: snapshot name}, and what was not, {database: why}.
    Only `memory_db` is checked for lost rows: reading another one may need an SQLite extension."""
    saved, skipped = {}, {}
    for db in sorted(runtime.glob("*.db")):
        fd, tmp = tempfile.mkstemp(dir=core / "state", suffix=".part")
        os.close(fd)
        os.unlink(tmp)  # VACUUM INTO refuses an existing file
        try:
            con = sqlite3.connect(db)
            try:
                # SQLite opens an empty file without complaint, and its copy would look like a backup
                if not con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                    skipped[db] = ("has no tables, so it was not backed up. If it should hold data, "
                                   "move it away and run `restore`")
                    continue
                con.execute("VACUUM INTO ?", (str(tmp),))
                # the copy is what counts: the last row may have gone since the live one was read
                if db.resolve() == memory_db.resolve() and _emptied(tmp, core, db):
                    skipped[db] = ("is empty and its newest backup isn't, or that one can't be read, so it "
                                   "was not backed up. To get the data back, move it away and run "
                                   "`restore`. If it was emptied on purpose, move its older backups, from "
                                   "every machine, out of the state folder")
                    continue
            finally:
                con.close()
            saved[db] = atomic_publish(
                tmp, core / "state" / f"state-{db.stem}-{host()}-{stamp()}.db").name
        except sqlite3.Error as e:
            skipped[db] = f"could not be backed up: {e}"
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return saved, skipped


def snapshot_telemetry(core, runtime):
    out = []
    for jl in sorted(runtime.glob("*.jsonl")):
        tag = f"telemetry-{jl.stem}-{host()}-"
        fd, tmp = tempfile.mkstemp(dir=core / "telemetry", suffix=".part")
        os.close(fd)
        shutil.copyfile(jl, tmp)  # append-only source: a plain copy is prefix-consistent
        dest = atomic_publish(tmp, core / "telemetry" / f"{tag}{stamp()}.jsonl")
        out.append(dest.name)
    return out


def snapshot_repo(core, repo):
    if not (Path(repo) / ".git").exists():
        return None
    fd, tmp = tempfile.mkstemp(dir=core / "repo", suffix=".part")
    os.close(fd)
    r = subprocess.run(["git", "-C", str(repo), "bundle", "create", tmp, "--all"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        os.unlink(tmp)
        print(f"warn: repo bundle failed: {r.stderr.strip()}", file=sys.stderr)
        return None
    return atomic_publish(tmp, core / "repo" / "eli.bundle").name


def restore_state(core, runtime, force=False):
    """Put the newest snapshot of each database into the runtime folder.

    A database that is already there is kept, because it may be newer. With `force`, it
    and its -wal and -shm files are copied aside first. Those two must go before the swap:
    SQLite would replay a leftover log over the restored file and bring the old rows back.
    What only the log holds goes into the live database before that, so that being killed
    halfway leaves it whole.
    """
    result = {"restored": [], "kept_live": [], "saved_aside": [], "failed": []}
    for db_stem, snaps in sorted(backups(core).items()):
        live = runtime / f"{db_stem}.db"
        if live.exists() and not force:
            result["kept_live"].append(live.name)
            continue
        newest = snaps[-1]
        fd, tmp = tempfile.mkstemp(dir=runtime, suffix=".part")
        os.close(fd)
        try:
            shutil.copyfile(newest, tmp)
            if not _is_sound_db(tmp):
                result["failed"].append(f"{newest.name}: the snapshot is damaged")
                continue
            beside = [Path(f"{live}{x}") for x in ("-wal", "-shm", "-journal")]
            logs = [f for f in beside if f.exists()]
            old = ([live] if live.exists() else []) + logs
            if old:
                aside = Path(tempfile.mkdtemp(prefix=f"replaced-{stamp()}-", dir=runtime))
                for f in old:
                    shutil.copy2(f, aside / f.name)
                    result["saved_aside"].append(f"{aside.name}/{f.name}")
                _fold_log(live)  # after the copy, which so has the files exactly as they were
                logs = [f for f in beside if f.exists()]
            try:
                for f in logs:
                    f.unlink()
                os.replace(tmp, live)
            except OSError:  # the live file is still there, and its newest rows may be in the log
                for f in logs:
                    if not f.exists() and (aside / f.name).exists():
                        shutil.copy2(aside / f.name, f)
                raise
            result["restored"].append(f"{newest.name} -> {live.name}")
        except OSError as e:  # on Windows, a file another program has open
            result["failed"].append(f"{live.name}: {e.strerror}; close what is using it and try again")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return result


def _fold_log(live):
    """Put what is only in the -wal file into the database. Damage must not stop a restore, but a
    program that still uses the database must: its log can't be folded in, and is about to go."""
    busy = False
    try:
        if not live.exists() or not _has_db_header(live):  # SQLite would delete an empty file's log
            return
        con = sqlite3.connect(live)
        try:
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]  # it doesn't raise
        finally:
            con.close()
    except sqlite3.Error as e:
        busy = "locked" in str(e)
    if busy:
        raise OSError(errno.EBUSY, "another program is using it, so nothing was changed")


def _has_db_header(path):
    with open(path, "rb") as f:
        return f.read(16) == b"SQLite format 3\0"


def _is_sound_db(path):
    if not _has_db_header(path):  # SQLite itself calls an empty file "ok"
        return False
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA ignore_check_constraints=ON")  # judge the file, not its rows
        return con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:
        return False
    finally:
        con.close()


def write_manifest(core, extra):
    manifest = {"updated_utc": stamp(), "host": host(),
                "gateway": {"bind": "127.0.0.1", "port": 8484, "health": "/healthz"},
                **extra}
    fd, tmp = tempfile.mkstemp(dir=core, suffix=".part")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    atomic_publish(tmp, core / "instance.json")


def handoff_write(core, src):
    text = Path(src).read_text(encoding="utf-8")
    name = f"next_session_handoff_{time.strftime('%Y_%m_%d', time.gmtime())}.md"
    fd, tmp = tempfile.mkstemp(dir=core / "handoffs", suffix=".part")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    dest = atomic_publish(tmp, core / "handoffs" / name)
    return dest


def handoff_read(core):
    snaps = sorted((core / "handoffs").glob("next_session_handoff_*.md"))
    if not snaps:
        raise SystemExit("no handoffs in core")
    return snaps[-1]


def status(core, runtime):
    def listing(d, pat):
        return sorted(p.name for p in d.glob(pat))
    return {
        "core": str(core),
        "runtime": str(runtime),
        "state_snapshots": listing(core / "state", "state-*.db"),
        "telemetry_snapshots": listing(core / "telemetry", "telemetry-*.jsonl"),
        "repo_bundle": listing(core / "repo", "*.bundle"),
        "handoffs": listing(core / "handoffs", "*.md"),
        "runtime_dbs": listing(runtime, "*.db"),
    }


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd = argv[1]
    if any(a.startswith("--push") for a in argv[1:]):
        raise SystemExit(PUSH_REMOVED)
    core, runtime = core_dir(), runtime_dir()

    if cmd == "snapshot":
        repo = argv[argv.index("--repo") + 1] if "--repo" in argv else Path(__file__).resolve().parents[2]
        chosen = env_path("ELI_MEMORY_DB")  # a bad one stops here, before anything is saved
        saved, skipped = snapshot_dbs(core, runtime, chosen or runtime / OLD_MEMORY_DB.name)
        missing = missing_dbs(core, runtime, chosen, saved, skipped)
        dbs = list(saved.values())
        tel = snapshot_telemetry(core, runtime)
        bundle = snapshot_repo(core, repo)
        if not missing:  # else the manifest keeps naming the last complete snapshot, which stays
            write_manifest(core, {"last_snapshot": {"dbs": dbs, "telemetry": tel, "bundle": bundle}})
            prune(core / "state", dbs, and_largest=True)
            prune(core / "telemetry", tel)
        print(json.dumps({"dbs": dbs, "telemetry": tel, "bundle": bundle, "missing": missing}, indent=2))
        for m in missing:
            print(f"error: BACKUP INCOMPLETE: {m}", file=sys.stderr)
        return 1 if missing else 0
    elif cmd == "restore":
        result = restore_state(core, runtime, force="--force" in argv[2:])
        print(json.dumps(result, indent=2))
        return 1 if result["failed"] else 0
    elif cmd == "handoff" and "--write" in argv:
        print(handoff_write(core, argv[argv.index("--write") + 1]))
    elif cmd == "handoff" and "--read" in argv:
        print(handoff_read(core).read_text(encoding="utf-8"))
    elif cmd == "status":
        print(json.dumps(status(core, runtime), indent=2))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
