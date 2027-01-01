# 0002 — Worker API and trust between admin and workers

- Status: accepted
- Date: 2026-12-31
- API version: 1
- Changed by: [ADR 0003](0003-export.md) (proposed), which gives the admin access to content, but only from
  workers that allow exports

## Context

Until now one container does everything: it holds the key for Microsoft 365, writes the archive,
shows the status page and sends mails. A web page that is open to a network is the part most likely
to be attacked, and it should not run next to the key and the archive. One page should also show
several tenants, each with its own archive, and later also servers at other places.

So there will be two roles:

- A **worker** backs up one tenant into one archive. It has the Graph key and writes to `/data`.
- The **admin** shows all workers, starts backups, changes settings and sends mails. It has no Graph
  key and, for now, no access to any archive.

They need a way to talk to each other. The most important question is what happens if one of them is
taken over by an attacker.

## Decision

### Workers do not depend on the admin

- The schedule runs in the worker (a systemd timer), and so do the regular sign-in check, the pruning
  of old runs and the `gc` report. The admin has no part in them.
- Settings are stored in the worker. A backup never asks the admin for anything.
- If the admin is off, unreachable or deleted, backups continue. Only the page and the mails stop.
- **A scheduled backup cannot be stopped through the API.** `backup/stop` ends only a backup that was
  started through the API. An administrator can still stop any backup inside the worker.
- A scheduled backup that finds another one running waits for its end. If that one was complete and
  had the settings that apply now, the scheduled one is not needed; otherwise it runs. While it waits,
  the API starts no new backup (409).
- It waits **two hours at most** (a setting of the worker). Then it gives up, and this is recorded as a
  failed attempt with its own kind of problem, "another backup is still running", so a mail is sent.
  The running backup continues, but from then on it can no longer be stopped through the API,
  because it now takes the place of the scheduled one.
- If the running backup is the **first full backup** of the archive (there is no finished run yet),
  giving up is recorded only as information. It takes long by nature, so it must not cause a mail for
  a new tenant. It cannot be stopped through the API from then on, too.
- So nobody can block the schedule by starting and stopping backups through the API.

### Who may do what

| | Worker | Admin |
| --- | --- | --- |
| Graph key and certificate | yes | no, only the public certificate |
| Archive | writes | no access, except exports if the worker allows them (ADR 0003) |
| Schedule | yes | no |
| Settings for Microsoft 365 | stores and checks them | proposes changes |
| Web page, login, mails | no | yes |
| Mail password | no | yes |

### Connection

- The admin connects to the worker, never the other way round. The worker needs to know only one
  address, and the admin needs no open port for workers.
- Always HTTPS, also on loopback, so that there is only one way that is used and tested. The worker
  creates its own certificate (EC P-256, ten years), separate from the one for Graph.
- The admin does not trust any certificate authority here. It knows the **SHA-256 fingerprint** of the
  worker's certificate and compares it before it sends anything. With a wrong fingerprint, the token
  does not leave the admin. The name in the certificate does not matter, so an address may change.
- The worker answers only the admin's address (`OPV_WORKER_ADMIN`). Everybody else gets 403, before
  the token is looked at. By default the worker listens on loopback only (`OPV_WORKER_HOST`, port
  8444), and it refuses any other address without `OPV_WORKER_ADMIN`.
- The admin does not follow redirects and uses no proxy.

### Token

- Every worker has its own token: 256 random bits, sent as `Authorization: Bearer`. It is never in an
  address, a log or an error message.
- The worker stores only its SHA-256. A slow hash is not needed for a random value of this length.
- The admin stores the token in its local secrets folder (0600), one file per worker.
- `opv worker-token` in the worker creates a new token; the old one is invalid at once.
- After 10 wrong tokens within 15 minutes the worker answers 429 for one minute. This only keeps the
  log and the load small; guessing is hopeless anyway.
- The worker compares the two hashes in constant time (`hmac.compare_digest`), so the time of an
  answer says nothing about how much of a token was right.

