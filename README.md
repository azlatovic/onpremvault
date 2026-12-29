# OnPremVault

**Open source on-prem backup for Microsoft 365.**

OnPremVault copies your Microsoft 365 mail, calendars, contacts and SharePoint documents
to your own disks — nightly, incrementally, in open formats you can read without
OnPremVault:

- mail as `.eml`, documents as the original files, calendars/contacts as JSON (+ `.ics`/`.vcf`)
- nothing is ever deleted from the archive; deletions in Microsoft 365 are only recorded
- full history per run, independent of the filesystem (ext4, XFS, ZFS, Btrfs, NFS)
- read-only access to Microsoft 365 through Microsoft Graph, with minimal permissions
- no secrets stored on the data disk; no telemetry

> **Status:** early development (phase 1). Not ready for production use.

## How it works

A worker container talks to Microsoft Graph with a certificate-based, read-only app
registration and writes to a data disk mounted as `/data`. A small SQLite index on a local
SSD speeds things up and can always be rebuilt from the data disk. An admin web UI
follows in phase 2.

See [`docs/concept-hr.md`](docs/concept-hr.md) (Croatian) for the full design and
[`docs/PHASE1.md`](docs/PHASE1.md) for the current plan.

## Development

Requires Python 3.13.

```bash
git clone https://github.com/azlatovic/onpremvault.git
cd onpremvault
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,web]"
opv --version
```

Run the same checks as CI before every commit:

```bash
ruff check
ruff format --check
pytest
```

Local settings for a test tenant go in `.env`:

```bash
cp .env.example .env
```

`opv` reads `OPV_*` environment variables and does not open `.env` itself. Load the file
into the current shell first:

```bash
set -a; . ./.env; set +a
opv check
```

`opv check` shows the certificate's expiry date, whether the app registration has the Graph
permissions that the enabled features (`OPV_FEATURES`) need, and whether a backup can write to
the archive. It needs an archive, so create one first:

```bash
opv init             # in the empty folder OPV_DATA_DIR; prints OPV_ARCHIVE_ID for .env
opv init --existing  # for an archive that has no ID yet, or has lost .system/install.json;
                     # restores the ID if a finished run records it
```

`opv` never writes to any other place. `backup`, `gc` and `reindex` stop with exit code 2 if:

- `OPV_DATA_DIR` is on the root filesystem, usually because the disk is not mounted
- the archive there is not `OPV_ARCHIVE_ID`, or it belongs to another tenant (without `--delete`,
  `gc` only warns about the tenant)
- a small test file cannot be written, synced and read back

`backup` also stops if less than `OPV_FREE_MIN` is free. If the disk fails during a backup, that
run stays unfinished, nothing is deleted, and the next one continues from there.

`opv backup` backs up mail, calendars and contacts of the mailboxes in `OPV_MAILBOXES` (`all`,
or a comma list of addresses) except those in `OPV_MAILBOX_EXCLUDE`. It downloads only what is
new, and ends with a summary per mailbox. The exit code is 0 if everything worked, 1 if it
finished with errors and 2 if there is no finished run. If it is interrupted, the next one
continues with what is already stored. In-Place Archive mailboxes are not backed up yet.

It also backs up the document libraries of the SharePoint sites in `OPV_SITES` (`all`, or a comma
list of site addresses) except those in `OPV_SITE_EXCLUDE`, with a summary per site. For mail or
SharePoint alone, list the features in `OPV_FEATURES`, for example `sharepoint` or
`mail,calendar,contacts,users`.

- The root site is included. Content type hub, search center and personal OneDrive sites are not.
- Each download is checked with the hash that SharePoint reports. SharePoint is known to change
  some Office files by itself, so that their hash never matches. Such a file is downloaded twice,
  stored anyway and marked with `hash_verified: false`; the summary counts it as "not verified".
- SharePoint reports no hash for the files of a OneNote notebook (`.one`, `.onetoc2`). They are
  stored like all others and counted as "OneNote parts".
- OneNote notebooks, shortcuts to other libraries and files that Microsoft marks as malware have no
  content to download. A small JSON file describes each of them ("no content" in the summary).
  The summary explains these three columns only when a run finds new items of that sort.
- Not backed up yet: SharePoint lists, versions from before the first backup, pages, permissions.

Deleting a mail in Outlook moves it to Deleted Items, which is backed up like any other
folder. It is recorded as deleted once it is gone from there too.

Commands for an existing archive (`OPV_DATA_DIR`, `OPV_INDEX_DIR`):

```bash
opv view 2026-12-22 /tmp/view   # build a folder with the state at the end of that day
opv reindex                     # rebuild the index from the archive and check all content
opv gc                          # report content that nothing refers to; deletes nothing
opv gc --delete                 # delete that content after a confirmation (--yes: do not ask)
```

Files in a view can be hardlinks to the archive. To edit them, build the view with
`OPV_HARDLINKS=off`.

Files in `store/` are written once and never renamed or replaced. A later version of an item is a
new file with the run and hash in its name, so the plain name is the oldest version; use
`opv view` to see the current state. The format is described in
[ADR 0001](docs/adr/0001-storage-format.md).

### Status page

`opv web` shows the history of backups on http://127.0.0.1:8080/: the state of every mailbox and
site, charts, free space, certificate and permissions. It can also start and stop a backup. It
needs a few more packages: `pip install -e ".[web]"`.

- It never writes to the archive; only the `opv backup` that it starts does.
- It shows names of mailboxes and sites and numbers, never subjects, senders or file names.
- It listens only on this computer, because there is no login yet. Any user of this computer can
  open it and press the buttons. From another computer, use port forwarding, for example in VS Code.
- A mailbox or site turns red after `OPV_STATUS_MAX_AGE_HOURS` (26) without a successful backup.

`opv backup` records every attempt in `OPV_STATE_DIR` (`~/.local/state/onpremvault`), also those
that fail before a run exists. The archive never depends on this file. If it is lost, the next
backup brings back the totals of all runs; numbers per mailbox and site are in the copies in
`.system/history/`.

All pages count like the summary of `opv backup`: an event or contact is one item, and its `.ics` or
`.vcf` file counts only in the size.

### Scheduled backups

For systemd, without root. The installed copy is separate from this folder, so changes here do not
affect scheduled backups:

```bash
deploy/systemd-user/install.sh          # install or update from main; or give a branch, tag, commit
systemctl --user enable --now opv-backup.timer     # hourly
systemctl --user enable --now opv-web.service      # the status page
sudo loginctl enable-linger "$USER"                # also run while nobody is logged in
systemctl --user stop opv-backup.timer             # pause; "start" resumes
```

Both read `.env` of this folder and then `~/.config/onpremvault/schedule.env`, whose settings win.
Scheduled backups include SharePoint like any other backup, so `.env` needs `OPV_SITES`.

`.env` is git-ignored and must never be committed. Keep the certificate's private key
outside the repository and outside `/data`.

## License

[MIT](LICENSE) © Aleksandar Zlatović

OnPremVault is not affiliated with or endorsed by Microsoft. Microsoft 365, Exchange
Online and SharePoint are trademarks of the Microsoft group of companies.
