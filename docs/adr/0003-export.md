# 0003 — Exports: content that leaves the archive through the admin

- Status: accepted
- Date: 2027-01-01
- Changes: [ADR 0002](0002-worker-api.md) (API and trust), CLAUDE.md rule 7
- Storage format: stays 2

## Context

Everything in the archive can be read with normal tools, but only by somebody with access to the disk.
People also need a mailbox as one file, for a lawyer, a colleague or another mail program, without a
shell. Later, retention ([ADR 0004](0004-retention.md)) has to know which items have left the archive.

ADR 0002 promises that the admin cannot read anything archived. An export through the web page ends that
for every worker that allows exports. This ADR decides how to keep the damage small and visible.

## Decision

### Off by default, and only the worker can turn it on

- A worker exports only with `OPV_WORKER_EXPORTS=1` in `/etc/onpremvault/opv.env`. Without it, every call
  about exports answers 409 with the reason, and the page says how to turn it on. Only the list of past
  exports can always be read: what has left an archive must stay visible.
- The installer asks for it when it creates a worker; the default is no. Existing workers stay without.
- There is no call that changes it, and `GET status` only says whether it is on. The worker reads it from
  the file for every call, like the settings lock, so turning it off applies at once. If the file cannot be
  read, exports are off.
- `opv export` inside the worker always works: whoever has a shell there can read the archive anyway.
  It leaves the same record. Its file goes to a folder that the person names, outside the archive, and
  `opv export-confirm` confirms it. The page lists such an export but has no file of it.

### What can be chosen

| | Mail | Calendar, contacts | SharePoint, OneDrive |
| --- | --- | --- | --- |
| Which | one, several or all mailboxes | same mailboxes, if wanted | sites, libraries, users |
| Folders | all or chosen ones, with those below | all | all or chosen ones, with those below |
| Dates | received from/to | events: start; contacts: no filter | none |
| State | as of a date, or everything | same | as of a date |
| Format | ZIP or MBOX | `.ics` and `.vcf` files | ZIP |

- **As of a date** means the newest finished run that started before the end of that day, in the time zone
  of the worker. The state comes from the index, which has every run, also those whose manifest was pruned.
  The export says which run it was.
- **Everything ever archived** also contains deleted items and earlier versions. Deleted ones are in a
  folder `Deleted from Microsoft 365` with their last path below it. Earlier versions have the run in their
  name, as in `store/`. An item that only moved or was renamed is there once, at its last path.
- A series of events counts if one of its occurrences can be in the range. If that is not clear, it is
  exported: one event too many is better than one missing.
- Without an index there is no export; `opv reindex` builds one.

### The file

- An export is always **one file**, named `<tenant label>_<export id>.zip`. The export ID is the UTC start
  time in the form of a run ID. An MBOX export is a ZIP with one `.mbox` per folder.
- ZIP64, names in UTF-8 and valid on Windows, with the paths of `opv view`. Two items with the same path
  get the same suffix as there. Text such as `.eml` is compressed; documents are stored as they are.
- `export.txt` has the selection, the run, the counts, and every item that could not be exported.
- MBOX is the variant `mboxrd`: lines that begin with `From `, or with `>` signs before it, get one more
  `>`, which readers of this variant remove again. Nothing else in a message changes.
- **Every item is hashed first and only then written.** If it is missing or does not match its SHA-256, it is
  left out, listed in `export.txt`, counted on the page, and not recorded as exported. While it is written,
  it is hashed again; a difference at that point stops the export, because the disk is failing.

### How it runs

- `POST exports` records the request and starts `opv export` as a process of its own with low priority,
  like a backup. It continues if `opv worker` restarts. One export per worker at a time.
- It only reads the archive, so it may run beside a backup. What it exports was decided at its start.
- It holds the lock `.system/export.lock`, which the worker takes and passes to the process. `opv gc --delete`
  and a purge take the same lock and refuse while an export runs.