### Pairing and identity

- To know a worker, the admin needs address, port, fingerprint and token. On the same host the
  installer passes them on. They travel as temporary files with mode 0600, which are removed right
  after, and never as arguments of a command.
- Pairing a worker at another place uses the same four values, typed in by hand. That page comes
  later; the API needs no change for it.
- The admin remembers the **archive ID and tenant ID** from the pairing. Every answer names both. If
  one differs, the admin stops using this worker, keeps what it has and reports it: the address may
  belong to another worker now.

### Calls

All of them are below `/v1/` and use JSON.

| Call | Purpose |
| --- | --- |
| `GET info` | archive ID, tenant ID, version of opv and of the API, host name |
| `GET status` | whether a backup runs and its progress per mailbox and site, free space, size of the archive, expiry of the Graph certificate, last sign-in check, whether the worker waits for its first client ID, last change of the settings |
| `GET history` | attempts, results and messages that are new or changed since a given point |
| `GET settings` | the settings in the list below, and their revision |
| `PUT settings` | change them |
| `POST check` | check sign-in and permissions now, at most once a minute |
| `POST backup/start` | start `opv backup` |
| `POST backup/stop` | end a backup that was started through the API, unless the schedule relies on it |
| `GET onedrive/sizes` | the last measured size of every OneDrive, by address |
| `POST onedrive/sizes` | measure them now in the background; only one at a time, and not again within a minute |
| `GET certificate` | the public certificate for Entra ID, for the setup script |

Answers: 400 or 422 for a wrong request, with reasons; 401 wrong token; 403 wrong address; 409 a
backup is running or waiting already, this backup cannot be stopped here, the settings are locked or
have changed in the meantime; 429 too often; 503 the
archive cannot be used now.

The calls for exports are in [ADR 0003](0003-export.md). A worker declines them unless it allows exports.

**There is no other call** for keys or the token, names or content of archived items, paths, free commands,
`gc`, `reindex`, `init`, the schedule, retention, or deleting anything. Names of mailboxes, sites
and users with a OneDrive do appear, as on today's status page. Subjects, senders, and names of files and folders do not.

### Settings

- Exactly these can be changed: client ID, features, mailboxes, excluded mailboxes, sites, excluded
  sites, OneDrives, excluded OneDrives. An older worker does not know the last two; the page then does not
  offer them. A request with any other name is refused as a whole.
- Tenant ID and archive ID can be read but not changed. Folders, limits for free space, retention and
  the network settings of the worker are not part of the API at all.
- The worker checks every value with the same rules as `opv backup`.
- **It refuses a change after which nothing would be backed up:** no mailbox, no site and no OneDrive, for example
  because of the features, or because every listed mailbox is also excluded.
- A new client ID is accepted only if signing in with it works. A typing error cannot stop the
  backups, and neither can somebody who wants to.
- Values from the API are stored in a local file of the worker (`worker.json` in `OPV_CONFIG_DIR`) and
  win over the environment. `opv check` says which settings come from there.
- A change names the revision that it is based on, so two browser windows do not overwrite each other.
  It applies from the next backup on; a running one is not changed.
- A mailbox, site or OneDrive that is no longer selected stays in the archive as it is. It is not recorded as
  deleted.

- **Lock:** with `OPV_WORKER_SETTINGS_LOCKED=1` in the environment of the worker, `PUT settings` always
  refuses with 409 and says why. The API cannot change this. It is off by default.
  The worker reads the lock from `/etc/onpremvault/opv.env` for every change, not only from the
  environment it was started with, so it applies as soon as it is written there. If that file cannot be
  read, the settings count as locked. Taking the lock away needs a restart of `opv-worker`, if it was
  started with it. A change that is refused leaves no record.
- Inside the worker, `opv settings` shows the settings and changes them, also while they are locked,
  with the same checks and the same record.

### A worker without a client ID

