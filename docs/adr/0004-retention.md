# 0004 — Retention: purging old content from the archive

- Status: **draft**, no code before it is accepted
- Date: 2027-01-01
- Would change: [ADR 0001](0001-storage-format.md) (format 3), CLAUDE.md rule 5
- Needs: [ADR 0003](0003-export.md) for "exported"

## Context

The archive keeps everything forever. That is the safe default and stays it. Some customers must or want to
remove content after a time: because of space, their own rules, or data protection law.

This is the most dangerous feature of OnPremVault. A wrong setting, a wrong clock or a taken-over admin must
not be able to remove history, and nobody should find out too late what is gone.

**Not to be confused:** ADR 0001 has a retention of *runs* (daily, weekly, monthly manifests). It never removes
content. This ADR is about content.

## Decision

### Rules

All of them are off by default and are set per tenant.

| Rule | An item is ripe |
| --- | --- |
| Deleted items | N days after the run that recorded the deletion |
| Old versions | N days after the run that recorded the newer one |
| Departed users, deleted sites | N years after the owner was first found to be gone |

- The shortest value is 30 days, for every rule.
- **Legal hold** per mailbox, site or OneDrive wins over every rule. Nothing of it gets ripe, and nothing is redacted.
  It is bound to the ID, so a new address does not end it.
- **Only confirmed exports:** with this option, an item is purged only if its key and its SHA-256 are in an
  export that is `confirmed`. A newer version of it has another hash and is therefore not exported.
- The current version of an item that still exists is never ripe, except under the rule for departed owners.

**"Gone" needs proof.** The page calls these "No longer in Microsoft 365". Silence never means deleted
(ADR 0001), and here neither:

- For every owner in the archive that a run did not find, the backup asks Microsoft 365 for exactly this ID.
  Only a 404 answer means gone. It is noted in `run.json` in an additional field.
- The time starts with the first of at least 7 finished runs on different days that all found it gone. One
  other answer starts it again.
- A mailbox that is only not selected, a failed request, a missing permission and a **locked** OneDrive never count.

### Four steps

1. **Mark.** After the nightly `gc` report, ripe items go to a list, `.system/purge/<id>.jsonl.gz`: key, hash, rule and
   date. Nothing else happens to them. There is at most one open list.
2. **Report.** One mail and a page: how many items and bytes are ripe, already exported, and not yet exported,
   per mailbox and site, and the first day on which they can be purged. "Export what is waiting" starts an
   export (ADR 0003) of exactly these items.
3. **Grace period.** 30 days by default, at least 7. It also needs at least 7 finished runs on different days
   after the marking, so a clock that jumps ahead cannot end it.
4. **Purge.** A **person** starts `opv gc --purge` **inside the worker**. It shows the numbers again and asks for the
   first 8 characters of the archive ID. Every item is checked again: an item under a new hold, one that came
   back, or one that a changed rule no longer covers is taken off the list.

There is no timer for step 4, and no call of the API for it. The page shows the command.

It refuses if an earlier purge is unfinished, the newest run is unfinished, a backup or an export is running, a change list or manifest is
damaged, or the index and the disk do not agree. With "only confirmed exports" it also refuses if the
record of exports is damaged.

### Who can change the rules

- Only `opv retention` inside the worker. The API can read the rules, not change them, so somebody who takes
  over the admin cannot shorten a period. Settings of the worker that the admin may change do not include them.
- Every change, including legal holds, is a line in `.system/settings-changes.jsonl`.
- **A shorter period or a removed hold starts the grace period again** for what becomes ripe by it.

### What happens to the metadata

Removing a file is not enough: subject and sender are in `changes.jsonl` and in manifests, and the subject is
also part of `path` and `store`.

**Redaction:** in every change list and manifest, the lines of a purged item keep only what is needed to
understand the history:

```json
{"op": "added", "key": "mail:<user id>:<message id>", "kind": "mail", "scope": "...",
 "sha256": "9f86d081884c...", "size": 18211, "purged": "2027-06-01_0900"}
```

- `path`, `store`, `modified`, `source_version` and `meta` are removed.
- For an old version of an item that still exists, only the content goes. Its lines keep their metadata, which
  is also in the lines of the current version, and get the field `purged`.
- A file is rewritten as a temporary file, synced and put in place of the old one. `run.json` gets the new
  `changes_sha256`, and keeps the first one as `changes_sha256_original`.
- **`changes.jsonl` is therefore append-only except for this step.** No other command may rewrite it.

### Order of a purge, and a crash in between

1. Write `.system/purge/<id>.log` with key and hash of every item, and sync it. It has no paths, because
   they contain subjects.
2. Redact the change lists and manifests, one run after the other, each with its `run.json`.
3. Remove the content. Nothing refers to it any more, so it is exactly what `gc --delete` may remove already.
4. Rebuild the index, replace its copies in `.system/`, and add the end to the log.

