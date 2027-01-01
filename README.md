# OnPremVault

**Open source on-prem backup for Microsoft 365.**

OnPremVault copies your Microsoft 365 mail, calendars, contacts, SharePoint and OneDrive documents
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
SSD speeds things up and can always be rebuilt from the data disk. A status page shows how
backups went; the full admin web UI follows in phase 2.

See [`docs/concept-hr.md`](docs/concept-hr.md) (Croatian) for the full design and
[`docs/PHASE1.md`](docs/PHASE1.md) for the current plan.

## Installation on Proxmox

For a first test server; needs Proxmox VE 8 or newer and a data disk that is mounted on the host.
Read both scripts in [`deploy/proxmox/`](deploy/proxmox) first, because the first one runs as root
on the host:

```bash
git clone https://github.com/azlatovic/onpremvault.git && cd onpremvault/deploy/proxmox
./install.sh --dry-run --data /mnt/backup/onpremvault   # shows every step, changes nothing
./install.sh --data /mnt/backup/onpremvault             # asks for the rest
```

- It creates two unprivileged Debian 13 containers with the time zone of the host:
  - the **admin** (100, or `--admin-ctid`) with the status page and the mails. It has no access to the
    archive and no key for Microsoft 365.
  - a **worker** (the first free number from 101) with the archive, the key and the nightly backup. It
    backs up on schedule also while the admin is off.
- The data folder must be new, empty or an existing archive of the same container user. A folder with
  content is never changed; an existing archive is used only after you confirm its ID.
- **Another archive** gets a worker of its own: run it again with another `--data` folder. Every further
  worker starts its backup 30 minutes later (`--backup-time` changes it).
- **The addresses must stay the same**, because a worker answers only the address of the admin. Use
  `--ip` and `--admin-ip`, or reserve the addresses on your router; the script shows the MAC addresses.
  After a change, run the script again: it repairs the connection.
- The key is created inside the worker and stays there (`/var/lib/onpremvault/secrets`). The certificate
  belongs into an app in Microsoft Entra; see "Connecting a tenant" below.
- The status page is at `https://<address of the admin>:8443/`, only for the networks in `--web-allow`
  (default: the network of the container). Its certificate is signed by itself and valid for ten years,
  so the browser warns the first time; the script shows the fingerprint to compare. To use your own,
  replace `web-cert.pem` (with its chain) and `web-key.pem` in the secrets folder of the admin, owned by
  `opv`, and restart `opv-web`. If the page is opened with another name than the host name, add it to
  `OPV_WEB_HOSTS`.
- SSH is off. With `--ssh-key FILE`, one user can open a tunnel to the status page and do nothing else:
  `ssh -N -L 8443:127.0.0.1:8443 tunnel@<address>`. For a shell, use `pct enter <ID>` on the host.
- Security updates of Debian are installed every day. OnPremVault itself changes only when you run
  `install.sh` again.

**Connecting a tenant:**

1. The installer asks for a domain of the tenant and looks up the tenant ID at Microsoft, without signing
   in. Leave the client ID empty if there is no app yet: the worker then waits, without backups and
   without mails.
2. At the end it shows a link to a PowerShell script. The link works once, for one hour, and only from the
   allowed networks. The script is also on the page, under Settings > Microsoft 365.
3. Run the script on a Windows computer, as the page shows, and sign in as an administrator of the tenant.
   It creates the app with the certificate and only the read permissions that are needed. With `-ClientId`
   it adds the certificate and missing permissions to an app that exists, keeps its other certificates,
   and only reports permissions that are not needed. The script contains no secret, and its SHA-256 is on the page.
4. Enter the client ID that it shows on the page. It is saved only if signing in works.

What is backed up can be changed on the same page. **For another tenant**, "Add tenant" on the page shows
the command for the Proxmox host, or run `install.sh --new` there. Every tenant has its own container, key,
app and archive.

**Removing a tenant:** "Remove tenant" on the page shows the command for the Proxmox host. It is
`install.sh --remove-worker ID`, with the number of the container or the ID of its archive. Use `--dry-run`
to see everything first.

- It refuses while a backup of this worker runs. It then makes the admin forget the worker and deletes only
  that container.
- The archive stays in its folder, and `install.sh --data FOLDER` can use it again. Only `--delete-archive`
  deletes it, after you have typed the first 8 characters of its ID.
- It shows the thumbprint of the certificate to remove from the app in Microsoft Entra, and the Proxmox
  backups of the container. They stay and contain its key.

**What to back up yourself:**

- **Admin:** set up a scheduled Proxmox backup (vzdump) of its container. It covers everything the admin
  has: settings, passwords and history. Store it safely, because it contains the passwords.
- **Worker:** its archive is **not** part of Proxmox backups and needs a second copy of its own.