- **Staging** is `/data/exports/<export id>/` (0700, files 0600), next to `store/` and `runs/` and never
  inside them. It is not part of the archive: nothing there is needed to read it, and `reindex`, `view`
  and `gc` ignore it. A free-space check comes first: the sum of all sizes must fit, and the warning limit
  for backups must still be kept after it. The space is checked again while writing.
- Staging is removed when the download is confirmed, when the link expires, when the export is cancelled
  or fails, and at the start of the worker for what an interrupted export left. Only folders with a valid
  export ID **and** a line in the record are removed, and links are never followed.

### Download

- The admin passes the file through in small pieces. It never stores it and never logs the address.
- The worker supports `Range`, so a browser can resume a large file.
- The link is valid for **4 hours** after the export is complete (`OPV_EXPORT_HOURS`, 1 to 72).
- It belongs to the session that asked for the export and works only from the allowed networks. After a new
  login, for example because a long export outlived the session, the page asks for the password again and
  gives the link to the new session. The address alone is never enough.
- **The password is asked for every export**, with the same limits for wrong ones as at the login.

### Downloaded and confirmed

The worker knows only that it handed over every byte, not that a file was saved.

- **`downloaded`**: every byte of the file was handed over at least once, in one or several ranges. A broken
  download is not one.
- **`confirmed`**: the saved file has the right SHA-256. The page shows the exact command for PowerShell,

  ```powershell
  Get-FileHash -Algorithm SHA256 "$HOME\Downloads\<file name>"
  ```

  and a field for its whole output. The admin takes the hash from it, and only the worker compares. The page does not
  show the right hash, since it could then be copied without looking at the file.
- The file stays until it is confirmed or the link expires, so a failed save needs no new export.
  Confirming is also possible later: the worker remembers the hash.
- Retention accepts **only `confirmed`** as exported (ADR 0004). Later, a transfer by SFTP confirms itself by
  reading the file back.

### Record in the archive

- **`.system/exports.jsonl`** gets a line for each step, written and synced **before** it takes effect. If that
  is not possible, for example because the disk is missing, the step does not happen.

  ```json
  {"export": "2027-01-04_0912", "op": "requested", "time": "2027-01-04T09:12:07Z",
   "by": "admin", "admin": "192.0.2.10", "client": "192.0.2.77",
   "planned": {"items": 48210, "size": 31650112233},
   "selection": {"source": "mail", "owners": ["user@example.com"], "folders": null,
                 "state": "2026-12-31", "received": [null, null], "pim": false, "format": "zip"}}
  {"export": "2027-01-04_0912", "op": "completed", "time": "2027-01-04T09:20:41Z",
   "run": "2026-12-31_0030", "items": 48210, "left_out": 0, "size": 31888231120,
   "sha256": "9f86d081884c...", "keys_sha256": "5feceb66ffc8..."}
  ```

  The other steps are `downloaded`, `confirmed`, `expired`, `cancelled` and `failed`.
- **`.system/exports/<export id>.keys.gz`** has one line per item, `{"key": ..., "sha256": ...}`. It is written
  and synced before `completed`. The hash is that of the archived content, also for MBOX, where the text in
  the file can differ by `>` signs.
- Calendars and contacts are exported as `.ics` and `.vcf`. Their JSON originals are not in the file, so they
  do not count as exported. Retention has to take that into account.
- So an item was exported if its key and hash are in such a file **and** the record of that export has
  `confirmed`. An expired or interrupted export never counts, and neither does a newer version of the item.
- The index has the same in a table. `opv reindex` rebuilds it from these files, so it survives a lost index
  and a lost container. A damaged list, or one that is missing, makes its export count as not exported.
  That is the safe direction, and `reindex` reports it.
- Lines are only added, and no call reads or deletes them. They contain addresses and folder names that were
  chosen, but no subjects, senders or file names.
- "Who" is the one administrator and two addresses: that of the admin, which the worker sees itself, and
  that of the browser, which the admin reports and the worker cannot check.

### Mail

One mail for every export when it is requested, and another one if it then does not complete: tenant,
address of the browser, mailboxes or sites, number of items, size. Never folders, subjects or file names. The
setting that leaves out names applies here, too. The admin finds exports by asking the worker, so a restart
loses no mail.

