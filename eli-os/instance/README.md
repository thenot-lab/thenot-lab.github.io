# Eli OS — Survivable Instance (OneDrive-resident)

A full working instance whose durable core lives **inside OneDrive**, so the
instance survives anything that kills a machine: reinstall, disk loss, a
reclaimed cloud container, or a wiped `.claude` folder. Any machine that can
sign in to OneDrive can rebuild the running instance from the synced folder
alone.

**The durable core is private.** It holds the memory as plain text, the log, the
handoffs, and every branch of the repo, work that was never pushed included. Keep it
in an encrypted place that only you can open, and don't share the folder or the
OneDrive account. Setting up a machine runs code from it, so let nobody else write there.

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
   temp name then `os.replace()`, so no name that counts ever holds a half-written file here.
   What another machine has received may still be half a file: see *A copy that isn't whole* below.
   Snapshot names carry `<host>-<utc-timestamp>` so two machines can never
   collide on the same filename; last-N are kept per host, and OneDrive's own
   30-day version history backs even that. The largest backup of each database
   from each host is kept too, and the largest whole one, in case a lost one was started again
   from nothing.

## Layout of the durable core

```text
<OneDrive>\DominionLabs\eli-instance\
├── state\        state-<database>-<host>-<ts>.db  ← VACUUM INTO snapshots (memory stores)
├── telemetry\    telemetry-<log>-<host>-<ts>.jsonl  ← rotated telemetry copies
├── repo\         eli-<host>.bundle  ← git bundle: HEAD and every branch, one per machine
├── handoffs\     next_session_handoff_<date>_<time>_<host>.md  ← session handoffs (newest wins)
├── sums\         <file>.sha256  ← size and SHA-256 of each copy, bundle and note
├── bootstrap.ps1                            ← sets up a new machine; copied with each snapshot
└── instance.json                            ← manifest: ports, paths, versions
```

In the first three, `<host>` is the machine's name and a random id, like `mybox_1a2b3c`. The id
is in `machine-id` in the local runtime, so two machines with one name, as Windows and WSL
have, never push out each other's copies. Of the name only plain letters and digits are kept.

## Lifecycle

```text
snapshot.py snapshot   local runtime ──VACUUM INTO / bundle / rename──▶ OneDrive core
bootstrap.ps1          OneDrive core ──unbundle / restore newest ─────▶ fresh machine
snapshot.py handoff    writes handoffs\next_session_handoff_<date>_<time>_<host>.md
```

- **`snapshot.py`** (stdlib-only) does every write into the core:
  `snapshot` (DBs + telemetry + repo bundle, with per-host pruning),
  `restore` (newest snapshot → local runtime), `handoff` (write/read
  handoffs). `restore` takes this machine's newest snapshot, or the newest of all
  if it has none, and then says whose. It names newer ones from other machines;
  `--from <host>` takes one of those. It never replaces a database that is already
  there. To go back to a snapshot on purpose, stop whatever uses the database and run
  `restore --force`: the old files are copied to a `replaced-…` folder first.
  Run `snapshot` from a scheduled task, a BRA.Y.AI service hook, or by hand.
- **Each machine has a bundle of its own**, `eli-<host>.bundle`, with HEAD, the local
  branches and the remote ones. Tags are not in it, nor commits that are on no branch in
  another worktree: give those a branch. `snapshot --with-stash` adds the newest stash. The
  next plain `snapshot` makes a bundle without it. To get a stash back:
  `git fetch <bundle> refs/stash:refs/heads/from-stash`.
  - A bundle is never overwritten while it holds a commit that the repo doesn't have, as
    after the repo was deleted and cloned again. It is put aside as `eli-<host>_<ts>.bundle`,
    and `snapshot` says so. Remove that one once you have all you need from it.
  - `bootstrap.ps1` takes this machine's bundle, or else the newest with its name, or else
    the newest. If that can't be cloned, it tries the next, and GitHub last. It lists
    those it didn't use.
  - A new clone gets every branch in the bundle, and `origin` is GitHub. In a repo that is
    already there the branches go beside its own, as `bundle/<bundle name>/<branch>`. Running
    it again deletes and replaces none of them.
  - For a branch that is only in another bundle:
    `git fetch --no-prune <bundle> "refs/heads/*:refs/remotes/bundle/<bundle name>/*"`.
