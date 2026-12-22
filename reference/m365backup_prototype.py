#!/usr/bin/env python3
"""
m365backup - lokalni backup Exchange Online mailboxa i SharePoint Online siteova
preko Microsoft Graph API-ja (app-only prijava certifikatom).

Pravila:
  * Mail se sprema kao .eml (puna MIME poruka s privitcima) uz strukturu mapa.
  * Ništa se nikad ne briše iz backupa: mail ili datoteka obrisana u M365 ostaje ovdje.
  * Promijenjena SharePoint datoteka: stara verzija se premješta u sharepoint-versions/.
  * Kalendar, kontakti, zadaci i SharePoint liste spremaju se kao JSON u datirane
    mape (zadnjih N dana).
  * Svako sljedeće pokretanje dohvaća samo promjene (delta upiti). Ako nešto
    ne uspije, delta se ne pomiče, pa se idući put pokuša ponovno.
"""
import argparse
import configparser
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import msal
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes

GRAPH = "https://graph.microsoft.com/v1.0"
IMMUTABLE = 'IdType="ImmutableId"'
log = logging.getLogger("m365backup")


# --------------------------------------------------------------------------- pomoćno

_BAD = re.compile(r'[\x00-\x1f/\\:*?"<>|]')


def safe(name, maxbytes=180):
    """Ime datoteke/mape sigurno za Linux i SMB/Windows dijeljenja."""
    n = _BAD.sub("_", name or "").strip().rstrip(".").strip() or "_"
    if len(n.encode()) > maxbytes:
        h = hashlib.sha1(n.encode()).hexdigest()[:8]
        stem, ext = os.path.splitext(n)
        if len(ext.encode()) > 20:
            ext = ""
        room = maxbytes - len(ext.encode()) - 9
        stem = stem.encode()[:room].decode("utf-8", "ignore")
        n = f"{stem}~{h}{ext}"
    return n


def write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def dated_dir(base: Path, keep_days: int) -> Path:
    """Današnja datirana mapa; starije od keep_days se brišu."""
    base.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    if keep_days > 0:
        cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
        for old in base.iterdir():
            if old.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", old.name) and old.name < cutoff:
                shutil.rmtree(old, ignore_errors=True)
    d = base / today
    d.mkdir(exist_ok=True)
    return d


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.c = {"mail_new": 0, "files_new": 0, "files_updated": 0, "errors": 0}

    def add(self, key, n=1):
        with self.lock:
            self.c[key] += n


# --------------------------------------------------------------------------- Graph

class GraphError(Exception):
    def __init__(self, status, url, body):
        super().__init__(f"HTTP {status} {url}: {body}")
        self.status = status
        self.body = body or ""

    @property
    def resync(self):
        b = self.body.lower()
        return self.status == 410 or (self.status == 400 and ("resync" in b or "syncstatenotfound" in b))


