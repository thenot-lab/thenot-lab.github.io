#!/usr/bin/env python3
"""Survivable-instance snapshots: local runtime <-> OneDrive durable core.

Every write into the synced folder is a whole file moved into place with an
atomic rename, stamped <host>-<utc-ts> so concurrent machines never collide.
Hot files (live SQLite, telemetry being appended) never live in the core.

The core is private: it holds the memory and the log as plain text, and every branch of the
repo, pushed or not. Keep it in an encrypted place that only its owner can open.

Usage:
    python3 snapshot.py snapshot [--repo DIR]      # DBs + telemetry + bundle -> core
                                 [--with-stash]    # the bundle holds branches; this adds the newest stash
                                                   # exits 1, and removes no older snapshot, if it misses
                                                   # the memory DB or can't save something else
    python3 snapshot.py restore [--force]          # this machine's newest state snapshot, or else the newest
                                                   # of any, -> local runtime
                                                   # keeps a live DB; --force copies it aside first
                                [--from MACHINE]   # another one's: the part of its name before the date
    python3 snapshot.py handoff --write FILE       # save a handoff in the core
    python3 snapshot.py handoff --read             # print newest handoff
    python3 snapshot.py status                     # core + runtime inventory; exits 1 if a copy is damaged

Paths (all overridable by env):
    ONEDRIVE_DIR   OneDrive root      (default: %OneDrive%)
    ELI_CORE       durable core       (default: <OneDrive>/DominionLabs/eli-instance)
    ELI_RUNTIME    local runtime dir  (default: %LOCALAPPDATA%/EliOS, else ~/.eli-os)
    ELI_MEMORY_DB  memory database    (default: eli_memory.db in the runtime dir)
    The last two must be full paths; ~ is allowed.
"""

import calendar
import contextlib
import errno
import glob
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# One per machine, those put aside, and the ones from before. No sync-conflict copies.
BUNDLE_NAME = r"eli(-[^- ().]+)?\.bundle"
LOCK_SECONDS = 60  # how long a snapshot waits for another one on this machine
PART_KEPT_SECONDS = 24 * 60 * 60  # a half-written file this old was left by a run that was stopped
CHECK = "eli-os-check-"  # what a folder in the runtime is called in which a copy is looked at
CORE_FOLDERS = ("state", "telemetry", "repo", "handoffs")  # and "sums", made when something is saved
LET_IT_SYNC = "Let the folder finish syncing and try again. If this stays, move that file out of the folder."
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
    c.mkdir(mode=0o700, parents=True, exist_ok=True)  # for its owner only, like every file made here
    for sub in CORE_FOLDERS:
        (c / sub).mkdir(mode=0o700, exist_ok=True)
    return c


def runtime_dir():
    p = env_path("ELI_RUNTIME")
    if not p:
        local = os.environ.get("LOCALAPPDATA")
        p = Path(local) / "EliOS" if local else Path.home() / ".eli-os"
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    return p


def stamp():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def host():
    # only ASCII letters and digits: the other signs separate the parts of a name. bootstrap.ps1 does the same
    return re.sub("[^A-Za-z0-9]", "", socket.gethostname().split(".")[0]).lower() or "host"


def machine(runtime, make=False):
    """What names made here carry: the host and a random id kept in the runtime folder. Two machines can
    have one name, as Windows and WSL do, and a snapshot of one must not push out the other's. `snapshot`
    makes the id. Without one this fits no name there is."""
    file, form = runtime / "machine-id", "[0-9a-f]{6}"
    made = first_word(file) or ""
    if make and not re.fullmatch(form, made):
        with contextlib.suppress(OSError):  # what can be saved still is
            file.write_text(f"{secrets.token_hex(3)}\n", encoding="ascii")
        made = first_word(file) or ""
    return f"{host()}_{made if re.fullmatch(form, made) else ''}"


def machine_of(snap):
    return snap.stem.split("-")[-2]


def first_word(path):
    """The first word in a file, or None if it can't be read. Plain ASCII, in lower case, in the files read here."""
    try:
        return (path.read_text(encoding="utf-8-sig").split() or [""])[0].lower()
    except (OSError, UnicodeError):
        return None


