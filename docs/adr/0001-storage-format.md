# 0001 — Storage format

- Status: accepted
- Date: 2026-12-22, changed on 2026-12-23 (format version 2, then the archive ID) and 2026-12-31
  (`settings-changes.jsonl`)
- Format version: 2

**Version 2** makes `store/` strictly write-once. In version 1, new content took over the path of
the old one, which moved to `.versions/`. Records are never rewritten, so an old record then
named a path with other content, and readers needed a second path (`version_store`) to notice.
Now a path means one content forever. Lines of deletions also show the item's last state.

## Context

The archive must stay readable for years, with or without OnPremVault. It must survive a
crash at any moment, work on ext4, XFS, ZFS, Btrfs and NFS, never lose or modify content,
and show the state of any earlier run. The SQLite index is only a cache.

Two problems shape the format:

1. **An item's content changes, but records do not.** Manifests and change lists are never
   rewritten, so what an old record says about its content must stay true forever.
2. **A first backup can take days.** If a run is interrupted, the next one must not download
   everything again, although an unfinished run does not count.

## Decision

### Layout

```
/data
├── store/                       content, files 0444, each written once
│   └── mail/ pim/ sharepoint/ sharepoint-lists/ onedrive/
├── runs/<run id>/
│   ├── changes.jsonl            appended during the run, kept forever
│   ├── added/                   optional hardlinks to new content; removed by pruning
│   ├── manifest.jsonl.gz        full state; removed by pruning
│   └── run.json                 written last; its presence makes the run finished
└── .system/
    ├── lock
    ├── install.json             archive ID, format and tool version, tenant ID, client ID
    ├── config/settings.json     non-secret settings
    ├── config/smtp.json         only in older archives; no longer written (see below)
    ├── settings-changes.jsonl   optional: every change of settings through opv
    ├── gc-<id>.log              files deleted by opv gc --delete
    ├── index/index-<run id>.sqlite.gz        last 7
    └── history/history-<run id>.sqlite.gz    last 7, optional
```

`settings-changes.jsonl` is described in [ADR 0002](0002-worker-api.md). Lines are only added. No
command needs it for reading the archive, so the format version stays 2.

### Ownership

- The worker runs as its own user with primary group `opv`. Every folder it creates is 0750;
  files in `store/` and finished files in `runs/` are 0444, other files 0640. Modes are set
  explicitly, not left to the umask.
- The admin container (phase 2) runs as another user in group `opv`: it can read the archive
  but not write to it.
- 0444 alone would let every local user read the mail; the 0750 folders prevent that.

### Runs

- The run ID is the start time in **UTC**, `YYYY-MM-DD_HHMM`. A second run in the same minute
  gets the suffix `-02`, `-03` and so on. IDs therefore sort in time order, also when
  daylight saving time ends.
- A run does not start if the clock is earlier than the newest existing run.
- A run is finished if and only if `run.json` exists. `reindex` and `view` ignore all other
  run folders.
- A finished run without `manifest.jsonl.gz` has been pruned: its history is complete, but
  its full state can no longer be shown by `view`.
- A run in which some items failed can still finish. The header records the number of
  errors, and failed items keep their previous state.

### run.json

A small file, written atomically when the run finishes and kept forever:

```json
{"format": 2, "tool": "0.1.0", "run": "2026-12-22_0030",
 "started": "2026-12-22T00:30:00Z", "finished": "2026-12-22T00:41:12Z",
 "items": 48210, "added": 112, "changed": 9, "deleted": 3, "errors": 0,
 "changes_lines": 124, "changes_sha256": "5feceb66ffc8...",
 "tenant_id": "11111111-...", "archive_id": "22222222-..."}
```

- `tenant_id` and `archive_id` say whose run it is, so an archive that has lost `.system/` can
  still be matched to its customer. Runs from before these fields were added lack them, which is
  valid. They are additional fields, so the format version stays 2.

The last two fields reveal a damaged or shortened `changes.jsonl`, which has no checksum of
its own.

### Manifest

Gzip-compressed JSON Lines in UTF-8. The first line is the header:

```json
{"format": 2, "tool": "0.1.0", "run": "2026-12-22_0030", "started": "2026-12-22T00:30:00Z", "finished": "2026-12-22T00:41:12Z", "items": 48210, "errors": 0}
```

Then one line per item that exists in Microsoft 365, sorted by `key` (wrapped here):

```json
{"key": "sp:<drive id>:<item id>", "scope": "sp:<site id>:<drive id>", "kind": "file",
 "path": "sharepoint/sites_Sales/Documents/Plan.docx",
 "store": "sharepoint/sites_Sales/Documents/Plan.2026-12-22_0030.9f86d081884c.docx",
 "sha256": "9f86d081884c...", "size": 18211, "modified": "2026-12-20T09:14:00Z",
 "source_version": "<hash, eTag or similar>", "meta": {}}
```

| Field | Meaning |
| --- | --- |
| `key` | Stable identity, chosen by the caller; it must not change when the item moves |
| `scope` | The listing the item belongs to, such as one mail folder or one library |
| `path` | Where the item is in Microsoft 365, sanitised; used by `view` |
| `store` | Where this content is, relative to `store/` |
| `source_version` | The caller's change marker; storage only compares it for equality |
| `meta` | Free-form data from the caller, such as original names, sender, subject |

Files in a OneDrive are like those in a library, with the key `od:<drive id>:<item id>`, the scope
`od:<user id>:<drive id>` and a path below `onedrive/<address>/`. This was added later; it changes
nothing for existing records, so the format version stays 2.

`items` in the header and the gzip checksum reveal a truncated or damaged manifest.

Three optional fields in `meta` describe the stored bytes and not the item, so they stay with the
content when it is used again without a download, for example after a move:

- `hash_verified: false`: the content was stored although it could not be confirmed with the hash
  that the source reports. SharePoint is known to do this with some Office files, and a file must
  never be left out of the backup for that reason. The field is absent for all other content.
- `hash_graph`: the quickXorHash that Microsoft Graph reported, or null if it reported none.
- `hash_computed`: the quickXorHash of the bytes that were received and stored.

`sha256` always describes the stored bytes, so these files can be checked like all others.

An item of kind `placeholder` stands for something without content that can be downloaded, such as
a OneNote notebook. Its content is a small JSON file that says what was there.

These are additional fields and values, so the format version stays 2.

### Finding content

The content of any record, from any run, is the file at `store`.

**A `store` path, once written and recorded, is never renamed, replaced or removed**, except by
`opv gc --delete`, which removes only what no record names. So the path exists and has the
record's `sha256`, however old the record is.

### File names

- The first content at a path gets the plain name, such as `Plan.docx`.
- If that name is taken by other content, new content is called
  `<name>.<run id>.<first 12 digits of its SHA-256>.<ext>`, in the same folder. If that is taken
  too, `~2`, `~3` and so on follow the digits.
- "Taken" means that a record names the path for other content, even if the file is missing, or
  that anything else is there on disk.
- Names have at most 180 bytes. If a suffix does not fit, the name before it is cut, never the
  suffix or the extension.
- So the plain name is the **oldest** content at that path, not the current one. The newest
  manifest says which file is current, and `opv view` shows it under its normal name.

### Writing content

Each item is streamed into a temporary file `.tmp-<random>` in its target folder while its
SHA-256 is computed. Several files can be received at the same time; they are added one by one. If the item already has stored content with the same SHA-256, also from an
earlier version, that is used and the temporary file is discarded. Otherwise it gets its
modification time, mode 0444 and a new name, and joins the current batch.

A batch is committed after 200 items or 2 seconds, checked after each item, and when the run
finishes. It is also committed before an item whose key or name is already used in the batch.

1. fsync every temporary file.
2. Rename the temporary files to their new names; fsync each affected folder once, and the
   parents of new folders.
3. Append the batch to `changes.jsonl` with one fsync.

**Invariant: a line in `changes.jsonl` means that its content is already durable on disk.**
A crash loses at most the batch in progress, which the next run downloads again.