class Graph:
    def __init__(self, tenant, client_id, cert_file, key_file, max_retries=10):
        cert = x509.load_pem_x509_certificate(Path(cert_file).read_bytes())
        thumb = cert.fingerprint(hashes.SHA1()).hex().upper()
        days_left = (cert.not_valid_after_utc - datetime.now(timezone.utc)).days
        if days_left < 30:
            log.warning("Certifikat istječe za %d dana - obnovite ga!", days_left)
        self.app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant}",
            client_credential={"private_key": Path(key_file).read_text(), "thumbprint": thumb},
        )
        self.max_retries = max_retries
        self._tok_lock = threading.Lock()
        self._local = threading.local()

    def _token(self):
        with self._tok_lock:
            r = self.app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        if "access_token" not in r:
            raise RuntimeError(f"Prijava nije uspjela: {r.get('error')}: {r.get('error_description')}")
        return r["access_token"]

    def _session(self):
        s = getattr(self._local, "s", None)
        if s is None:
            s = self._local.s = requests.Session()
        return s

    def request(self, url, *, headers=None, params=None, stream=False):
        if not url.startswith("http"):
            url = GRAPH + url
        for attempt in range(self.max_retries):
            h = {"Authorization": "Bearer " + self._token()}
            if headers:
                h.update(headers)
            try:
                r = self._session().get(url, headers=h, params=params, stream=stream, timeout=(30, 600))
            except requests.RequestException as e:
                wait = min(5 * 2 ** attempt, 300)
                log.warning("Mrežna greška (%s), ponovno za %ds", e.__class__.__name__, wait)
                time.sleep(wait)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                ra = r.headers.get("Retry-After", "")
                wait = int(ra) if ra.isdigit() else min(5 * 2 ** attempt, 300)
                r.close()
                log.info("HTTP %d (throttling/greška servisa), čekam %ds", r.status_code, wait)
                time.sleep(wait)
                continue
            if r.status_code >= 400:
                body = r.text[:600]
                r.close()
                raise GraphError(r.status_code, url, body)
            return r
        raise GraphError(0, url, "previše neuspjelih pokušaja")

    def get_json(self, url, **kw):
        r = self.request(url, **kw)
        try:
            return r.json()
        finally:
            r.close()

    def pages(self, url, headers=None, params=None):
        while url:
            data = self.get_json(url, headers=headers, params=params)
            params = None  # nextLink/deltaLink već sadrže parametre
            yield data
            url = data.get("@odata.nextLink")

    def paged(self, url, headers=None, params=None):
        for page in self.pages(url, headers, params):
            yield from page.get("value", [])

    def download(self, url, dest: Path, headers=None, attempts=3):
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        for i in range(attempts):
            try:
                r = self.request(url, headers=headers, stream=True)
                with r, open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
                os.replace(tmp, dest)
                return
            except (requests.RequestException, OSError) as e:
                if i == attempts - 1:
                    tmp.unlink(missing_ok=True)
                    raise
                log.warning("Preuzimanje prekinuto (%s), ponovno...", e)
                time.sleep(10 * (i + 1))


# --------------------------------------------------------------------------- stanje