- A new tenant often has no app in Entra ID yet. Its worker is installed with an **empty** client ID and
  waits: scheduled backups and checks end without an error and without a record, the API declines to start
  one, and the admin sends no mail about it. The page says what is missing.
- Only an ID that is empty on purpose counts. If the setting is not there at all, or if the archive had a
  complete backup before, it is a problem like any other.

### The script for Entra ID

- The admin builds a PowerShell script from the tenant ID, the public certificate and the enabled features.
  It accepts from the worker only an ID, a certificate that it can read, and names of known features, so a
  worker that was taken over cannot put commands into it.
- Whoever has no login can get it with a **link**: it works once, for one hour, and only from the allowed
  networks. The admin stores only its hash. The script has no secret; the limit is there because
  administrators run it.

### Record of changes in the archive

- Every change of these settings is a line in **`.system/settings-changes.jsonl`** on the data disk: time
  (UTC), address of the admin (or `local` for `opv settings`), and the old and new value of each
  changed setting.
- The line is written and synced **before** the change applies. If that is not possible, for example
  because the disk is missing, the change is refused with 503. So there is no change without a record.
  After a crash in between there can be a record of a change that did not happen; saving it again
  adds another line.
- Lines are only added, never changed or removed, and there is no call to read or delete them.
- Before writing, the worker checks the mount and the identity of the archive, as for a backup. The
  file has its own lock, because a backup may hold the lock of the archive for hours.
- Apart from exports (ADR 0003), this is the only thing that the API writes to the data disk. It contains no
  secrets.

This adds a file to the layout in [ADR 0001](0001-storage-format.md). No command needs it for reading
the archive, so the format version stays 2.

### History

- The worker keeps recording its own history. `opv backup` copies it to `.system/history/` as before.
- The admin keeps a copy per worker, in the same file format. Its pages and mails read only this copy,
  so they also work while a worker is off, and say how old the data is.
- The database gives every new or changed attempt a rising change number. The admin asks for
  everything after the last number it has, in portions. A broken connection therefore loses nothing.
- Every history has a random ID. If it changes, because the file was lost or restored, the admin
  starts a new copy and keeps the old file.

### Mails

- The admin looks at all workers every 10 minutes and sends the mails. Rules and texts stay as they
  are: one mail per problem, and one when it is solved.
- New problem: a worker cannot be reached, or is not accepted, for 30 minutes. While that lasts,
  nothing else about this worker counts as solved.
- `opv unpair` makes the admin forget a worker: its address, its token and what was sent about it. The
  worker is not asked, so this also works when it is gone. No mail is sent about it from then on.
- Each worker is asked on its own, with short time limits. One that is slow or off does not delay the
  others.

### The admin does not trust answers blindly

A worker can be taken over, too. The admin limits the size of answers, checks every field, shows
texts only as text, and uses no value from an answer as a path. One worker can never see or change
data of another.

### Changing the API

- Within version 1, only new calls and new optional fields are added. Both sides ignore unknown fields
  in answers. In `PUT settings`, unknown names are an error, because ignoring them would be misleading.
- Admin and workers may have different versions for a while. If a worker lacks a call, the page says
  that it needs an upgrade; everything else works.
- An incompatible change becomes `/v2/`, next to `/v1/` until all workers are upgraded.

## What an attacker could do

**Someone takes over the admin.** They could

- see names of mailboxes and sites, numbers, IDs and settings, and get the mail password
- start backups, and stop those started through the API, unless the schedule relies on them
- **reduce what is backed up**, down to one mailbox or site; the record in the archive shows it, but
  no mail can be trusted any more. **`OPV_WORKER_SETTINGS_LOCKED=1` prevents this:** then settings can
  be changed only inside the worker
- suppress or fake mails and the page

If a worker allows exports, they can also read everything in its archive; see ADR 0003.

They could not read anything archived otherwise, change or delete anything, get a Graph key, stop the schedule, stop
backups completely, or change settings without a trace.

