# 0001 — Storage format

- Status: accepted
- Date: 2026-12-22
- Format version: 1

## Context

The archive must stay readable for years, with or without OnPremVault. It must survive a
crash at any moment, work on ext4, XFS, ZFS, Btrfs and NFS, never lose or modify content,
and show the state of any earlier run. The SQLite index is only a cache.

Two problems shape the format:

1. **Current SharePoint files live at their normal path, and older versions move to
   `.versions/`.** Manifests are never rewritten, so an old manifest names a path that may
   now hold newer content. A crash can also happen between the move and the end of the run.
2. **A first backup can take days.** If a run is interrupted, the next one must not download
   everything again, although an unfinished run does not count.

## Decision

### Layout

```
/data
├── store/                       content, files 0444
│   ├── mail/ pim/ sharepoint/ sharepoint-lists/
│   └── <any folder>/.versions/  superseded versions of files in that folder
├── runs/<run id>/
│   ├── changes.jsonl            appended during the run, kept forever
│   ├── added/                   optional hardlinks to new content; removed by pruning
│   ├── manifest.jsonl.gz        full state; removed by pruning
│   └── run.json                 written last; its presence makes the run finished
└── .system/
    ├── lock
    ├── install.json             format and tool version, tenant ID, client ID
    ├── config/settings.json     non-secret settings
    ├── gc-<id>.log              files deleted by opv gc --delete
    └── index/index-<run id>.sqlite.gz    last 7
```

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
{"format": 1, "tool": "0.1.0", "run": "2026-12-22_0030",
 "started": "2026-12-22T00:30:00Z", "finished": "2026-12-22T00:41:12Z",
 "items": 48210, "added": 112, "changed": 9, "deleted": 3, "errors": 0,
 "changes_lines": 124, "changes_sha256": "5feceb66ffc8..."}
```

The last two fields reveal a damaged or shortened `changes.jsonl`, which has no checksum of
its own.

### Manifest

Gzip-compressed JSON Lines in UTF-8. The first line is the header:

```json
{"format": 1, "tool": "0.1.0", "run": "2026-12-22_0030", "started": "2026-12-22T00:30:00Z", "finished": "2026-12-22T00:41:12Z", "items": 48210, "errors": 0}
```

Then one line per item that exists in Microsoft 365, sorted by `key` (wrapped here):

```json
{"key": "sharepoint:<drive id>:<item id>", "scope": "sharepoint:<drive id>", "kind": "file",
 "path": "sharepoint/Sales/Documents/Plan.docx",
 "store": "sharepoint/Sales/Documents/Plan.docx",
 "version_store": "sharepoint/Sales/Documents/.versions/Plan.2026-12-22_0030.9f86d081884c.docx",
 "sha256": "9f86d081884c...", "size": 18211, "modified": "2026-12-20T09:14:00Z",
 "source_version": "<eTag or similar>", "meta": {}}