- Names are checked on the filesystem, so names that differ only in case are handled on
  case-insensitive shares. No step replaces an existing file.
- A file that no record names (a crash between steps 2 and 3) is hashed when its name is needed.
  If it matches the new content it is used; otherwise it stays and the new content gets another
  name.
- **A rename or move in Microsoft 365 changes only `path`.** The file stays at `store`.
  So `store/` is not an exact mirror of current folder names; `view` produces that.
- If two items have the same `path`, `view` adds a short hash of the key to one of them.
- `.tmp-*` is a reserved name; the sanitiser changes it in source names.

### Changes, deletions and interrupted runs

- `changes.jsonl` has one line per change: `{"op": "added" | "changed" | "deleted", ...}`
  with the full manifest fields for `added` and `changed`. If a key repeats, the last line
  counts. A move or metadata change is `changed` with `"content": false`.
- A `deleted` line has `key` and the item's `kind`, `path`, `store` and `sha256` from the last
  finished state, so the journal can be read without joining earlier runs. These fields only
  inform people: applying a deletion needs just the `key`.
- The new state is the previous finished state plus the changes. An item that was not
  mentioned stays: **silence never means deleted**, so a failed request cannot make items
  disappear. An item becomes a candidate for deletion if it is explicitly marked, or if a
  complete listing of its `scope` did not contain it.
- **A key stored or marked present anywhere in a run is never deleted in that run**, in
  whatever order the scopes are processed. A mail moved from folder A to B is reported as
  removed from A and new in B, and must survive both orders. Candidates are therefore only
  collected during the run; deletions are decided, and their lines written, when it finishes.
- `changes.jsonl` is the one file that is not written atomically, because it is also the
  journal. The next run reads the change lists of unfinished runs newer than the last
  finished one, ignoring an incomplete last line. If the caller reports the same key and
  `source_version`, the stored content is used without a download. This solves problem 2.
- Content of unfinished runs stays in `store/` even if it is not reused. Only our own `.tmp-*` files
  are removed, at the start of the first run after an interruption.
- Content stored earlier for the same key and `source_version`, also before a deletion, is
  reused the same way. If a mail's new folder fails in the run that reports its removal from
  the old one, the mail is missing from that run and returns in the next without a download.

### Finishing a run

1. Commit the last batch, decide and append the deletions, fsync `changes.jsonl`, and
   create `added/`.
2. Write the manifest to a temporary file, fsync, rename, fsync the folder.
3. Write `run.json` the same way. **The run now counts.**
4. Apply the change list and the new delta links to the index in one transaction.
5. Prune old runs (below), update `.system/` and back up the index.

After a crash between 3 and 4, opening the index applies the finished runs it lacks. The old
delta links are then still in place, so the next run repeats some changes. That is harmless;
new links with an old state would lose data, and this order makes that impossible.

### Retention of runs

Runs are kept by a grandfather-father-son policy: the newest finished run of each of the last
30 days, 52 ISO weeks and all months. `OPV_KEEP_DAILY`, `OPV_KEEP_WEEKLY` and
`OPV_KEEP_MONTHLY` change this (a number or `all`). Only periods that contain runs count, so
a pause in backups does not remove history, and the newest finished run is always kept.

- Pruning a run deletes only its `added/` hardlinks and then its `manifest.jsonl.gz`. **It
  never touches `store/`, `changes.jsonl` or `run.json`.** An interrupted pruning is
  completed by the next one.
- **Pruning does not change the index.** The change lists contain the complete history, so no
  row disappears and all content remains reachable.
- Unfinished runs are not pruned.

**`opv gc`** reports content in `store/` that nothing refers to, for example a file left by a
crash between steps 2 and 3 of a batch. Content that any manifest or any `changes.jsonl`
refers to, including those of unfinished runs, is never reported or removed.

- It stops with an error if any manifest or change list is unreadable or damaged. An
  incomplete last line in the change list of an unfinished run is normal.
- It only reports. Anything that is not a regular file, such as a symlink, is reported as "kept".

**`opv gc --delete`** removes the reported files, except the "kept" ones. It never runs
automatically and asks for confirmation unless `--yes` is given.