**Someone takes over a worker.** They have the Graph key of this tenant, with read access, and can
write to this archive, as before. They cannot reach other workers through the API, and get neither
the login nor the mail password of the admin. They can send wrong data about their own worker.

**Someone in the same network** finds a port that answers 403. They can neither read the traffic nor
pretend to be a worker. Pretending to be the admin needs its address and the token.

**Limit of the separation on one host:** all containers map their users in the same way, so every
worker writes with the same user number on the host (100850). What separates the archives is that each
container sees only its own folder. Someone who breaks out of a container could reach the archives of
all workers on this host. Separate ID ranges (idmaps) per worker come later; existing archives then
need a new owner or a mapped mount.

## Consequences

- `opv worker` is a new service, and `opv web` shows only what workers tell it. On one computer, such
  as a development machine, both run side by side over loopback, and the installers pair them.
- Until the installer creates two containers (M7c), both services run in one. The separation protects
  only from then on.
- The worker needs the packages of the extra `web`, too. There is no new dependency.
- The web page no longer needs to read `/data`.
- If only the admin fails, nobody gets a mail about it. The page and the mails should therefore be
  looked at from time to time.
- **Proxmox can back up the admin completely.** Its container has no bind mount: settings, passwords,
  worker tokens and history are all on its own disk. A scheduled Proxmox backup (vzdump) of the admin
  container therefore covers everything, and restoring it brings the admin back with its workers.
  The README recommends it. Such a backup contains the mail password and the tokens, so it must be
  stored as safely as the admin itself. For workers this is different: vzdump leaves out bind mounts,
  so the archive is not in it and needs its own second copy.
- A first full backup that takes longer than `OPV_STATUS_MAX_AGE_HOURS` (26) still leads to a mail that
  there was no successful backup yet, because that is true and somebody should know it.
- The admin needs a fixed address, or a DHCP reservation.
- **`.system/config/smtp.json` ends with M7c.** The worker then no longer knows the mail server, and one
  admin serves several tenants, whose disks should not contain each other's settings. An existing file
  stays, but is no longer updated. After losing the admin without a Proxmox backup of it, the mail
  server must be entered again.

### Tests that must exist

- With no admin at all, and with one that keeps starting and stopping backups, the scheduled backup
  still finishes.
- A scheduled backup that waits too long gives up, is recorded as a problem and does not disturb the
  running one, which can then no longer be stopped through the API.
- A first full backup that takes longer than the maximum wait causes no mail about a problem.
- Tokens are compared with `hmac.compare_digest`.
- With locked settings, every `PUT settings` is refused, and nothing changes.
- Wrong token, foreign address, wrong fingerprint and another archive or tenant ID are refused, and with
  a wrong fingerprint no token is sent.
- No answer and no log line contains the key, the token, or the name of an archived item.
- A setting outside the list, a selection of nothing, and a client ID that cannot sign in are refused.
- Every accepted change is in the archive; with a missing disk or a failed write, nothing changes.
- Two workers are never mixed up, also if they exchange their addresses.
- History continues correctly after an interruption at any point.
- Slow, broken, very large and hostile answers do not harm the admin or other workers.

## Alternatives

- *Workers report to the admin:* works through NAT, but every worker would need to reach the admin,
  which would need another open port, and starting a backup would have to wait for the next report.
- *Shared folders for settings and status:* simple on one host, but the admin would need access to files
  of the worker, and it does not work for other places.
- *SSH with fixed commands:* well tested, but needs accounts and keys on every worker, and gives no
  clear format for answers.
- *Client certificates instead of a token:* somewhat stronger, but a second kind of certificate to
  create, renew and explain. With a pinned server certificate and a fixed address, a token is enough.
- *No settings through the API:* would remove the biggest remaining risk, but then every change needs
  a shell on the host, which is what the admin is meant to avoid.
- *The admin may read the archive now:* not needed before browsing and search, and it would give away
  the best protection of this separation.
