# Phase 1 — Worker MVP

Goal: a containerised worker that backs up mail, calendar, contacts and SharePoint of a
tenant to `/data` using the storage model from `docs/concept-hr.md`
(`store/` + `runs/` manifests + `.system/`), runs on a schedule and can rebuild its
index from disk.

Done when: one week of nightly runs on the test tenant without errors, plus a successful
`opv reindex` and `opv view <date>` on the resulting archive.

Work through the milestones in order. Each milestone ends with passing tests and a commit.

## M1 — Skeleton

- `pyproject.toml` (package `onpremvault`, entry point `opv`), `src/` layout
- `ruff` + `pytest` configured, one smoke test
- GitHub Actions workflow: lint + tests on push and pull request
- `.env.example` with the `OPV_*` variables (no values)

**Accept:** `pip install -e .` works, `opv --version` prints the version, CI is green.

## M2 — Graph client

- Certificate auth with `msal`; thumbprint computed from `cert.pem`
- One client class: GET with paging, delta rounds, streaming downloads,
  429/5xx handling with `Retry-After`, exponential backoff, request timeouts
- Permission check: `opv check` lists configured features, the Graph permissions each
  needs, and whether the token actually has them (from the token's `roles` claim)
- A fake Graph server/fixture for tests (paging, delta, 429, 404, 410 resync)

**Accept:** unit tests cover paging, throttling and resync; `opv check` against the
test tenant shows the 5 granted permissions.

## M3 — Storage engine (most important, test-first)

Format: `docs/adr/0001-storage-format.md`.

- `store/` writer: temp file + atomic rename into a new name, read-only after write; a stored
  file is never renamed or replaced; new versions as new files with the run and hash in the
  name (`Plan.<run id>.<hash>.docx`)
- Run lifecycle: `runs/<YYYY-MM-DD_HHMM>/manifest.jsonl.gz`, `changes.jsonl`,
  optional `added/` (hardlinks only, no copies), `run.json` (makes the run finished)
- Group commit: content is durable on disk before its line is written to `changes.jsonl`
- One writer at a time (lock file)
- Deletions recorded, not executed
- SQLite index (tables `items`, `runs`, `delta`; valid-from/valid-to per item)
- `opv reindex`: rebuild the index from `store/` + `runs/` only
- `opv view <date> <target-dir>`: materialise the state at a date (hardlinks or copies)
- Run retention: daily 30, weekly 52, monthly forever; prunes manifests and
  `added/`; `run.json`, `changes.jsonl` and content are kept
- `opv gc`: reports content that no manifest and no change list references; `--delete`
  removes it after a confirmation and logs it in `.system/`
- `.system/`: `install.json`, `config/`, last 7 index copies (SQLite online backup);
  never secrets

**Accept:** tests prove: an item deleted in M365 stays in `store/` and disappears from
the next manifest; a changed file keeps its old version; `reindex` reproduces the same
index; `view` reproduces the state of an earlier run; works with hardlinks disabled;
a crash in the middle of a batch loses nothing already recorded; a mail moved between
folders is never recorded as deleted; pruning runs leaves `store/` and
the index untouched.

## M4 — Mail and PIM

- Recursive mail folders, per-folder delta with `Prefer: IdType="ImmutableId"`
- Download MIME (`/$value`) into `store/mail/...`; Croatian characters preserved
- Calendars, contacts as JSON + `.ics`/`.vcf`, one file per event, series or contact
- Mailbox list: explicit list or `all`, with exclusions (both need `User.Read.All`)
- `opv backup`: one run, with a summary per mailbox

**Accept:** the test tenant's mailbox and shared mailboxes back up fully;
a second run downloads nothing; a deleted mail is recorded as deleted.

## Data guard (between M4 and M5)

Never write to the wrong place, and fail loudly when the disk is missing, read-only or failing.

- Archive ID in `install.json`, expected ID in `OPV_ARCHIVE_ID`; tenant ID must match too
- `opv init` creates an archive, `opv init --existing` gives an ID to one without
- Before writing: mount check (`OPV_ALLOW_UNMOUNTED=1` skips it), write probe, free space
  (`OPV_FREE_WARN`, `OPV_FREE_MIN`), filesystem type and hardlink support in the log
- A disk error during a run stops it promptly: unfinished, nothing deleted, exit code 2
- `opv check` shows all of this next to the Graph permissions

**Accept:** tests prove: a missing or wrong ID, another tenant, an unmounted or read-only folder,
low space and an I/O error at any point all end with exit code 2 and an intact archive.

## M5 — SharePoint

- `OPV_SITES`: `all` (`getAllSites`) or a list of addresses, plus `OPV_SITE_EXCLUDE`. The root
  site is included; `contentTypeHub`, `search` and personal OneDrive sites are not
- Per-library delta; the folder tree is kept next to the delta link, because Graph reports neither
  paths nor the files of a renamed folder
- Changes are recognised by quickXorHash; every download is checked with it. A file that still
  differs after a second download is stored and marked `hash_verified: false`. Parts of OneNote
  notebooks never have a hash and are counted separately
- Large files go directly to the data disk and continue after an interruption within a run
- Notebooks, shortcuts and files marked as malware: a JSON note instead of content

**Accept:** nested folders, Croatian file names, a 100+ MB file and a modified file
(old version kept) all handled; second run downloads nothing; renamed and moved files change
only their path; deleted files and folders are recorded as deleted.

## M5b — SharePoint lists

- Lists that are not document libraries, exported as JSON. A separate milestone right after M5,
  because lists need their own change tracking, column handling and file layout (ADR first).

## Status page (between M5 and M6)

- `opv web`: overview per mailbox and site, history with charts, run detail, system values, and a
  button to run or stop a backup. Optional extra `web` (Starlette, uvicorn, Jinja2)
- Every attempt of `opv backup` is recorded in a local SQLite file outside `/data`; a copy goes to
  `.system/history/` (newest 7). `--recover` (later) restores it; no backup ever needs it
- Counts only, no names of items
- `deploy/systemd-user/`: hourly backup with a systemd user timer, installed from a given commit

**Accept:** every attempt is visible, also failed ones; a stopped backup continues in the next one;
the page never writes to the archive.

## M6-lite — First installable version

- `deploy/proxmox/`: `install.sh` on the host creates an unprivileged Debian 13 container (LXC) with
  the data folder as a bind mount; `setup.sh` inside installs and upgrades. Nightly backup, weekly
  `opv gc` (report only), `opv notify` every 10 minutes, `opv web`
- Login for the status page: one local administrator, `opv web-password`, scrypt hash. TOTP comes
  with the admin UI
- The status page for the LAN: HTTPS with its own certificate, only from allowed networks
  (`OPV_WEB_ALLOW`), known host names, login limits per address. An SSH tunnel is optional
- Mails about problems, one per problem; the mail server is set on the settings page

**Accept (on a test server):** dry run, installation, first backup, test mail, one provoked failure
with exactly one mail, upgrade by running the installer again, restart of the host.

The packages of an installation are locked with hashes since M7a.

## M7 — Separate admin and workers, several tenants

Four parts, each accepted on the test server before the next one.

- **M7a, groundwork:** `requirements.lock` with versions and hashes, written by
  `tools/lock_requirements.py`; the kind of problem for every failed backup; a regular check of
  sign-in and permissions; mails that say what kind of problem it is, with a label for the tenant and
  optionally without the names of mailboxes and sites
- **M7b:** an API of the worker (ADR 0002), which the admin uses for everything it shows and does
- **M7c:** the installer creates admin and worker in two containers, and splits an existing one
- **M7d:** adding tenants: lookup of the tenant ID, a PowerShell script per tenant, settings per tenant

**Accept M7a:** the upgrade keeps everything; a wrong client ID causes exactly one mail, which says that
the sign-in failed, and one when it is solved.

**Accept M7b:** the upgrade keeps history, password, settings and mails; the page shows everything through
the worker; a scheduled backup cannot be stopped from the page; with the page off, the scheduled backup
runs; a worker that is off causes one mail, and one when it is solved; a change of settings is in
`.system/settings-changes.jsonl`, and is refused while they are locked.

**Accept M7c:** the upgrade makes a Proxmox backup and splits the container; history, password and mail
settings are in the admin, and nothing in the archive has changed; the admin has no key and no archive; a
second run upgrades both; both come back after a restart of the host; a backup runs while the admin is off.

**Accept M7d:** a second tenant is added with the command from the page and has its own container,
folder and key; without a client ID there is no backup and no mail; the link works once; the script
creates an app, and keeps the certificates of one that exists; the client ID is entered on the page and
the first backup runs; the first tenant is not affected.

## OneDrive (after M7d)

- Feature `onedrive`, off by default: `OPV_ONEDRIVES` (`all` or a list) and `OPV_ONEDRIVE_EXCLUDE`, also on
  the page. Same library code as SharePoint; files in `onedrive/<address>/`
- Permission `Sites.Read.All`. If Microsoft refuses it for all users, `opv check`, the backup and the
  page ask for `Files.Read.All`, and the script adds it
- `opv check` and the page name missing permissions; running the script again with `-ClientId` adds them
- Sizes per user before turning it on (`opv onedrive-sizes`, or on the page)

- Locked OneDrives and sites (HTTP 423) keep their last state; not an error, one mail when it starts and
  one when it is solved

**Accept:** the sizes are shown while it is off; a chosen OneDrive is backed up, and a second run
downloads nothing; changed, moved and deleted files as in M5; nothing is stored twice; a permission that
is missing is named, and running the script again adds it.

## M6 — Running it

- Config: one file in `/config` + environment variables; validation with clear errors.
  `OPV_ARCHIVE_ID` moves there; `--recover` reads it from the disk
- Worker container: Dockerfile (Debian 13 slim + Python 3.13), non-root user,
  internal scheduler (`SCHEDULE=01:30`), lock against overlapping runs
- `deploy/docker-compose.yml` with `/data`, `/config`, `/secrets`, index volume
- `opv status` (last run, errors, certificate expiry; from the same history as the status page), `logs/last-run.json`,
  non-zero exit code on errors

**Accept:** `docker compose up -d` in `opv-dev` runs nightly backups to `/data/dev`.

## Removing a tenant (after M7d)

- `install.sh --remove-worker ID`: refuses during a backup, disconnects the worker from the admin, and
  deletes only its container. The page shows the command and cannot remove anything itself
- The archive stays, unless `--delete-archive` is used and the start of its ID is typed. Links are never
  followed out of its folder
- Shows the certificate to remove from the app and the Proxmox backups that contain the key

**Accept:** `--dry-run` changes nothing; a running backup is refused; after the removal there are no mails
about this worker, the other workers and the admin go on; the archive can be used by a new worker.

## M8 — Export (ADR 0003)

- Mail as ZIP with `.eml` files or with one MBOX per folder, calendars and contacts as `.ics` and `.vcf`,
  files of SharePoint and OneDrive as ZIP; as of a date, and for mail also everything ever archived
- On the page, only for workers with `OPV_WORKER_EXPORTS=1`; `opv export` inside the worker
- Password for every export, one mail for every export, and a record in the archive of what has left it
- Only an export whose saved file was confirmed with its SHA-256 counts as exported

**Accept:** off after the upgrade, and the page says how to turn it on; a mailbox as MBOX opens in
Thunderbird with the same number of mails per folder; a library as of an earlier date has the files of that
date; a download that was interrupted continues; a wrong hash is refused and the right one removes the file
from the server; one mail per export; `opv reindex` reports no problem.

## Later

- To Do tasks as JSON (feature `todo`, off by default). Needs `Tasks.Read.All`.
- After M5: optional feature `sizing` (off by default) with the command `opv estimate`,
  which estimates the backup size from Graph usage reports. Needs `Reports.Read.All`.
- TOTP as a second factor for the login of the status page.

## Not in phase 1

Admin UI (except the status page), restore to M365, PST export (M9), recover script for Proxmox,
online archive mailbox, second-copy replication.