- After the confirmation it takes the writer lock and reads everything again. It deletes only
  files that were in the report and are still unreferenced.
- What is referenced is decided only from the manifests and change lists on disk, never from
  the index. The index is a cross-check: if its runs or contents differ from those on disk,
  nothing is deleted. Without an index it refuses too; `opv reindex` builds one. Only the
  plain report works without an index.
- It also refuses if there is no finished run, if the newest run is unfinished, or if any
  referenced content is missing or has the wrong size. Older interrupted runs stay unfinished
  forever, so they do not block it; everything in their change lists is protected.
- The log `.system/gc-<id>.log` is JSONL; the ID is the UTC start time in the form of a run ID.
  One line per file (`op`, `path`, `size`) is durable before the first file is deleted, and a
  `finished` line follows at the end. Without that line, some listed files may still exist.

### Index

- SQLite in WAL mode in `OPV_INDEX_DIR`, on a local disk.
- One generic table `items` holds the manifest fields plus `valid_from_run` and
  `valid_to_run`. `valid_to_run` is the first run in which the row no longer applies, or
  NULL. An item is in run R if `valid_from_run <= R` and `valid_to_run` is NULL or `> R`.
- `runs` holds the contents of each `run.json`, except the two IDs. `delta` holds the delta links and similar
  bookmarks of the caller, such as the folder tree of a SharePoint library or a note that was already
  shown. A scratch table holds the
  changes of the current run and is not part of the state.
- `contents` lists every content recorded in any change list, also of unfinished runs. It
  finds content to reuse and tells which paths are taken. `content_meta` holds the fields that
  belong to a content. Both are rebuilt like `items`.
- If the newest indexed run is missing on disk, for example because `/data` is not mounted,
  the index is left alone and the command stops with an error.
- The live index and `reindex` use the same function, "apply the change list of a finished
  run", so they give equal results. `reindex` compares the result with every manifest that
  still exists. If a change list is damaged, the manifest of that run is used instead; if
  that has been pruned, `reindex` reports the gap and continues from the next manifest.
- **Exception: `delta` cannot be rebuilt from disk.** After a `reindex` the next run lists
  everything again but downloads only what changed.
- The index has its own schema version. After a schema change it is rebuilt, not migrated.

### Hardlinks

- `OPV_HARDLINKS=auto` tries `os.link` and copies if that fails; `off` always copies.
- This applies to `view`. `added/` is created only with hardlinks: as copies it would store
  all new content twice, and `changes.jsonl` has the same information.

### Identity of an archive

A backup into the wrong folder, for example on the root disk because `/data` is not mounted,
would look like a success. So an archive has an identity:

- `install.json` holds `archive_id`, a random UUID. The expected ID is kept outside the data disk,
  in `OPV_ARCHIVE_ID`. `backup`, `gc` and `reindex` refuse if the file is missing or damaged or
  names another ID, before they create anything. `view` only reads, so it only warns.
- `backup`, `gc --delete` and `reindex` also refuse if `tenant_id` differs from `OPV_TENANT_ID`:
  the disk belongs to another customer.
- Only `opv init` creates an archive, and only in an empty folder. No other command does.
- `opv init --existing` gives an ID to an archive that has none in `install.json`: the
  `archive_id` of the newest finished run that records one, otherwise a new one. If
  `install.json` is lost, it requires `store/` and at least one finished run, and refuses if a
  tenant ID recorded in any `run.json` or in `settings.json` is not `OPV_TENANT_ID`.
- A run checks the ID again just before it writes `run.json`.
- `archive_id` is an additional field, so the format version stays 2. Archives from before it
  need `opv init --existing` once; nothing else in them changes.

Commands that write also check, in this order, that the data folder is on a mounted disk (not on
`/`), the format, the identity, that a small file in `.system/` can be written, synced and read
back, and the free space. Any disk error ends a run. It stays unfinished, nothing recorded is
removed, and the next run continues from it. The one doubtful point is the last fsync after
`run.json` got its name: the command fails, but the next one finds a complete run.