@contextlib.contextmanager
def part_file(folder):
    """A file to fill and then publish. Only a run that is killed leaves it behind, for sweep()."""
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
    os.close(fd)
    try:
        yield tmp
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_publish(tmp_path, dest):
    """Move a fully-written temp file into place in one rename."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(tmp_path, dest)
    return dest


def sum_file(core, name):
    return core / "sums" / f"{name}.sha256"


def publish_with_sum(core, tmp_path, dest):
    """atomic_publish(), and the file's size and SHA-256 in sums/. A sync that stops halfway can leave a file
    that looks whole. The sum goes first: one without its file harms nothing. It is no proof against
    someone who can change the folder, because they can change the sum too."""
    (core / "sums").mkdir(mode=0o700, exist_ok=True)
    with part_file(core / "sums") as tmp:
        Path(tmp).write_text(sum_line(tmp_path, dest.name), encoding="utf-8", errors="replace")
        if dest.exists():  # a second save in one second: whichever is there when this stops has no wrong sum
            sum_file(core, dest.name).unlink(missing_ok=True)
            atomic_publish(tmp_path, dest)
        atomic_publish(tmp, sum_file(core, dest.name))
    return dest if not os.path.exists(tmp_path) else atomic_publish(tmp_path, dest)


def sum_line(file, name):
    return f"{file_hash(file)}  {os.path.getsize(file)}  {name}\n"


def read_sum(core, name):
    """(SHA-256, size) as they were when this was saved, or None when that isn't known."""
    try:
        said = re.fullmatch(r"([0-9a-f]{64})  ([0-9]+)  .+\n", sum_file(core, name).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None
    return said and (said[1], int(said[2]))


def damage(core, saved, copy=None):
    """Why this file isn't what was saved, or None: also when that isn't known. `copy` is looked at instead."""
    try:
        size, made = os.path.getsize(copy or saved), read_sum(core, saved.name)
        if made and size != made[1]:
            return f"it has {size} bytes, and {made[1]} were saved"
        if made and file_hash(copy or saved) != made[0]:
            return "its content isn't what was saved"
        if not made:
            with open(copy or saved, "rb") as f:
                f.read(1)
    except OSError as e:
        return f"it can't be read: {e.strerror}"
    return None


def not_checked(core, name):
    return [] if read_sum(core, name) else [
        f"{name} could not be compared with what was saved: its size and SHA-256 are not in the sums folder. That is "
        "so for one from an older snapshot.py, and when the folder hasn't synced yet"]


def sweep(core, runtime):
    """Remove what runs that were killed left behind, and only what has a name that is made here."""
    def old(p, name):
        return (re.fullmatch(name, p.name) and not p.is_symlink()
                and p.stat().st_mtime < time.time() - PART_KEPT_SECONDS)
    for folder in (runtime, core, *(core / sub for sub in (*CORE_FOLDERS, "sums"))):
        with contextlib.suppress(OSError):  # it isn't there, or can't be read
            if folder.parent == core and folder.resolve() != core.resolve() / folder.name:
                continue  # a link, or a junction on Windows, to somewhere else
            for p in list(folder.iterdir()):
                with contextlib.suppress(OSError):  # in use, or gone
                    if p.is_file() and old(p, r"tmp\w{8}\.part(\.lock|-journal)?"):
                        p.unlink()
                    elif p.is_dir() and folder == runtime and old(p, rf"{CHECK}\w{{8}}"):
                        for f in p.rglob("*"):
                            if f.is_file() and not f.is_symlink():
                                f.chmod(0o600)  # git's files are read-only, and Windows removes no such file
                        shutil.rmtree(p)


def date_problem(path):
    """Why the date in a snapshot's name can't be trusted, or None. Such a file is never restored
    or removed, and doesn't count as one of the newest: it would stand in for the real ones."""
    return _date_problem(path.stem.rsplit("-", 1)[-1])


def _date_problem(date):
    try:
        made = calendar.timegm(time.strptime(date, "%Y%m%dT%H%M%SZ"))
    except ValueError:
        made = None
    if made is None or not re.fullmatch("[0-9]{8}T[0-9]{6}Z", date):  # strptime also takes "2027011T1000Z"
        return "its name doesn't end in a date like 20270101T090000Z"
    if made > time.time() + 24 * 60 * 60:
        return "it is dated more than a day ahead of this machine's clock"
    return None


def date_problems(core):
    """{file name: what to say about it}, for each database snapshot that is left out."""
    said = {}
    for p in sorted((core / "state").glob("state-*.db")):
        if why := date_problem(p):
            copy_of = re.match("state-.+-[0-9]{8}T[0-9]{6}Z(?=.)", p.stem)
            todo = (f"It looks like a sync-conflict copy of {copy_of[0]}.db. Compare the two, then move this "
                    "one out of the folder" if copy_of else
                    "If the clock here is right and the file is good, put the right date in its name")
            said[p.name] = f"{p.name} was left out, and left where it is: {why}. {todo}"
    return said


def database_of(name):
    """The database a snapshot that is left out is of: its date, and what follows it, may be anything."""
    dated = re.match("state-(.+)-[^-]+-[0-9]{8}T[0-9]{6}Z", name)
    return dated[1] if dated else "-".join(Path(name).stem.split("-")[1:-2])


def prune(directory, names, keep=KEEP_PER_HOST, and_largest=False):
    """Keep the newest few files of each kind that `names` holds: the files just made. Call it only
    after a complete snapshot: incomplete ones must not push out the last complete one. One with a
    later date, from when the clock was fast, is left alone and doesn't count. `and_largest` also
    keeps the largest: a database that was lost and started again is a small one."""
    for name in names:
        kind = name.rsplit("-", 1)[0]  # all but the stamp; "x-box" on host "box" must not pass for "x"
        mine = sorted(p for p in directory.iterdir() if p.name.rsplit("-", 1)[0] == kind and p.is_file()
                      and p.name <= name and not date_problem(p))
        largest = []
        if and_largest and mine[:-keep]:  # and the largest whole one, if that is another
            by_size = sorted(mine, key=lambda p: (p.stat().st_size, p.name), reverse=True)
            largest = [by_size[0], *(p for p in by_size if not damage(directory.parent, p))][:2]
        for old in mine[:-keep]:
            if old not in largest:
                old.unlink()
                sum_file(directory.parent, old.name).unlink(missing_ok=True)


def backups(core):
    """{database stem: its backups from every machine, oldest first}."""
    groups = {}
    for p in (core / "state").glob("state-*.db"):  # state-<stem>-<host>-<ts>.db
        parts = p.stem.split("-")
        if len(parts) >= 4 and not date_problem(p):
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
        refused = [name for name in date_problems(core) if database_of(name) == want.stem]
        hint = ""
        if kept:
            hint = f". The {kept} database backup(s) made earlier are untouched; `restore` brings one back"
        elif refused:
            hint = (f". It has {len(refused)} backup(s), all left out for the date in their name: "
                    f"{', '.join(refused)}. Do what the warning on each says, then run `restore`")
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
    """True when the new copy of this database has no rows and the backup `restore` would take, here or on a
    new machine, has some, or can't be read: it was replaced, and its copy would stand in for the real
    one. When every backup is left out for its date, any of them counts."""
    snaps = backups(core).get(db.stem, [])
    own = [p for p in snaps if machine_of(p) == machine(db.parent)]
    older = {*snaps[-1:], *own[-1:]} or [
        core / "state" / name for name in date_problems(core) if database_of(name) == db.stem]
    if not older or _file_has_rows(new_copy):
        return False
    try:  # on a copy, because SQLite may leave files beside what it opens
        with tempfile.TemporaryDirectory(prefix=CHECK, dir=db.parent) as tmp:
            copies = [shutil.copyfile(p, Path(tmp) / p.name) for p in older]
            return any(damage(core, copy) or not _is_sound_db(copy) or _file_has_rows(copy)
                       for copy in copies)
    except (OSError, sqlite3.Error):
        return True


def snapshot_dbs(core, runtime, memory_db):
    """Returns what was saved, {database: snapshot name}, and what was not, {database: why}.
    Only `memory_db` is checked for lost rows: reading another one may need an SQLite extension."""
    saved, skipped = {}, {}
    for db in sorted(runtime.glob("*.db")):
        fd, tmp = tempfile.mkstemp(dir=core / "state", suffix=".part")
        os.close(fd)  # it stays: VACUUM INTO takes an empty file, and keeps its mode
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
                                   "`restore`. If a warning says that backup was left out, do what it says "
                                   "first. If it was emptied on purpose, move its older backups, from "
                                   "every machine, out of the state folder")
                    continue
            finally:
                con.close()
            saved[db] = publish_with_sum(
                core, tmp, core / "state" / f"state-{db.stem}-{machine(runtime)}-{stamp()}.db").name
        except (sqlite3.Error, OSError) as e:
            skipped[db] = f"could not be backed up: {e}"
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return saved, skipped