class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS delta(key TEXT PRIMARY KEY, link TEXT);
                CREATE TABLE IF NOT EXISTS sp_items(
                    drive_id TEXT, item_id TEXT, name TEXT, parent_id TEXT, is_folder INT,
                    PRIMARY KEY(drive_id, item_id));
            """)
            self.db.commit()

    def get_delta(self, key):
        with self.lock:
            row = self.db.execute("SELECT link FROM delta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_delta(self, key, link):
        with self.lock:
            if link:
                self.db.execute("INSERT OR REPLACE INTO delta VALUES(?,?)", (key, link))
            else:
                self.db.execute("DELETE FROM delta WHERE key=?", (key,))
            self.db.commit()

    def sp_upsert(self, drive_id, item_id, name, parent_id, is_folder):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO sp_items VALUES(?,?,?,?,?)",
                            (drive_id, item_id, name, parent_id, int(is_folder)))

    def commit(self):
        with self.lock:
            self.db.commit()

    def sp_path(self, drive_id, item_id):
        parts, cur, seen = [], item_id, set()
        with self.lock:
            while cur and cur not in seen:
                seen.add(cur)
                row = self.db.execute("SELECT name, parent_id FROM sp_items WHERE drive_id=? AND item_id=?",
                                      (drive_id, cur)).fetchone()
                if not row:
                    parts.append("_nepoznata-mapa")
                    break
                name, cur = row
                if cur is None:  # korijen biblioteke
                    break
                parts.append(name)
        return list(reversed(parts))


# --------------------------------------------------------------------------- mail

def walk_mail_folders(g, upn):
    stack = [(None, [])]
    while stack:
        fid, parts = stack.pop()
        url = f"/users/{upn}/mailFolders/{fid}/childFolders" if fid else f"/users/{upn}/mailFolders"
        for f in g.paged(url, params={"$top": 100, "$select": "id,displayName,childFolderCount"}):
            p = parts + [f["displayName"]]
            yield f["id"], p
            if f.get("childFolderCount"):
                stack.append((f["id"], p))


def mail_filename(m):
    ts = (m.get("receivedDateTime") or "00000000T000000").replace("-", "").replace(":", "")
    stamp = ts[:8] + "-" + ts[9:15]
    h = hashlib.sha1(m["id"].encode()).hexdigest()[:12]
    subj = safe(m.get("subject") or "bez-predmeta", 60)
    return f"{stamp}_{subj}_{h}.eml", h


def backup_folder(g, st, stats, upn, fid, dest_dir, _retry=True):
    key = f"mail:{upn}:{fid}"
    url = st.get_delta(key) or (f"/users/{upn}/mailFolders/{fid}/messages/delta"
                                "?$select=id,receivedDateTime,subject")
    existing = {p.stem.rsplit("_", 1)[-1] for p in dest_dir.glob("*.eml")} if dest_dir.exists() else set()
    new = failed = 0
    delta_link = None
    try:
        for page in g.pages(url, headers={"Prefer": IMMUTABLE + ", odata.maxpagesize=100"}):
            for m in page.get("value", []):
                if "@removed" in m:
                    continue  # obrisano u M365 - u backupu ostaje
                fn, h = mail_filename(m)
                if h in existing:
                    continue
                try:
                    g.download(f"/users/{upn}/messages/{m['id']}/$value", dest_dir / fn,
                               headers={"Prefer": IMMUTABLE})
                    existing.add(h)
                    new += 1
                except Exception as e:
                    failed += 1
                    log.error("%s: poruka %s nije preuzeta: %s", upn, m["id"][:20], e)
            delta_link = page.get("@odata.deltaLink", delta_link)
    except GraphError as e:
        if e.resync and _retry:
            log.warning("%s: delta token istekao, ponovna puna sinkronizacija mape", upn)
            st.set_delta(key, None)
            return backup_folder(g, st, stats, upn, fid, dest_dir, _retry=False)
        raise
    stats.add("mail_new", new)
    if failed:
        stats.add("errors", failed)
    elif delta_link:
        st.set_delta(key, delta_link)
    return new


def export_pim(g, cfg, upn):
    d = dated_dir(cfg["root"] / "pim" / safe(upn), cfg["keep_days"])
    cals = []
    for c in g.paged(f"/users/{upn}/calendars", params={"$select": "id,name"}):
        ev = list(g.paged(f"/users/{upn}/calendars/{c['id']}/events", params={"$top": 100}))
        cals.append({"calendar": c, "events": ev})
    write_json(d / "calendar.json", cals)

    contacts = {"default": list(g.paged(f"/users/{upn}/contacts", params={"$top": 100})), "folders": []}
    for cf in g.paged(f"/users/{upn}/contactFolders"):
        contacts["folders"].append({"folder": cf, "contacts": list(
            g.paged(f"/users/{upn}/contactFolders/{cf['id']}/contacts", params={"$top": 100}))})
    write_json(d / "contacts.json", contacts)

    if cfg["backup_tasks"]:
        try:
            tasks = []
            for tl in g.paged(f"/users/{upn}/todo/lists"):
                tasks.append({"list": tl, "tasks": list(g.paged(f"/users/{upn}/todo/lists/{tl['id']}/tasks"))})
            write_json(d / "tasks.json", tasks)
        except GraphError as e:
            log.warning("%s: zadaci (To Do) preskočeni: HTTP %s", upn, e.status)


def run_mailbox(g, st, cfg, stats, upn):
    t0 = time.time()
    root = cfg["root"] / "mail" / safe(upn)
    new = 0
    try:
        for fid, parts in walk_mail_folders(g, upn):
            dest = root.joinpath(*[safe(p) for p in parts])
            try:
                new += backup_folder(g, st, stats, upn, fid, dest)
            except Exception as e:
                stats.add("errors")
                log.error("%s: mapa '%s' nije obrađena: %s", upn, "/".join(parts), e)
        if cfg["backup_pim"]:
            try:
                export_pim(g, cfg, upn)
            except Exception as e:
                stats.add("errors")
                log.error("%s: kalendar/kontakti nisu izvezeni: %s", upn, e)
    except Exception as e:
        stats.add("errors")
        log.error("%s: mailbox nije obrađen: %s", upn, e)
        return
    log.info("%s: gotovo, %d novih poruka (%.0fs)", upn, new, time.time() - t0)


# --------------------------------------------------------------------------- SharePoint

def site_label(web_url):
    u = urlparse(web_url)
    path = u.path.strip("/").replace("/", "_")
    return safe(path or "root")


def list_sites(g):
    try:
        return list(g.paged("/sites/getAllSites", params={"$select": "id,webUrl,displayName", "$top": 200}))
    except GraphError as e:
        log.warning("getAllSites nije uspio (HTTP %s), koristim pretragu", e.status)
        return list(g.paged("/sites", params={"search": "*", "$select": "id,webUrl,displayName"}))


def backup_drive(g, st, cfg, stats, drive_id, base, versions_base, _retry=True):
    key = f"drive:{drive_id}"
    url = st.get_delta(key) or f"/drives/{drive_id}/root/delta"
    files, delta_link = [], None
    try:
        for page in g.pages(url):
            for it in page.get("value", []):
                if "deleted" in it or "@removed" in it:
                    continue  # obrisano u M365 - u backupu ostaje
                is_root = "root" in it
                is_folder = is_root or "folder" in it or "package" in it
                parent = None if is_root else it.get("parentReference", {}).get("id")
                st.sp_upsert(drive_id, it["id"], "" if is_root else it.get("name", "_"), parent, is_folder)
                if "file" in it:
                    files.append((it["id"], it.get("size"), it.get("lastModifiedDateTime")))
            delta_link = page.get("@odata.deltaLink", delta_link)
    except GraphError as e:
        if e.resync and _retry:
            log.warning("Biblioteka %s: delta token istekao, ponovna puna sinkronizacija", drive_id[:12])
            st.set_delta(key, None)
            return backup_drive(g, st, cfg, stats, drive_id, base, versions_base, _retry=False)
        raise
    st.commit()

    failed = 0
    for iid, size, mtime in files:
        rel = [safe(p) for p in st.sp_path(drive_id, iid)]
        dest = base.joinpath(*rel)
        mts = parse_ts(mtime) if mtime else None
        if dest.exists():
            s = dest.stat()
            if s.st_size == size and (mts is None or abs(s.st_mtime - mts) < 2):
                continue  # već imamo ovu verziju
            if cfg["keep_versions"]:
                old_stamp = datetime.fromtimestamp(s.st_mtime).strftime("%Y%m%d-%H%M%S")
                vdest = versions_base.joinpath(*rel[:-1], f"{old_stamp}_{rel[-1]}")
                vdest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(dest, vdest)
            stats.add("files_updated")
        else:
            stats.add("files_new")
        try:
            g.download(f"/drives/{drive_id}/items/{iid}/content", dest)
            if mts:
                os.utime(dest, (mts, mts))
        except Exception as e:
            failed += 1
            log.error("Datoteka %s nije preuzeta: %s", "/".join(rel), e)
    if failed:
        stats.add("errors", failed)
    elif delta_link:
        st.set_delta(key, delta_link)


def export_lists(g, cfg, site_id, label):
    d = dated_dir(cfg["root"] / "sharepoint-lists" / label, cfg["keep_days"])
    for lst in g.paged(f"/sites/{site_id}/lists", params={"$select": "id,displayName,list,system"}):
        info = lst.get("list") or {}
        if "system" in lst or info.get("hidden") or info.get("template") == "documentLibrary":
            continue
        items = list(g.paged(f"/sites/{site_id}/lists/{lst['id']}/items", params={"$expand": "fields", "$top": 200}))
        write_json(d / f"{safe(lst.get('displayName'), 120)}.json", {"list": lst, "items": items})


def run_sharepoint(g, st, cfg, stats):
    sites = list_sites(g)
    excl = [re.compile(x, re.I) for x in cfg["exclude"]]
    done = 0
    for s in sites:
        url = s.get("webUrl", "")
        if not cfg["include_onedrive"] and "-my.sharepoint.com" in url:
            continue
        if any(x.search(url) for x in excl):
            log.info("Preskačem (isključen): %s", url)
            continue
        label = site_label(url)
        t0 = time.time()
        try:
            for drv in g.paged(f"/sites/{s['id']}/drives", params={"$select": "id,name"}):
                dname = safe(drv.get("name"))
                try:
                    backup_drive(g, st, cfg, stats, drv["id"],
                                 cfg["root"] / "sharepoint" / label / dname,
                                 cfg["root"] / "sharepoint-versions" / label / dname)
                except Exception as e:
                    stats.add("errors")
                    log.error("%s / %s: biblioteka nije obrađena: %s", url, dname, e)
            if cfg["export_lists"]:
                try:
                    export_lists(g, cfg, s["id"], label)
                except Exception as e:
                    stats.add("errors")
                    log.error("%s: liste nisu izvezene: %s", url, e)
        except Exception as e:
            stats.add("errors")
            log.error("%s: site nije obrađen: %s", url, e)
            continue
        done += 1
        log.info("Site %s gotov (%.0fs)", url, time.time() - t0)
    log.info("SharePoint: obrađeno %d siteova", done)


# --------------------------------------------------------------------------- main

def load_config(path):
    cp = configparser.ConfigParser()
    if not cp.read(path, encoding="utf-8"):
        sys.exit(f"Ne mogu pročitati konfiguraciju: {path}")
    a, b, sp = cp["auth"], cp["backup"], cp["sharepoint"]
    return {
        "tenant_id": a["tenant_id"].strip(), "client_id": a["client_id"].strip(),
        "cert_file": a["cert_file"].strip(), "key_file": a["key_file"].strip(),
        "root": Path(b["root"].strip()),
        "mailboxes_file": b.get("mailboxes_file", "").strip(),
        "mail_workers": b.getint("mail_workers", 4),
        "backup_pim": b.getboolean("backup_pim", True),
        "backup_tasks": b.getboolean("backup_tasks", True),
        "keep_days": b.getint("keep_days", 30),
        "sp_enabled": sp.getboolean("enabled", True),
        "include_onedrive": sp.getboolean("include_onedrive", False),
        "export_lists": sp.getboolean("export_lists", True),
        "keep_versions": sp.getboolean("keep_versions", True),
        "exclude": [x.strip() for x in sp.get("exclude", "").splitlines() if x.strip()],
    }


def read_mailboxes(path):
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def main():
    ap = argparse.ArgumentParser(description="Backup Microsoft 365 mailboxa i SharePointa preko Graph API-ja")
    ap.add_argument("-c", "--config", default="/etc/m365backup/m365backup.ini")
    ap.add_argument("--only", choices=["all", "mail", "sharepoint"], default="all")
    ap.add_argument("--mailbox", help="obradi samo ovaj mailbox (za testiranje)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    root = cfg["root"]
    (root / "logs").mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(threadName)s] %(message)s")
    log.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    for h in (logging.StreamHandler(), logging.FileHandler(root / "logs" / f"m365backup-{datetime.now():%Y-%m-%d}.log")):
        h.setFormatter(fmt)
        log.addHandler(h)

    lock = open(root / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("Prethodno pokretanje još traje - izlazim.")
        return 0

    started = datetime.now()
    stats = Stats()
    st = State(root / "state" / "state.db")
    g = Graph(cfg["tenant_id"], cfg["client_id"], cfg["cert_file"], cfg["key_file"])
    log.info("=== Početak backupa ===")

    if args.only in ("all", "mail"):
        boxes = [args.mailbox] if args.mailbox else read_mailboxes(cfg["mailboxes_file"])
        log.info("Mail: %d mailboxa, %d paralelno", len(boxes), cfg["mail_workers"])
        with ThreadPoolExecutor(max_workers=cfg["mail_workers"], thread_name_prefix="mail") as ex:
            futs = [ex.submit(run_mailbox, g, st, cfg, stats, upn) for upn in boxes]
            for f in as_completed(futs):
                f.result()

    if args.only in ("all", "sharepoint") and cfg["sp_enabled"] and not args.mailbox:
        try:
            run_sharepoint(g, st, cfg, stats)
        except Exception as e:
            stats.add("errors")
            log.error("SharePoint nije obrađen: %s", e)

    result = {"start": started.isoformat(timespec="seconds"),
              "end": datetime.now().isoformat(timespec="seconds"), **stats.c}
    write_json(root / "logs" / "last-run.json", result)
    log.info("=== Kraj: %s ===", result)
    return 1 if stats.c["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