### System folder and lock

- `settings.json` is built from an explicit list of allowed settings, so a new secret
  setting cannot end up there by accident. Key and certificate files are never copied.
- `smtp.json` had the mail server, without its password. It is no longer written, because one admin
  now sends the mails for several archives ([ADR 0002](0002-worker-api.md)). An existing file stays as
  it is. No command ever read it, so the format version stays 2.
- Index backups are made with the SQLite backup API on the local disk, then compressed to
  `/data`. They contain delta links, which are useless without the app's certificate.
- The writer holds an exclusive `flock` on `.system/lock` for the whole run. The kernel
  releases it if the process dies, so there are no stale locks. If the filesystem does not
  support locking, the run stops with an error. `view` needs no lock.

`history/` has copies of a local file with statistics: every attempt to run a backup, also failed
ones, with numbers per mailbox and site. It contains no names of items. `opv backup` copies it
after the run, under the lock. It is not part of the format: nothing reads it here, a missing or
damaged copy is no problem of the archive, and failing to write it is only a warning. A recovery
may restore it (added 2026-12-25; the format version stays 2).

### Changing the format

A reader ignores unknown fields. A change that old readers would misunderstand increases
`format` and needs an ADR with a migration path. Migration never rewrites files in `store/`.

- `install.json` records the format version. `opv init` writes it before there is any run, so every
  archive names its format, also if its first run was interrupted. If the file is lost or damaged,
  the newest `run.json` tells the version.
- Every command that opens an archive first checks the version and refuses any other one.
- **There is no migration from version 1.** It existed only for two days of development, with test
  data. The error message says how to start a new archive.

## Consequences

**Good**

- `ls`, `zcat` and `sha256sum` are enough to read and verify an archive.
- Every record can be checked on its own: hash the file at `store`.
- A crash at any point leaves either the previous state or the complete new one.
- Renaming a large folder in Microsoft 365 costs no disk work.

**Costs**

- In `store/` the plain name is the oldest version, and the current one may have a suffix. Browse
  a `view` instead to see the current state.
- Every run writes a full manifest. IDs and hashes hardly compress: synthetic mail entries
  took about 190 bytes each, so 500,000 items need about 95 MB per run. With the default
  retention, nightly runs keep about 87 manifests after one year (8 GB) and 133 after five
  (13 GB); keeping every run would take 35 GB a year.
- `changes.jsonl` is kept forever and not compressed: about 400 MB for a first run with
  500,000 items, then about 4 MB per run with 5,000 changes, or 1.5 GB a year.
- After pruning, `view` shows only the dates of runs that still have a manifest. Everything
  else about the pruned runs stays in the index.
- `reindex` reads every change list and every remaining manifest.
- In a `view` made with hardlinks, forcing a file writable and editing it would change the
  archive. Use `OPV_HARDLINKS=off` for a view that will be edited.
- Mode 0444 protects against mistakes, not against root.

**Alternatives rejected**

- *Pruning change lists too:* content that existed only between two kept runs would still be
  in `store/`, but nothing would refer to it.
- *fsync per item:* safe, but slow for many small mails on hard disks.
- *zstd:* not in the Python 3.13 standard library, and gzip can be read everywhere.
- *Moving old content to `.versions/` (version 1):* the newest file keeps the plain name, but a
  recorded path changes its content, and every reader needs a rule to find the right file.
- *Content-addressed store (files named by hash):* simplest to write, but not browsable.

**Documents updated with this decision**

- `CLAUDE.md` rule 8, `docs/PHASE1.md` and `docs/concept-hr.md`: gzip instead of zstd.
- `CLAUDE.md` rule 5: `opv gc --delete` is the only exception, limited to unreferenced content.
- `docs/PHASE1.md` M3: one `items` table instead of `mail`, `files` and `file_versions`
  (M4 and M5 can add views), and no copy fallback for `added/`.
- `docs/PHASE1.md` and `docs/concept-hr.md`, version 2: no `.versions/`.
- `docs/concept-hr.md`: version file names, UTC run IDs, one `items` table, retention, ownership.