def snapshot_telemetry(core, runtime):
    out = []
    for jl in sorted(runtime.glob("*.jsonl")):
        tag = f"telemetry-{jl.stem}-{machine(runtime)}-"
        with part_file(core / "telemetry") as tmp:
            shutil.copyfile(jl, tmp)  # append-only source: a plain copy is prefix-consistent
            dest = publish_with_sum(core, tmp, core / "telemetry" / f"{tag}{stamp()}.jsonl")
        out.append(dest.name)
    return out


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


@contextlib.contextmanager
def one_at_a_time(runtime):
    """Two snapshots at once could each find the old bundle safe to replace. SQLite's lock is used because it
    works on every system and ends with the program, however that ends. Gives what is wrong with the lock."""
    con, file, wrong = None, runtime / "snapshot.lock", None
    try:
        os.close(os.open(file, os.O_CREAT | os.O_WRONLY, 0o600))
        con = sqlite3.connect(file, timeout=LOCK_SECONDS)
        con.execute("BEGIN IMMEDIATE")
    except OSError as e:
        wrong = f"{e}. Check that {runtime} can be written to"
    except sqlite3.Error as e:
        if str(e) == "database is locked":
            con.close()
            raise SystemExit(f"error: another snapshot of {runtime} is still running after {LOCK_SECONDS} "
                             "seconds. Nothing was saved. Run this again when it is done") from None
        wrong = f"{e}: {file}. It holds nothing, so delete it when no snapshot is running"
    try:
        yield wrong
    finally:
        if con:
            con.close()