**An interrupted purge does not stop backups.** A missing backup would do more harm than content that is still there.

- Backups continue. They never continue or finish the purge; only a person does, with
  `opv gc --purge --continue`. The log of step 1 says what was decided, so this decides nothing new.
- The page shows the unfinished purge, and there is **a mail every day** until it is finished. This is the one
  exception from "one mail per problem".
- No new purge and no `gc --delete` starts before it is finished, and no new list of ripe items is made.
- For this, the archive must be valid at every point in between. The log of step 1 is the key to it: what it lists
  counts as purged for every command, whether its line is redacted or its file removed already or not. It also
  gets the old and the new `changes_sha256` of each run before that run is rewritten, and while the
  purge is unfinished both are right.

### Format 3

A redacted line has no `store`, which version 2 would take for damage. So this is a new format.

- An archive changes to format 3 only when **retention is turned on** (`opv retention enable`), not by an upgrade.
  The change is the number in `install.json`; no file in `store/` or `runs/` is touched before the first purge.
- From then on, an older opv refuses the archive. There is no way back. The command says so and asks.
- `reindex` and `gc` accept lines with `purged`. `view` and exports leave such items out and say how many.
- If a purged item comes back in Microsoft 365, it is downloaded again like a new one.

## Data protection (GDPR)

**Whether this is sufficient for a deletion under the GDPR or another law is a question for a lawyer, not for this
document.** What can be said technically:

- After a purge, neither content, subject, sender nor the path of the item is in `store/`, `runs/` or the index.
- **The key stays.** It contains the IDs of the user and the message, which can point to a person for whoever
  can look them up. Without it, nobody could say what was purged.
- **Addresses stay** in `exports.jsonl`, `settings-changes.jsonl`, the history of backups, and as the names of folders
  that still have content.
- **Older logs of `gc --delete`** contain paths, and so possibly subjects. They are redacted in step 2, too.
- **Outside our reach:** exports that were downloaded, views, second copies of the disk, snapshots, Proxmox backups,
  and what a disk or SSD still holds after a file was removed.
- Keeping these addresses is intended: the records say who exported and changed what. Whether they must be redacted
  for departed users, too, is a **question for a lawyer**; it is possible as a later option.
- A legal hold can conflict with a request to delete. The software follows the hold and decides nothing.

## Consequences

- The promise "every record can be checked forever" gets an exception, with a record of what is missing and why.
- Purging needs a person at the worker. Who forgets it keeps too much, never too little.
- A purge rewrites every change list and manifest that names a purged item. With years of history this can take a
  long time, and needs free space for the largest of them.
- Runs from before a purge can still be viewed, without the purged items.

### CLAUDE.md rule 5, proposed addition

> … and except a purge under ADR 0004, which removes only content, and its metadata, that a retention rule
> chosen by the customer has made ripe, after a report and a grace period, and never anything on legal hold.
> Only a person starts it, inside the worker. Claude Code never runs it against `/data` or any real archive;
> tests use temporary folders only.

### Tests that must exist

- Each rule one day before, on and after its date; holds; a changed address; several rules at once.
- Gone: 404 for 7 days, with one other answer in between; locked; not selected; missing permission.
- A clock that jumps ahead or back, and a pause of several weeks, purge nothing early.
- With "only confirmed exports": downloaded only, expired, another version, a damaged list of keys.
- A new hold, a returned item and a changed rule between marking and purge.
- After a purge, a search through all files of the archive and the index finds no subject, sender or path of a purged
  item, and everything else is unchanged and has the right hash.
- A crash at every step, then backups, `reindex` and `view`, all without an error, then `--continue`: the same result
  as without a crash.
- While a purge is unfinished: one mail a day, no new purge, no `gc --delete`, and no backup that finishes it.
- No call of the API changes a rule or starts a purge, and no timer does.
- `reindex` after a purge equals the live index. Version 2 refuses format 3.

## Planned extension: export, then purge

Before a purge, the ripe items are exported to an SFTP target by themselves. They count as confirmed only after the
file was read back from there and its SHA-256 is right. It needs an SFTP client (a new dependency, to be
approved), a key that is stored in the worker, and the fixed host key of the target.

## Alternatives

- *Keeping the metadata:* the journal would stay untouched, but subject and sender would stay forever, which is
  often exactly what must go.
- *Encrypting the metadata with a key per item and deleting the key:* the journal would stay append-only, but
  nobody could read the archive without our software and its key store, against rule 8.
- *Purging by a timer:* convenient, but an error in a rule would then remove content while nobody looks.
- *Rules on the page:* then a taken-over admin could remove history, which ADR 0002 rules out.
- *Deleting whole runs:* a run is not the unit that people think in, and its content is used by later runs.