Run `install.sh` again to upgrade everything, first the workers and then the admin, with `--ref` for
another version. A worker with a running backup is skipped. If the new version does not start in a
container, the previous one comes back there. Settings are in `/etc/onpremvault/opv.env` of each
container; `opv` there always uses them and its own user.

**From one container to two:** older installations have everything in one container. The next run of
`install.sh` upgrades it, makes it the worker, and moves page, mails, passwords and history to a new
admin container. The page gets a new address. The archive is not touched. Before that, the script makes a
protected Proxmox backup of the container, because afterwards older versions cannot be installed any
more. If the split fails, page and mails are back in the old container. To go back later, stop the admin
and restore that backup: `pct stop 101 && pct restore 101 <backup> --force --storage <storage>`; the
archive stays where it is.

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

Installations and CI use exactly the packages in `requirements.lock`, each checked with its hash. After
changing the dependencies in `pyproject.toml`, or to get newer versions, write it again with
`python tools/lock_requirements.py`, read the difference and commit it.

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

**OneDrive** is off by default. To back it up, add `onedrive` to the features and choose the users in
`OPV_ONEDRIVES` (`all`, or a comma list of addresses), except those in `OPV_ONEDRIVE_EXCLUDE`.

- `opv onedrive-sizes`, or "Show OneDrive sizes" on the page, shows how much space each one uses now.
  Look at it first: the sum can be larger than everything else together.
- The files are in `onedrive/<address>/` and are treated like those of a SharePoint library. OneDrive
  sites are never part of the SharePoint backup, so nothing is stored twice.
- With `all`, users without a OneDrive are left out. A listed user without one is an error.
- A OneDrive can be locked in Microsoft 365, for example because its user was blocked or has left. That
  is not an error: its last state stays in the archive, the page shows "Locked in Microsoft 365", and there
  is one mail when it starts and one when it is solved. Locked SharePoint sites are treated the same way.
- If a user is deleted or no longer chosen, the last state stays in the archive.
- It needs `Sites.Read.All`, as SharePoint does. Microsoft's documentation does not promise that this is
  enough for OneDrive. If Microsoft refuses it one day, `opv check` and the page say that
  `Files.Read.All` is needed.

**If a permission is missing**, `opv check` and the page name it. Download the script on the page again and
run it with `-ClientId`: it adds and approves what the chosen features need, and removes nothing.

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

The page knows about backups only what a **worker** tells it. `opv worker` runs beside each archive and
answers on https://127.0.0.1:8444/. Connect them once:

```bash
opv worker                       # in one terminal, or as a service
opv worker-token | opv pair      # gives the page address, certificate and token of the worker
opv workers                      # does it answer?
```

- Scheduled backups need neither the worker nor the page. If the page is off, they go on.
- The page can stop only a backup that it has started itself, and not when a scheduled one relies on it.
- `opv worker-token` creates a new token every time; the old one is invalid at once.
- The rules between both, and what an attacker could do, are in [ADR 0002](docs/adr/0002-worker-api.md).

- It has no access to the archive; it only asks the worker. Content reaches it only through exports, if the
  worker allows them.
- It shows names of mailboxes and sites and numbers, never subjects, senders or file names. Names of folders
  appear only when you choose what to export.
- It needs a password, which is set with `opv web-password`. Only a hash is stored. A login ends after
  12 hours, with a new password and when the page restarts. After five wrong passwords, that address has
  to wait for 1 to 15 minutes; after 20 within 15 minutes, all addresses have to.
- Without a certificate it listens only on this computer. For other computers, set `OPV_WEB_HOST`
  (`0.0.0.0` for all addresses), `OPV_WEB_CERT_FILE`, `OPV_WEB_KEY_FILE` and `OPV_WEB_ALLOW`, the networks
  that may open it. It then uses only HTTPS, by default on port 8443. All other addresses are refused
  before the login page. Behind a reverse proxy or NAT, every visitor has the address of that device.
- A mailbox or site turns red after `OPV_STATUS_MAX_AGE_HOURS` (26) without a successful backup.

`opv backup` records every attempt in `OPV_STATE_DIR` (`~/.local/state/onpremvault`), also those
that fail before a run exists. The archive never depends on this file. If it is lost, the next
backup brings back the totals of all runs; numbers per mailbox and site are in the copies in
`.system/history/`.

All pages count like the summary of `opv backup`: an event or contact is one item, and its `.ics` or
`.vcf` file counts only in the size.

### Changing what is backed up

`opv settings` shows the client ID, features, mailboxes, sites and OneDrives, and changes them:

```bash
opv settings mailboxes=all mailboxes_excluded=old@example.com
```

- The new values are stored in `worker.json` in `OPV_CONFIG_DIR` and **win over `.env`**. `opv check`
  says which ones come from there.
- A change after which nothing would be backed up is refused, and so is a client ID that cannot sign in.
- Every change is recorded in `.system/settings-changes.jsonl` in the archive. Without its disk, nothing
  can be changed.