class RepoNotSaved(Exception):
    """Why there is no new bundle. The old one is left as it is."""


def snapshot_repo(core, runtime, repo, with_stash=False):
    """Bundle HEAD, the branches and the remote ones: in a clone of a bundle, some are only there.
    A bundle is never overwritten while it holds a commit that this repo doesn't have. Its fingerprint
    stays on this machine, where someone who can change the synced folder can't change it too."""
    repo, me = Path(repo).resolve(), machine(runtime)
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(repo.parent)}  # a repo further up is another one

    def git(*args, text=""):
        return subprocess.run(["git", "-C", str(repo), *args], input=text, capture_output=True,
                              encoding="utf-8", errors="replace", umask=0o077, env=env)

    def heads(file):
        return {ln.split()[0] for ln in git("bundle", "list-heads", str(file)).stdout.splitlines()}

    def whole(file):  # the list of heads says nothing of the rest, and only a clone reads all of it
        with tempfile.TemporaryDirectory(prefix=CHECK, dir=runtime) as tmp:
            return not git("clone", "-q", "--bare", str(file), str(Path(tmp) / "r")).returncode

    r = git("rev-parse", "--is-shallow-repository", "HEAD^{commit}")
    shallow = r.stdout.split()[:1]
    if shallow == ["true"]:
        raise RepoNotSaved(f"{repo} is a shallow clone, and nothing can be rebuilt from a bundle of it. "
                           "Run `git fetch --unshallow` in it")
    if r.returncode:
        raise RepoNotSaved(f"{repo} has no commit on the branch that is checked out" if shallow else
                           f"git can't use {repo}: {r.stderr.strip()}")
    bundle = (core / "repo").resolve() / f"eli-{me}.bundle"
    stash = ["--glob=refs/stash*"] if with_stash else []  # a pattern, so having none is no error
    with part_file(bundle.parent) as tmp, part_file(runtime) as new_mark:
        r = git("bundle", "create", tmp, "HEAD", "--glob=refs/heads/*", "--glob=refs/remotes/*", *stash)
        # not --branches: that leaves out one that shares its name with a tag, and says nothing
        if r.returncode:
            raise RepoNotSaved(f"git made no bundle of {repo}: {r.stderr.strip()}")
        if not whole(tmp):
            raise RepoNotSaved(f"{repo} is damaged: git can't read back the bundle that it made. Run `git fsck` in it")
        mark, line = runtime / f"{bundle.name}.sha256", "{}  " + bundle.name + "\n"
        new = line.format(file_hash(tmp))
        Path(new_mark).write_text(new, encoding="utf-8")
        if bundle.exists():
            old = heads(bundle)  # none if it can't be read
            found = git("cat-file", "--batch-check", text="".join(f"{c}^{{commit}}\n" for c in old)).stdout
            lost = old - {ln.split()[0] for ln in found.splitlines() if " commit " in ln}
            for other in bundle.parent.glob(f"eli-{me}_*.bundle"):
                if re.fullmatch(BUNDLE_NAME, other.name) and lost & heads(other) and whole(other):
                    lost -= heads(other)
            if not old or lost:
                kept = bundle.with_name(f"eli-{me}_{stamp()}.bundle")
                if kept.exists():
                    raise RepoNotSaved(f"there is a {kept.name} already. Run this again")
                # Its sum goes first. One that fits the fingerprint here gets a new one, because an older
                # snapshot.py leaves the wrong sum. Else what there is goes along, as it may show damage.
                (core / "sums").mkdir(mode=0o700, exist_ok=True)
                with part_file(core / "sums") as its_sum:
                    if file_hash(bundle) in (fingerprints(mark) or []):
                        Path(its_sum).write_text(sum_line(bundle, kept.name), encoding="utf-8")
                        atomic_publish(its_sum, sum_file(core, kept.name))
                    elif sum_file(core, bundle.name).exists():
                        shutil.copyfile(sum_file(core, bundle.name), its_sum)
                        atomic_publish(its_sum, sum_file(core, kept.name))
                atomic_publish(bundle, kept)
                print(f"warn: {bundle.name} holds commits that {repo} doesn't have, or can't be read, so it "
                      f"was kept as {kept.name}", file=sys.stderr)
        # both fingerprints first, so that one of them fits whenever this is stopped. One that didn't fit isn't kept
        now = file_hash(bundle) if bundle.exists() else None
        old = line.format(now) if now in (fingerprints(mark) or []) else ""
        with part_file(runtime) as both:
            Path(both).write_text(new + old, encoding="utf-8")
            atomic_publish(both, mark)
        publish_with_sum(core, tmp, bundle)
        atomic_publish(new_mark, mark)
    return bundle.name