- **The bundle's fingerprint stays outside the core.** `snapshot` writes its SHA-256 to
  `eli-<host>.bundle.sha256` in the local runtime. `bootstrap.ps1` compares the two before
  it uses the bundle, and `restore` reports the same, with the bundle's SHA-256, under
  `bundle`:
  - *no fingerprint here*, as on a new machine, or one that can't be read: it says "not
    checked" and goes on. Compare the SHA-256 it shows with the one in the file of that
    name on the machine that made the bundle.
  - *damaged*, as when it was cut short: `restore` names the next good one and exits 1, after
    restoring the databases. It compares the size and SHA-256 in `sums\`. A bundle from an older
    `snapshot.py` has none there, but it ends in a checksum of its own, which covers all of it but
    the list of branches. An older `snapshot.py` that saves over a newer one's bundle leaves the
    wrong sum beside it, so update every copy of it on a machine.
    While a new bundle syncs, another machine can see it beside the old sum and call it damaged for
    that while.
  - While a new bundle takes the place of the old one the file holds both fingerprints, so that
    one of them fits whenever it is stopped.
  - *changed*: the bundle isn't used, and the next one is tried. `restore` exits 1. If the machine
    that made it has the new SHA-256 in its file, copy that file here and run it again.
- **A copy that isn't whole is not restored.** A sync that stops halfway, or a disk fault, can
  leave a file that looks fine. `snapshot` keeps the size and SHA-256 of each copy in `sums\`, and
  `restore` compares them before it touches what is in the local runtime:
  - *A damaged database copy*, or one that can't be read, is left out. The next older one is
    taken, and it says which. If none is whole it exits 1, and that database stays as it is.
  - *A newer copy that hasn't arrived yet* is named, when its sum has: this machine's, or anyone's
    if this machine has no copy. Once you move a copy out of `state\`, remove its file in `sums\` too.
  - *A damaged log copy or `instance.json`* is named, and it exits 1 after restoring what it can.
    `restore` uses neither, but the rest of the folder may not have synced either.
  - *A copy without a sum*, from an older `snapshot.py` or not synced yet, is judged by what is in
    it, and `restore` says so. A missing end is noticed there, a changed byte isn't.
  - `status` compares every database and log copy, looks at every bundle, lists the damaged ones
    under `damaged`, and then exits 1. Copies without a sum are under `not_checked` as well.
  - `handoff --read` shows a note that was changed since, and says so: you may have edited it.
  - The sums show accidents. They are no proof against someone who can change the folder.
- **A run that was killed leaves half-written files**, named `tmp….part`, and never takes one for a
  backup. The next `snapshot` removes those that are more than a day old.
- **A snapshot's date must be real.** One that can't be read, or is more than a day
  ahead of this machine's clock, is refused: `restore` takes the next one, and exits 1
  if there is none. Both commands name it on stderr. It is never removed, and no other
  snapshot is removed because of it. If the clock is right and the file is good, put the
  right date in its name. Something after the date, like `-LAPTOP` or ` (1)`, is how sync
  programs name a conflict copy: compare it with the other one, then move it out of the
  folder. `handoff --read` also skips a note dated more than a day ahead, and says so.
- **A clock that was fast for a while does no harm to later snapshots.** One dated after
  the snapshot just made is never removed, and doesn't count as one of the newest.
- **On systems with file modes**, new folders, databases and snapshots can be opened by
  their owner only. Those already there keep their mode: `chmod -R go= <folder>` once
  does the same for them.
- **`snapshot` exits 1 when the memory database isn't among what it saved, or another
  database, the log or the repo couldn't be saved.** It says why on
  stderr (`BACKUP INCOMPLETE`) and under `missing`. What it can reach is still saved,
  no older snapshot is removed, and `instance.json` keeps naming the last complete
  one. Only a complete snapshot tidies up, so until the cause is fixed the copies pile
  up. Let a scheduled job report a non-zero exit. The cases:
  - *New machine:* there is no database until something uses the memory store.
    Run `bootstrap.ps1` or `restore` first if the core holds older snapshots. If
    it holds only ones with a date that can't be trusted, `snapshot` names them: put
    those right first. If it holds none, start an empty database: in `eli-os/memory`, run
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
    - If it should hold data, stop what uses it, move it away and run `restore`.
    - If it was emptied on purpose, move its older backups, from every machine, out
      of `state\`. The next snapshot then saves the empty one.
    - If you only use short-term memory, a finished task can leave no rows, and you
      may see this until a row exists again. There is nothing to fix.
  - *Repo:* `--repo` is no git repo or has no commit yet, git can't bundle it, or it is a
    shallow clone: run `git fetch --unshallow` in that one. The older bundle is kept.
  - *`ELI_MEMORY_DB`:* a database kept outside the runtime folder isn't backed up.
    Set the variable for the scheduled job too, or `snapshot` can't tell you.
- **`ELI_RUNTIME` and `ELI_MEMORY_DB` must be full paths** (`~` is allowed).
  `snapshot.py` and `memory.py` refuse any other, `:memory:` included, and save
  nothing: a relative path is a different place in every folder. Code that wants a
  store it doesn't keep calls `connect(":memory:")`.
- **`bootstrap.ps1`** is the survivability proof: on a brand-new Windows
  machine with OneDrive signed in and Python installed, it locates the core
  (`$env:OneDrive`), clones the repo from a bundle in `repo\` (GitHub is the
  fallback, not the requirement), restores the newest state snapshot into
  `%LOCALAPPDATA%\EliOS\`, and starts the gateway on `127.0.0.1:8484`. One
  script, zero other prerequisites.

### Updating an existing install

1. In the repo in the local runtime, run `git remote set-url origin
   https://github.com/thenot-lab/thenot-lab.github.io`, then `git pull origin main`.