### New calls of the API

| Call | Purpose |
| --- | --- |
| `GET folders` | mailboxes, sites or users in the archive; or the folders of one of them at a date |
| `POST exports/preview` | number of items and size of a selection, and whether it fits. With calendars and days the numbers are an upper limit, because the events are not read for it |
| `GET exports` | exports of the last 30 days, with their state and progress |
| `POST exports` | start one |
| `POST exports/<id>/cancel` | end it and remove its file |
| `GET exports/<id>/file` | the content, with `Range` |
| `POST exports/<id>/confirm` | compare a hash; the answer is only yes or no |

- All of them are new, so the version stays `/v1/`. The page says so if a worker needs an upgrade.
- The worker checks the whole selection: known mailboxes and sites, valid dates, and folders that exist. A
  folder is never used as a path on the disk, only compared with what the index has.

## What this changes for an attacker

**Someone takes over the admin.** For workers that allow exports, they can now **read everything archived**:

- The password protects against somebody at an open browser, not against this: it is the admin that checks
  it. The same is true for the session, the networks and the mail.
- They could also confirm an export that nobody has. That alone deletes nothing: a purge is started by a
  person inside the worker, who sees what it relies on.

What remains: the record in the archive, which they cannot prevent or change; one export at a time, which
takes time and disk activity; and exports stay off where nobody turned them on. They still cannot change or
delete anything archived or get a Graph key.

**Someone takes over a worker** had its archive before. They can send a wrong file to whoever downloads it,
so a file from an export should be treated like any attachment.

**Recommendation:** turn exports on for the time they are needed. The page shows on the overview of a worker
that they are on.

## Consequences

- An export needs as much free space as the selection is large.
- Exporting a large mailbox reads every file twice, once for the hash. Most of the second read comes from
  memory for small files, and hardly anything for large ones.
- The admin sends large files. It needs no space for them, but bandwidth.
- With a confirmed download the user has to run one command. Who only wants a copy can ignore it.
- Rule 7 of CLAUDE.md now names `.system/exports.jsonl` and `.system/exports/` as a source of the index.
- PST comes with M9 as a third format with the same selection, record and download.

### Tests that must exist

- The state for the date of each run equals `opv view` of that run, also for runs whose manifest was pruned.
- Every filter, moved, renamed, changed and deleted items, and two items with the same path.
- The ZIP is valid for Python and `unzip`, also above 4 GB and 65,535 files. MBOX, read back, equals the
  originals.
- Missing and damaged content is left out, listed and not recorded; a full disk leaves no export.
- A crash at each step leaves either a complete record or none that counts, and no file without an end.
- Clean-up removes nothing that an export did not create, also with links and strange names in the folder.
- Off by default; turned off while an export runs or waits for its download; no call turns it on.
- Wrong password, other session, other network, expired link, guessed ID, folder names with `..`.
- Interrupted, resumed and overlapping ranges: `downloaded` only if every byte was handed over.
- `confirmed` with the output of PowerShell in several forms, with a wrong hash, and after the file is gone.
- `reindex` without the old index gives the same answer about every item.
- `gc --delete` during an export, and an export during a backup.
- No subject, sender, file name or folder name in logs, mails and error messages.

## Alternatives

- *On by default:* easier, but one weak password would open every archive, also of customers who never export.
- *Encrypting the file for the user, so that the admin sees nothing:* a taken-over admin could ask for an export
  with its own key. It would help only with a key that the worker knows from elsewhere. It can be added later.
- *Download directly from the worker:* the worker would need a login and an open port, which ADR 0002 avoids.
- *Writing the ZIP while it is downloaded:* needs no space, but cannot be resumed, has no hash in advance, and
  a slow browser would keep files of the archive open for hours.
- *State from the manifests:* needs no index, but dates of pruned runs would silently become other dates.
- *Typing the hash:* 64 characters by hand lead to mistakes or to not doing it.
- *Counting `downloaded` as exported:* a full disk or a closed browser at the last moment would be enough to let
  a purge remove the only copy.