def bundles(core, runtime):
    """The bundles in the order bootstrap.ps1 tries them: this machine's, the newest of this host's name,
    the newest."""
    mine, same_host = f"eli-{machine(runtime)}.bundle", (f"eli-{host()}_", f"eli-{host()}.")
    found = [p for p in (core / "repo").iterdir() if re.fullmatch(BUNDLE_NAME, p.name) and p.is_file()]
    return sorted(found, reverse=True, key=lambda p: (
        p.name == mine, p.name.startswith(same_host), made_at(p), p.name))


def made_at(file):
    try:
        return file.stat().st_mtime
    except OSError:  # it went away just now
        return 0


def fingerprints(mark):
    """The first word of each line, in lower case, or None if the file can't be read. There are two while a new
    bundle takes the place of an old one."""
    try:
        return [(ln.split() or [""])[0].lower() for ln in mark.read_text(encoding="utf-8-sig").strip().split("\n")]
    except (OSError, UnicodeError):
        return None


def bundle_damage(bundle):
    """Why a bundle isn't whole, or None. It needs no sum and no git, so it works for an older backup too: a
    bundle is a list of branches in text, and then a pack, which ends in a checksum of its own. A letter
    changed in that list is seen only by the sum in sums/."""
    cut = "the list of branches at its start is cut short or damaged"
    with open(bundle, "rb") as f:
        if not re.fullmatch(rb"# v[23] git bundle\n", f.readline(100)):
            return "it doesn't start as a bundle does"
        kind, branches = "sha1", 0
        while (line := f.readline(10_000_000)) != b"\n":  # a commit that it needs is there with its subject
            if line == b"@object-format=sha256\n":
                kind = "sha256"
            elif not re.fullmatch(rb"@.+\n|-?[0-9a-f]{40,64}( .*)?\n", line):
                return cut
            branches += line[:1] not in b"@-"
        if not branches:
            return cut
        made = hashlib.new(kind)
        left = os.fstat(f.fileno()).st_size - f.tell() - made.digest_size
        while left > 0 and (block := f.read(min(left, 1 << 20))):
            made.update(block)
            left -= len(block)
        return None if left == 0 and f.read() == made.digest() else "its content doesn't fit the checksum at its end"


def bundle_problem(core, bundle):
    """Why a bundle isn't what was saved, or None."""
    try:
        return damage(core, bundle) or bundle_damage(bundle)
    except OSError as e:
        return f"it can't be read: {e.strerror}"


def check_bundle(core, runtime):
    """What `restore` says of the first bundle, and why it can't be used, or None. bootstrap.ps1 compares it
    with its fingerprint too, before it uses one."""
    try:
        found = bundles(core, runtime)
    except OSError as e:  # the databases can still be restored, here and below
        return f"not checked: {e}", f"the bundles can't be listed: {e}"
    if not found:
        return "there is none", missing_bundle(core)
    bundle = found[0]
    mark = runtime / f"{bundle.name}.sha256"
    made = fingerprints(mark)
    try:
        digest = file_hash(bundle)
    except OSError as e:
        return f"not checked: {e}", f"{bundle.name}: it can't be read: {e.strerror}. {LET_IT_SYNC}"
    why = None
    if digest in (made or []):
        said = f"checked: it fits the fingerprint at {mark}"
    elif broken := bundle_problem(core, bundle):
        said = f"DAMAGED: {broken}"
        good = next((p.name for p in found[1:] if fits(p, runtime) and not bundle_problem(core, p)), "none")
        why = f"the repo's bundle is damaged: {broken}. {LET_IT_SYNC} The next good one: {good}"
    elif made is None:
        said = (f"not checked: there is no fingerprint that can be read at {mark}. Compare the SHA-256 with "
                f"the one in {mark.name} on the machine that made the bundle")
    else:
        said = why = (f"CHANGED: it doesn't fit the fingerprint at {mark}. Don't run code from it unless its "
                      f"SHA-256 is the one in {mark.name} on the machine that made the bundle. That machine may "
                      "have saved since this fingerprint was copied from it")
    return f"{bundle.name}, SHA-256 {digest}: {said}", why and f"{bundle.name}: {why}"


def unchecked_bundle(core, runtime):
    """That the first bundle has nothing here to be compared with: no fingerprint that it fits, and no sum."""
    try:
        first = next(iter(bundles(core, runtime)), None)
        return [] if first is None or fingerprints(runtime / f"{first.name}.sha256") else not_checked(core, first.name)
    except OSError:
        return []  # check_bundle says so


def missing_bundle(core):
    """The bundle of the last complete snapshot, of whichever machine, if it isn't in the folder."""
    try:
        named = json.loads((core / "instance.json").read_text(encoding="utf-8-sig"))["last_snapshot"]["bundle"]
        if (core / "repo" / named).exists():
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return f"{named}: the last complete snapshot made this bundle, and it isn't here. It may not have synced yet"


def fits(bundle, runtime):
    """False for a bundle that bootstrap.ps1 would refuse, because its fingerprint here is another one."""
    made = fingerprints(runtime / f"{bundle.name}.sha256")
    with contextlib.suppress(OSError):
        return made is None or file_hash(bundle) in made
    return False


