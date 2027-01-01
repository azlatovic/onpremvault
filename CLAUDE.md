# OnPremVault — project rules for Claude Code

OnPremVault backs up a Microsoft 365 tenant (mailboxes, SharePoint, OneDrive) to the customer's
own disks, in open formats, via Microsoft Graph. One server per customer, typically Proxmox.
Full concept (Croatian): `docs/concept-hr.md`. Current work plan: `docs/PHASE1.md`.

## Non-negotiable rules

1. **Read-only towards Microsoft 365.** The backup app uses only `*.Read*` Graph
   application permissions. Never add write permissions. Restore to M365 is out of scope
   until the project is declared stable.
2. **Microsoft Graph only.** No EWS (being retired), no IMAP/POP.
3. **Minimal permissions.** Each feature declares the Graph permissions it needs; a feature
   whose permission is missing is skipped with a clear message, never a crash.
   Never request a permission "just in case". Ask before adding any new permission.
4. **No secrets in the repo, in logs, or on the data disk.** Private keys live outside
   `/data` (dev: `~/.config/onpremvault/`). Tenant ID and Client ID are not secrets.
5. **Never delete or modify archived content**, except opv gc --delete, which removes
   only content that no manifest and no change list references, and except
   install.sh --remove-worker --delete-archive, which removes the whole archive of one
   worker after its ID was typed. Only a person runs --delete-archive, on the Proxmox host.
   Claude Code never runs it, also not in auto mode, and never against `/data` or any real
   archive; tests use temporary folders only. Files in `store/` are
   written once (temp file + atomic rename) and then made read-only. A new version is a
   new file. Deletions in M365 are recorded in manifests, never executed on disk.
6. **Filesystem independent.** History comes from per-run manifests, not from filesystem
   snapshots. Hardlinks are an optional optimisation with a copy fallback. Must work on
   ext4, XFS, ZFS, Btrfs and NFS.
7. **Files are the source of truth, the SQLite index is a cache.** Everything in the index
   must be rebuildable from `store/` + `runs/`, and for exports from `.system/exports.jsonl` +
   `.system/exports/` (`opv reindex`). SQLite lives on a local disk only, never on a
   network filesystem.
8. **Open, readable formats:** mail `.eml` (MIME), calendar/contacts JSON (+ `.ics`/`.vcf`),
   documents as original files, manifests JSONL (gzip-compressed).
9. **No telemetry.** The software never contacts anything except Microsoft endpoints
   and what the user explicitly configures (e.g. a notification webhook).
10. **Changing the on-disk format needs an ADR** in `docs/adr/` and a migration path.

## Tech stack

- Python 3.13 (Debian 13 base image), package name `onpremvault`, CLI command `opv`
- Auth: `msal` with certificate (client credentials). HTTP: `requests` (or `httpx` if
  justified). Keep dependencies few and well-known.
- Storage index: SQLite (WAL mode), stdlib `sqlite3`
- Tests: `pytest`; lint/format: `ruff`
- Containers: Docker, images `ghcr.io/azlatovic/onpremvault-worker` / `-admin`
- Admin UI (phase 2): FastAPI + server-rendered HTML

## Repository layout (target)

```
src/onpremvault/        package (graph/, storage/, mail/, sharepoint/, cli.py, config.py;
                        worker/: API beside an archive; admin/ and web/: status page, no archive;
                        entra/: PowerShell script that prepares a tenant)
tests/                  unit tests with a fake Graph API (no network)
tests/integration/      opt-in tests against a real test tenant (env vars, never in CI)
deploy/                 proxmox/, systemd-user/ (later docker-compose.yml)
tools/                  lock_requirements.py (writes requirements*.lock), bench_storage.py
docs/                   concept-hr.md, PHASE1.md, adr/
reference/              old prototype, for reading only — do not import from it
```

## Working conventions

- Code, comments, docs, commit messages and CLI output in **English**.
- Type hints everywhere; small modules; no global state.
- Every Graph call goes through one client that handles token refresh, throttling
  (429/503 + `Retry-After`), retries and paging. No ad-hoc `requests.get` elsewhere.
- Delta tokens are advanced only after everything in that delta round succeeded.
- File and folder names are sanitised for Linux **and** SMB/Windows (no `\/:*?"<>|`,
  max ~180 bytes, keep Croatian characters as UTF-8).
- Write tests first for storage logic (write-once, manifests, deletions, reindex).
- Before finishing a task: `ruff check`, `ruff format --check`, `pytest` must pass.
- Commit in small steps with clear messages; never commit `.env`, keys or test data.
- Never put real addresses, tenant/client/archive IDs or domain names of a real tenant (also the
  test tenant) into the repo, commit messages, issues or pull requests. Use `example.com`,
  made-up IDs or a neutral description such as "the test tenant's mailbox".

## Development environment

- Dev container `opv-dev` (Debian 13 LXC on Proxmox). `/data` is a real data disk
  (XFS) for manual tests; use `/data/dev/` for your experiments, not `/data/proto/`.
- Test tenant credentials come from a local, git-ignored `.env`
  (`OPV_TENANT_ID`, `OPV_CLIENT_ID`, `OPV_CERT_FILE`, `OPV_KEY_FILE`).
- Integration tests run only when `OPV_INTEGRATION=1` is set.

## Ask the maintainer before

- adding a Graph permission or a new dependency,
- changing the on-disk layout or manifest format,
- anything that deletes data on `/data`,
- touching `deploy/` scripts that run as root on a Proxmox host.