2. Run `snapshot.py snapshot`. From then on names carry the machine's id.
3. Older names keep working, but nothing tidies them up. Remove them once the new ones are there.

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
  OneDrive → run `bootstrap.ps1` from the core → `curl 127.0.0.1:8484/healthz` returns the
  policy version, and the memory store contains the last snapshot's data.
- Conflict test: snapshot from two hosts in the same minute → two distinct
  files, no `-conflict` copies, `restore` on a third one picks the newest
  by timestamp.
- Handoff test: `snapshot.py handoff --read` on machine B returns what
  machine A wrote, byte-identical.

## Headless / Linux transport: rclone

On machines without the OneDrive client (VPS, Termux, the home box running
headless), the same core is reachable via rclone — and this matches the
transport the ecosystem's existing continuance automation already uses
(`rclone` → an `onedrive:` remote). After `rclone config` once:

```sh
rclone copy "$ELI_RUNTIME_SNAPSHOTS" onedrive:DominionLabs/eli-instance/state
rclone copy "$ELI_CORE/sums" onedrive:DominionLabs/eli-instance/sums
rclone copy onedrive:DominionLabs/eli-instance/handoffs /tmp/handoffs
```

`snapshot.py` doesn't care how the core folder syncs — client, rclone, or
both — because every artifact is a whole, stamped, atomically-renamed file.

## Explicit non-goals

- OneDrive does not run anything; there is no "execution in the cloud drive."
- No secrets in the core: `ANTHROPIC_API_KEY` and keystores stay in local env
  files / OS keychains.
- Encryption is the job of the place the core is kept in, not of `snapshot.py`: see the top.