def restore_state(core, runtime, force=False, source=None):
    """Put the newest snapshot of each database into the runtime folder: this machine's own, or that of
    `source`. A machine that has none takes the newest of all. What may be surprising is in "notes".

    A database that is already there is kept, because it may be newer. With `force`, it
    and its -wal and -shm files are copied aside first. Those two must go before the swap:
    SQLite would replay a leftover log over the restored file and bring the old rows back.
    What only the log holds goes into the live database before that, so that being killed
    halfway leaves it whole.

    A snapshot without a date that can be trusted, or that is damaged, is left out, and the next
    one is taken. It is a failure when that leaves a database with nothing to restore. So is a log, a
    manifest or a bundle that is damaged: none is restored here, but the rest may not have synced either.
    """
    refused, groups = date_problems(core), backups(core)
    bundle, bad_bundle = check_bundle(core, runtime)
    result = {"restored": [], "kept_live": [], "saved_aside": [], "failed": [],
              "refused": list(refused.values()), "damaged": [], "notes": [], "bundle": bundle}
    there = {*groups, *(p.stem for p in runtime.glob("*.db") if not force)}
    result["failed"] += [f"{name}: refused, and its database has no other backup" for name in refused
                         if database_of(name) not in there]
    damaged, unchecked = unused_damage(core, source or machine(runtime))
    result["failed"] += damaged + ([bad_bundle] if bad_bundle else [])
    result["notes"] += unchecked + ([] if bad_bundle else unchecked_bundle(core, runtime))
    if (gone := missing_bundle(core)) and gone != bad_bundle:
        result["notes"].append(gone)
    sums = {"-".join(p.name.split("-")[1:-2]) for p in (core / "sums").glob("state-*.db.sha256")}
    for db_stem in sorted(sums - {*groups, *(p.stem for p in runtime.glob("*.db"))}):
        result["notes"] += not_here(core, db_stem)
    for db_stem, snaps in sorted(groups.items()):
        live = runtime / f"{db_stem}.db"
        if live.exists() and not force:
            result["kept_live"].append(live.name)
            continue
        own = [p for p in snaps if machine_of(p) == (source or machine(runtime))]
        if source and not own:
            result["failed"].append(f"{live.name}: no backup of it is from {source}")
            continue
        fd, tmp = tempfile.mkstemp(dir=runtime, suffix=".part")
        os.close(fd)
        try:
            damaged = []
            for newest in reversed(own or snaps):
                why = copy_problem(core, newest, tmp)
                if not why:
                    break
                damaged.append(f"{newest.name}: the snapshot is damaged: {why}. {LET_IT_SYNC}")
            else:
                result["failed"] += damaged
                if own and len(own) < len(snaps):
                    result["failed"].append(f"{live.name}: other machines have copies of it. `restore --from` and the "
                                            f"part of a name before its date takes one: {snaps[-1].name}")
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
            result["damaged"] += [f"{d} An older copy was taken instead: {newest.name}" for d in damaged]
            result["notes"] += not_here(core, db_stem, newest, machine_of(newest) if own else None)
            result["notes"] += not_checked(core, newest.name)
            result["notes"] += notes_on(newest, snaps, bool(own))
        except OSError as e:  # on Windows, a file another program has open
            result["failed"].append(f"{live.name}: {e.strerror}; close what is using it, or "
                                    "make room, and try again")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return result


def copy_problem(core, snap, tmp):
    """Copy a database's snapshot to `tmp`, and say why it can't be used, or None."""
    try:
        shutil.copyfile(snap, tmp)
    except OSError as e:
        if e.errno in (errno.ENOSPC, errno.EDQUOT, errno.EFBIG):  # that is no fault of the snapshot
            raise
        return f"it can't be read: {e.strerror}"
    return damage(core, snap, tmp) or (None if _is_sound_db(tmp) else "it is no whole database")


def not_here(core, db_stem, taken=None, name=None):
    """The copies of a database that were saved and aren't in the folder: those newer than the one that was
    taken, and of the machine `name` only, if there is one."""
    missing = []
    for p in (core / "sums").glob("state-*.db.sha256"):
        copy = Path(p.stem)  # state-<stem>-<host>-<ts>.db
        parts = copy.stem.split("-")
        if (len(parts) >= 4 and "-".join(parts[1:-2]) == db_stem and name in (None, parts[-2])
                and not date_problem(copy) and not (taken and parts[-1] <= taken.stem.rsplit("-", 1)[-1])
                and not (core / "state" / copy).exists()):
            missing.append(copy.name)
    return [f"{name} was saved {'later than the copy that was taken, ' if taken else ''}and isn't here. Let the folder "
            "finish syncing and try again. If it was moved out on purpose, remove its file in sums too"
            for name in sorted(missing)]


