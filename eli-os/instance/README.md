# Eli OS — Survivable Instance (OneDrive-resident)

A full working instance whose durable core lives **inside OneDrive**, so the
instance survives anything that kills a machine: reinstall, disk loss, a
reclaimed cloud container, or a wiped `.claude` folder. Any machine that can
sign in to OneDrive can rebuild the running instance from the synced folder
alone.

The design splits the instance into two halves:

| Half | Lives | Property |
|---|---|---|
| **Durable core** | `<OneDrive>\DominionLabs\eli-instance\` | Only atomic, whole-file artifacts: state snapshots, a repo bundle, handoffs, config. Survives everything. |
| **Local runtime** | `%LOCALAPPDATA%\EliOS\` (never synced) | Hot SQLite DBs, telemetry JSONL, the running gateway. Disposable — rebuilt from the core by `bootstrap.ps1`. |

## The two rules

1. **Nothing hot in the synced folder.** OneDrive syncs files while they are
   being written; a live SQLite DB (or its `-wal`) synced mid-transaction
   produces torn copies and `-conflict` files. Databases and telemetry run in
   the local runtime dir and reach OneDrive only as **snapshots** — single
   consistent files produced by `VACUUM INTO` and moved into place with an
   atomic rename.
2. **Everything in the synced folder is atomic and stamped.** Writes go to a
   temp name then `os.replace()` — OneDrive never sees a half-written file.
   Snapshot names carry `<host>-<utc-timestamp>` so two machines can never
   collide on the same filename; last-N are kept per host, and OneDrive's own
   30-day version history backs even that. The largest backup of each database
   from each host is kept too, in case a lost one was started again from nothing.

## Layout of the durable core

```text
<OneDrive>\DominionLabs\eli-instance\
├── state\        state-<host>-<ts>.db      ← VACUUM INTO snapshots (memory stores)
├── telemetry\    telemetry-<host>-<ts>.jsonl  ← rotated telemetry copies
├── repo\         eli.bundle                ← git bundle: the whole repo, one file
├── handoffs\     next_session_handoff_<date>.md  ← session handoffs (newest wins)
└── instance.json                            ← manifest: ports, paths, versions
```

## Lifecycle

```text
snapshot.py snapshot   local runtime ──VACUUM INTO / bundle / rename──▶ OneDrive core
bootstrap.ps1          OneDrive core ──unbundle / restore newest ─────▶ fresh machine
snapshot.py handoff    writes handoffs\next_session_handoff_<date>.md
```

- **`snapshot.py`** (stdlib-only) does every write into the core:
  `snapshot` (DBs + telemetry + repo bundle, with per-host pruning),
  `restore` (newest snapshot → local runtime), `handoff` (write/read
  handoffs). `restore` never replaces a database that is already there. To go
  back to a snapshot on purpose, stop whatever uses the database and run
  `restore --force`: the old files are copied to a `replaced-…` folder first.
  Run `snapshot` from a scheduled task, a BRA.Y.AI service hook, or by hand.
- **`snapshot` exits 1 when the memory database isn't among what it saved, or
  another database couldn't be saved.** It says why on stderr (`BACKUP INCOMPLETE`)
  and under `missing`. What it can reach is still saved, no older snapshot is
  removed, and `instance.json` keeps naming the last complete one. Only a complete
  snapshot tidies up, so until the cause is fixed the copies pile up. Let a
  scheduled job report a non-zero exit. The cases:
  - *New machine:* there is no database until something uses the memory store.
    Run `bootstrap.ps1` or `restore` first if the core holds older snapshots. If
    it holds none, start an empty database: in `eli-os/memory`, run
    `python3 -c "import memory; memory.connect()"` (`python` on Windows).
  - *Old place:* until 2027-01-01 the database was `memory\eli_memory.db` inside
    the repo. `memory.py` won't open or replace it there. Stop what uses it, then
    move it to the runtime folder, with any `-wal` and `-shm` file beside it.
  - *Log left behind:* if only the `.db` was moved, the newest memory is still in
    `memory\eli_memory.db-wal`. Both programs stop until that file is moved too.
    Stop what uses the database and copy both files somewhere safe. If nothing was
    written since the move, put the log beside the database, with the same name and
    `-wal` at the end. If something was, or you can't tell, don't: it no longer fits
    and could damage the database. Move it to the safe place instead. Both programs
    then run again, without what only that log holds.
  - *Empty:* a database file without any table is not a backup. Nor is a memory
    database that has its tables but no rows, when its newest backup, from any
    machine, has some or can't be read.
    - If it should hold data, stop what uses it, move it away and run `restore`. If
      `restore` calls that backup damaged, move the backup out of `state\` and run
      it again: it then takes the next one.
    - If it was emptied on purpose, move its older backups, from every machine, out
      of `state\`. The next snapshot then saves the empty one.
    - If you only use short-term memory, a finished task can leave no rows, and you
      may see this until a row exists again. There is nothing to fix.
  - *`ELI_MEMORY_DB`:* a database kept outside the runtime folder isn't backed up.
    Set the variable for the scheduled job too, or `snapshot` can't tell you.
- **`ELI_RUNTIME` and `ELI_MEMORY_DB` must be full paths** (`~` is allowed).
  `snapshot.py` and `memory.py` refuse any other, `:memory:` included, and save
  nothing: a relative path is a different place in every folder. Code that wants a
  store it doesn't keep calls `connect(":memory:")`.
- **`bootstrap.ps1`** is the survivability proof: on a brand-new Windows
  machine with OneDrive signed in and Python installed, it locates the core
  (`$env:OneDrive`), clones the repo from `repo\eli.bundle` (GitHub is the
  fallback, not the requirement), restores the newest state snapshot into
  `%LOCALAPPDATA%\EliOS\`, and starts the gateway on `127.0.0.1:8484`. One
  script, zero other prerequisites.

## The handoff loop (why this exists)

A session handoff written only to `C:\Users\<user>\.claude\projects\...` is
invisible to every other machine and every cloud session — it dies with the
box. Written to `handoffs\` in the core it syncs to every machine. Cloud
containers can't mount OneDrive, so for those commit that one file to a
**private** repo with plain git.

**Never push a handoff from or to this repo: it is a public website.** The old
`handoff --push` staged every loose file here and pushed it, so it was taken out
on 2027-01-01 and now refuses. Copies of `snapshot.py` from before that date
still do it. Update them before running any `handoff` command.

## Acceptance (survivability check)

- Wipe test: on a machine that has never seen the project, sign in to
  OneDrive → run `bootstrap.ps1` → `curl 127.0.0.1:8484/healthz` returns the
  policy version, and the memory store contains the last snapshot's data.
- Conflict test: snapshot from two hosts in the same minute → two distinct
  files, no `-conflict` copies, `restore` picks the newest by timestamp.
- Handoff test: `snapshot.py handoff --read` on machine B returns what
  machine A wrote, byte-identical.

## Headless / Linux transport: rclone

On machines without the OneDrive client (VPS, Termux, the home box running
headless), the same core is reachable via rclone — and this matches the
transport the ecosystem's existing continuance automation already uses
(`rclone` → an `onedrive:` remote). After `rclone config` once:

```sh
rclone copy "$ELI_RUNTIME_SNAPSHOTS" onedrive:DominionLabs/eli-instance/state
rclone copy onedrive:DominionLabs/eli-instance/handoffs /tmp/handoffs
```

`snapshot.py` doesn't care how the core folder syncs — client, rclone, or
both — because every artifact is a whole, stamped, atomically-renamed file.

## Explicit non-goals

- OneDrive does not run anything; there is no "execution in the cloud drive."
- No secrets in the core: `ANTHROPIC_API_KEY` and keystores stay in local env
  files / OS keychains. The core must be safe if the OneDrive account is
  shared or synced to a family PC. That is not true of conversations yet: the
  memory snapshots hold them in plain text, so don't share the folder.