```

| Field | Meaning |
| --- | --- |
| `key` | Stable identity, chosen by the caller; it must not change when the item moves |
| `scope` | The listing the item belongs to, such as one mail folder or one library |
| `path` | Where the item is in Microsoft 365, sanitised; used by `view` |
| `store` | Where this content was written, relative to `store/` |
| `version_store` | Where this content goes if something else takes its place |
| `source_version` | The caller's change marker; storage only compares it for equality |
| `meta` | Free-form data from the caller, such as original names, sender, subject |

`items` in the header and the gzip checksum reveal a truncated or damaged manifest.

### Finding content

To find the content of a manifest line, from any run:

1. if `version_store` exists, it is that file;
2. otherwise it is `store`.

The name in `version_store` contains the run that wrote the content and the first 12 digits
of its SHA-256, so it cannot mean other content. This rule solves problem 1: old
manifests stay correct without edits, and also if a crash follows the move.

`version_store` is a reserved name, so usually no such file exists. Every record has one, also
if only its `path` changed: content can be replaced at any later time, and records are never
rewritten. What must hold is that these two steps lead to content with the record's SHA-256.

### Writing content

Each item is streamed into a temporary file `.tmp-<random>` in its target folder while its
SHA-256 is computed. If the item's current content has the same SHA-256, or its
`version_store` already exists, the content is already stored and the temporary file is
discarded. Otherwise it gets its modification time and mode 0444 and joins the current batch.

A batch is committed after 200 items or 2 seconds, checked after each item, and when the run
finishes. It is also committed before an item whose `store` is already used in the batch.

1. fsync every temporary file.
2. Rename the occupants of the needed `store` paths to their own `version_store`; fsync the
   `.versions/` folders.
3. Rename the temporary files to `store`; fsync each affected folder once, and the parents
   of new folders.
4. Append the batch to `changes.jsonl` with one fsync.

**Invariant: a line in `changes.jsonl` means that its content is already durable on disk.**
A crash loses at most the batch in progress, which the next run downloads again. Step 2 is
made durable before step 3, so that no filesystem can keep the new file but lose the move of
the old one.

- Occupancy is checked on the filesystem, so names that differ only in case are handled on
  case-insensitive shares. No step replaces an existing file.
- An occupant that no manifest or change list knows (a crash between steps 3 and 4) is
  hashed. If it matches the new content it is used, otherwise it moves to `.versions/`.
- **A rename or move in Microsoft 365 changes only `path`.** The file stays at `store`.
  So `store/` is not an exact mirror of current folder names; `view` produces that.
- If two items have the same `path`, `view` adds a short hash of the key to one of them.
- `.versions` and `.tmp-*` are reserved names; the sanitiser changes them in source names.

### Changes, deletions and interrupted runs

- `changes.jsonl` has one line per change: `{"op": "added" | "changed" | "deleted", ...}`
  with the full manifest fields for `added` and `changed`. If a key repeats, the last line
  counts. A move or metadata change is `changed` with `"content": false`.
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
- Content of unfinished runs stays in `store/` even if it is not reused. Only `.tmp-*` files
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
crash between steps 3 and 4 of a batch. Content that any manifest or any `changes.jsonl`
refers to, including those of unfinished runs, is never reported or removed.

- It stops with an error if any manifest or change list is unreadable or damaged. An
  incomplete last line in the change list of an unfinished run is normal.
- It only reports. Unreferenced files in `.versions/` and anything that is not a regular file
  are reported as "kept".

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
- `runs` holds the contents of each `run.json`. `delta` holds the delta links and similar
  bookmarks of the caller, such as a note that was already shown. A scratch table holds the
  changes of the current run and is not part of the state.
- `contents` lists every content recorded in any change list, also of unfinished runs. It
  finds content to reuse and tells which content occupies a path. It is rebuilt like `items`.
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

### System folder and lock

- `settings.json` is built from an explicit list of allowed settings, so a new secret
  setting cannot end up there by accident. Key and certificate files are never copied.
- Index backups are made with the SQLite backup API on the local disk, then compressed to
  `/data`. They contain delta links, which are useless without the app's certificate.
- The writer holds an exclusive `flock` on `.system/lock` for the whole run. The kernel
  releases it if the process dies, so there are no stale locks. If the filesystem does not
  support locking, the run stops with an error. `view` needs no lock.

### Changing the format

A reader refuses a `format` newer than it knows and ignores unknown fields. A change that old
readers would misunderstand increases `format` and needs a new ADR with a migration path.
Migration never rewrites files in `store/`, and new versions keep reading old manifests.

## Consequences

**Good**

- `ls`, `zcat` and `sha256sum` are enough to read and verify an archive.
- A crash at any point leaves either the previous state or the complete new one.
- Renaming a large folder in Microsoft 365 costs no disk work.

**Costs**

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
- *Recording moves in the run that made them:* fails if that run never finishes.
- *Content-addressed store (files named by hash):* simplest to write, but not browsable.
- *Rewriting old manifests after a move:* breaks write-once.

**Documents updated with this decision**

- `CLAUDE.md` rule 8, `docs/PHASE1.md` and `docs/concept-hr.md`: gzip instead of zstd.
- `CLAUDE.md` rule 5: `opv gc --delete` is the only exception, limited to unreferenced content.
- `docs/PHASE1.md` M3: one `items` table instead of `mail`, `files` and `file_versions`
  (M4 and M5 can add views), and no copy fallback for `added/`.
- `docs/concept-hr.md`: version file names, UTC run IDs, one `items` table, retention, ownership.