def unused_damage(core, name):
    """What `restore` doesn't use, and is damaged: the newest copy of each log, and the manifest. Then the
    copies of a log that there is nothing to compare with."""
    said, unchecked, logs = [], [], {}
    for p in sorted((core / "telemetry").glob("telemetry-*-*-*.jsonl"), key=lambda p: p.stem.rsplit("-", 1)[-1]):
        if not date_problem(p):
            logs.setdefault(p.name.split("-", 1)[1].rsplit("-", 2)[0], []).append(p)
    for copies in logs.values():
        copies = [p for p in copies if machine_of(p) == name] or copies
        if why := damage(core, copies[-1]):
            good = next((p.name for p in reversed(copies) if not damage(core, p)), "none")
            said.append(f"{copies[-1].name}: this copy of a log is damaged: {why}. {LET_IT_SYNC} "
                        f"The newest good one: {good}")
        else:
            unchecked += not_checked(core, copies[-1].name)
    return said + manifest_problem(core), unchecked


def manifest_problem(core):
    try:
        json.loads((core / "instance.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        pass  # there is none before the first complete snapshot
    except (OSError, ValueError) as e:
        return [f"instance.json: it is damaged: {e}. Nothing is restored from it, and the next complete snapshot "
                "writes a new one. Other files may not have synced either"]
    return []


def notes_on(taken, snaps, own):
    """Whose backup was taken, if it isn't this machine's, and which others may be newer."""
    def dated(p):
        return f"{p.name} ({time.strftime('%Y-%m-%d %H:%M UTC', time.strptime(p.stem[-16:], '%Y%m%dT%H%M%SZ'))})"
    ahead = taken.stem[-16:] > stamp()
    newest = {machine_of(p): p for p in snaps if ahead or p.stem[-16:] > taken.stem[-16:]}
    newest.pop(machine_of(taken), None)
    notes = [] if own else [f"this machine had no backup of its own. Taken: {dated(taken)}, from {machine_of(taken)}"]
    if ahead:
        notes.append(f"{dated(taken)} is dated ahead of this machine's clock, so others may be newer")
    if newest:
        notes.append(f"from other machines there is {', '.join(map(dated, newest.values()))}. To take one of those, "
                     "run `restore --force --from` and the part of its name before the date")
    return notes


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


def _is_cut(path):
    """SQLite reads the missing end of the last page as zeros, and finds nothing wrong. A missing page it sees."""
    with open(path, "rb") as f:
        page = int.from_bytes(f.read(18)[16:], "big")
    return not page or os.path.getsize(path) % (65536 if page == 1 else page) > 0


def _is_sound_db(path):
    if not _has_db_header(path) or _is_cut(path):  # SQLite itself calls an empty file "ok"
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
    with part_file(core) as tmp:
        Path(tmp).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        atomic_publish(tmp, core / "instance.json")


def handoff_write(core, src):
    text = Path(src).read_text(encoding="utf-8")
    with part_file(core / "handoffs") as tmp:
        Path(tmp).write_text(text, encoding="utf-8")
        while True:  # the date comes first, so that names sort by time, those from before with a date only too
            dest = core / "handoffs" / (
                f"next_session_handoff_{time.strftime('%Y_%m_%d_%H%M%SZ', time.gmtime())}_{host()}.md")
            try:  # to make the file is to take the name: of two at once, one fails
                os.close(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                break
            except FileExistsError:
                time.sleep(0.1)  # a second one in the same second waits for the next
        try:
            return publish_with_sum(core, tmp, dest)
        except OSError:
            dest.unlink()  # it is still empty
            raise


def handoff_read(core):
    for p in sorted((core / "handoffs").glob("next_session_handoff_*.md"), reverse=True):
        if not p.stat().st_size:  # its writer was stopped halfway, or it hasn't synced yet
            print(f"warn: {p.name} was skipped: it is empty", file=sys.stderr)
            continue
        date = re.match("next_session_handoff_([0-9]{4})_([0-9]{2})_([0-9]{2})(?:_([0-9]{6})Z)?", p.name)
        if date and not _date_problem(f"{date[1]}{date[2]}{date[3]}T{date[4] or '000000'}Z"):
            if why := damage(core, p):  # shown all the same: someone may have edited it
                print(f"warn: {p.name} may not be whole: {why}", file=sys.stderr)
            return p
        print(f"warn: {p.name} was skipped, and left where it is: that is no real date, or more than a day "
              "ahead of this machine's clock. If the clock is right and the note is good, put the right "
              "date in its name", file=sys.stderr)
    raise SystemExit("no handoffs in core")


def status(core, runtime):
    def listing(d, pat):
        return sorted(p.name for p in d.glob(pat))
    def problem(p):
        if p.suffix != ".db" or read_sum(core, p.name):
            return damage(core, p)
        with part_file(runtime) as tmp:
            return copy_problem(core, p, tmp)
    saved = [*sorted((core / "state").glob("state-*.db")), *sorted((core / "telemetry").glob("telemetry-*.jsonl"))]
    others, bad_bundle = [], check_bundle(core, runtime)[1]
    with contextlib.suppress(OSError):  # then the line above has said so
        others = bundles(core, runtime)
    return {
        "core": str(core),
        "runtime": str(runtime),
        "state_snapshots": listing(core / "state", "state-*.db"),
        "telemetry_snapshots": listing(core / "telemetry", "telemetry-*.jsonl"),
        "repo_bundle": listing(core / "repo", "*.bundle"),
        "handoffs": listing(core / "handoffs", "*.md"),
        "runtime_dbs": listing(runtime, "*.db"),
        "damaged": [*(f"{p.name}: {why}. {LET_IT_SYNC}" for p in saved if (why := problem(p))),
                    *([bad_bundle] if bad_bundle else []),
                    *(f"{p.name}: {why}. {LET_IT_SYNC}" for p in others[1:] if (why := bundle_problem(core, p))),
                    *manifest_problem(core)],
        "not_checked": [p.name for p in [*saved, *others] if not read_sum(core, p.name)],
    }


def main(argv):
    for stream in sys.stdout, sys.stderr:  # a pipe on Windows can't take every letter, and none is worth a crash
        with contextlib.suppress(AttributeError):
            stream.reconfigure(errors="replace")
    try:
        return run(argv)
    except OSError as e:
        raise SystemExit(f"error: stopped before the end: {e}. If that is about a folder, check that it can "
                         "be written to and has room, then run this again") from None


def save(core, runtime, argv, no_lock):
    repo = argv[argv.index("--repo") + 1] if "--repo" in argv else Path(__file__).resolve().parents[2]
    chosen = env_path("ELI_MEMORY_DB")  # a bad one stops here, before anything is saved
    known = not machine(runtime, make=True).endswith("_")
    saved, skipped = snapshot_dbs(core, runtime, chosen or runtime / OLD_MEMORY_DB.name)
    missing = missing_dbs(core, runtime, chosen, saved, skipped)
    if not known:
        missing.append(f"this machine's id could not be written to {runtime / 'machine-id'}, so its copies "
                       "could be taken for those of another one")
    dbs = list(saved.values())
    tel, bundle = [], None
    try:
        tel = snapshot_telemetry(core, runtime)
        with part_file(core) as tmp:  # so that the core alone is enough to set up a machine
            shutil.copyfile(Path(__file__).with_name("bootstrap.ps1"), tmp)
            atomic_publish(tmp, core / "bootstrap.ps1")
        if no_lock:
            raise RepoNotSaved(f"two snapshots can't be kept apart: {no_lock}")
        bundle = snapshot_repo(core, runtime, repo, with_stash="--with-stash" in argv[2:])
    except RepoNotSaved as e:
        missing.append(f"the repo was not backed up, and a bundle made earlier is left as it is: {e}")
    except OSError as e:
        missing.append(f"the log or the repo could not be backed up: {e}. Check that {runtime} and "
                       f"{core} can be written to and have room")
    if not missing:  # else the manifest keeps naming the last complete snapshot, which stays
        write_manifest(core, {"last_snapshot": {"dbs": dbs, "telemetry": tel, "bundle": bundle}})
        prune(core / "state", dbs, and_largest=True)
        prune(core / "telemetry", tel)
    sweep(core, runtime)
    print(json.dumps({"dbs": dbs, "telemetry": tel, "bundle": bundle, "missing": missing}, indent=2))
    for why in date_problems(core).values():
        print(f"warn: {why}", file=sys.stderr)
    for m in missing:
        print(f"error: BACKUP INCOMPLETE: {m}", file=sys.stderr)
    return 1 if missing else 0


def run(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd = argv[1]
    if any(a.startswith("--push") for a in argv[1:]):
        raise SystemExit(PUSH_REMOVED)
    core, runtime = core_dir(), runtime_dir()

    if cmd == "snapshot":
        with one_at_a_time(runtime) as no_lock:
            return save(core, runtime, argv, no_lock)
    elif cmd == "restore":
        source = argv[argv.index("--from") + 1] if "--from" in argv else None
        result = restore_state(core, runtime, force="--force" in argv[2:], source=source)
        print(json.dumps(result, indent=2))
        for why in result["refused"] + result["damaged"] + result["notes"]:
            print(f"warn: {why}", file=sys.stderr)
        return 1 if result["failed"] else 0
    elif cmd == "handoff" and "--write" in argv:
        print(handoff_write(core, argv[argv.index("--write") + 1]))
    elif cmd == "handoff" and "--read" in argv:
        print(handoff_read(core).read_text(encoding="utf-8", errors="replace"))
    elif cmd == "status":
        found = status(core, runtime)
        print(json.dumps(found, indent=2))
        for why in found["damaged"]:
            print(f"warn: {why}", file=sys.stderr)
        return 1 if found["damaged"] else 0
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