- A mailbox, site or OneDrive that is no longer selected stays in the archive as it is.
- The worker accepts the same changes from the status page (the page for it comes later). With
  `OPV_WORKER_SETTINGS_LOCKED=1`, it refuses them, and only `opv settings` works. In
  `/etc/onpremvault/opv.env` of a server, the lock applies at once; to remove it, delete the line and
  run `systemctl restart opv-worker`. With another source of the environment, such as `.env`, restart
  `opv worker` after both.

### Exports

An export copies mail or files from the archive into one ZIP, without changing anything in the archive:

```bash
opv export mail user@example.com --to /tmp/out                     # state of today, .eml files
opv export mail user@example.com --to /tmp/out --format mbox       # one .mbox per folder, for Thunderbird
opv export mail all --to /tmp/out --date everything --pim          # also deleted mail, calendars, contacts
opv export sharepoint "Site name" --to /tmp/out --date 2026-12-31 --folder "Documents/Contracts"
sha256sum /path/to/the/copy.zip | opv export-confirm 2027-01-04_0912
```

The page "Export" does the same and lets you download the file. It is **off by default**, because whoever
controls the page can then read the whole archive. Only the worker can turn it on: set
`OPV_WORKER_EXPORTS="1"` in `/etc/onpremvault/opv.env`. It applies at once, also when you set it back to
`"0"`, which is a good idea when nobody needs exports.

- The password is asked for every export, and every export causes one mail.
- The file waits for 4 hours (`OPV_EXPORT_HOURS`) in `/data/exports/`, which needs as much free space as
  the export is large. It is removed when you confirm it, cancel it, or when the time is over.
- To confirm it, run the PowerShell command that the page shows, and paste its output. Only a confirmed
  export counts as exported.
- What is missing or damaged in the archive is left out and listed in `export.txt` in the ZIP.
- The archive records in `.system/exports.jsonl` who exported what, and for every export which items.

The details are in [ADR 0003](docs/adr/0003-export.md).

### Mails about problems

The mail server is set on the page "Settings", which can also send a test mail. `opv notify` has to
run every few minutes; the schedules below do that. It sends **one mail per problem**, not one per
run, and another one when it is solved:

- signing in to Microsoft 365 is not possible, or a permission is missing
- the last backup failed or was interrupted, or a mailbox or site had errors
- a mailbox or site has no successful backup for `OPV_STATUS_MAX_AGE_HOURS`
- less than `OPV_FREE_WARN` is free on the data disk
- the certificate expires within 30 days
- a worker cannot be reached for 30 minutes

A mail says what kind of problem it is, such as "the sign-in to Microsoft 365 failed" or "the disk of
the archive is missing". It names mailboxes and sites, unless that is turned off in the settings, but
never subjects, files, folders or IDs. The settings also have a label for the tenant, which appears in
the subject; without one, it is the name of the server.

`opv check --connection` checks only the sign-in and the permissions, not the disk. The schedules run
it every 6 hours, so that a problem is known before the next backup. If Microsoft 365 cannot be
reached, it and `opv backup` try again for almost two minutes before they give up.

The connection to the mail server is always encrypted and its certificate is checked. The password is
stored in `OPV_SECRETS_DIR` and never shown. Microsoft is phasing out passwords for sending through
Microsoft 365, so another mail server is the better choice; it also works when Microsoft 365 does not.
Nobody gets a mail if this whole server is down.

### Scheduled backups

For systemd, without root. The installed copy is separate from this folder, so changes here do not
affect scheduled backups:

```bash
deploy/systemd-user/install.sh          # install or update from main; or give a branch, tag, commit
systemctl --user enable --now opv-backup.timer     # hourly
systemctl --user enable --now opv-worker.service opv-web.service   # the status page
deploy/systemd-user/install.sh                     # once more: connects the page with its worker
systemctl --user enable --now opv-notify.timer     # mails about problems
systemctl --user enable --now opv-check.timer      # sign-in and permissions, every 6 hours
sudo loginctl enable-linger "$USER"                # also run while nobody is logged in
systemctl --user stop opv-backup.timer             # pause; "start" resumes
```

A scheduled backup that finds another one running waits for up to `OPV_BACKUP_WAIT_MINUTES` (120). If
that one was complete, it is not needed; otherwise it runs. After that time it gives up, which is a
problem, except during the first full backup of an archive.

All of them read `.env` of this folder and then `~/.config/onpremvault/schedule.env`, whose settings win.
Scheduled backups include SharePoint like any other backup, so `.env` needs `OPV_SITES`.

`.env` is git-ignored and must never be committed. Keep the certificate's private key
outside the repository and outside `/data`.

## License

[MIT](LICENSE) © Aleksandar Zlatović

OnPremVault is not affiliated with or endorsed by Microsoft. Microsoft 365, Exchange
Online and SharePoint are trademarks of the Microsoft group of companies.
