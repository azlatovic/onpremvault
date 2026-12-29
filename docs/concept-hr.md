# OnPremVault – idejna dokumentacija

Dec 15, 2026 @Aleksandar

## Sažetak i ciljevi

OnPremVault je open source rješenje koje sadržaj Microsoft 365 tenanta (mailboxe i SharePoint) svaku noć sprema na lokalne diskove Proxmox servera kod klijenta, u otvorenim formatima čitljivim bez ikakvog posebnog alata. Jedan Proxmox server služi jednom klijentu.

|  |  |
| --- | --- |
| Nositelj projekta | Aleksandar Zlatović |
| Repozitorij | [github.com/azlatovic/onpremvault](https://github.com/azlatovic/onpremvault) |
| Docker imagei | `ghcr.io/azlatovic/onpremvault-worker`, `ghcr.io/azlatovic/onpremvault-admin` |
| Naredba | `opv` (npr. `opv status`, `opv recover`, `opv rotate-cert`), alias `onpremvault` |
| Podnaslov | OnPremVault: open source on-prem backup for Microsoft 365 |

**Ciljevi**

- **Podaci kod klijenta:** kopija mailova i dokumenata fizički na klijentovim diskovima, neovisno o Microsoftu.
- **Otvoreni formati:** mail kao `.eml`, dokumenti kao originalne datoteke, kalendar, kontakti i liste kao JSON. Arhiva je čitljiva i ako projekt jednom nestane.
- **Bez licenci:** koristi samo Microsoft Graph API (dio svake M365 pretplate) i open source komponente.
- **Standardizirana instalacija:** isti kontejneri za svakog klijenta; po klijentu se mijenjaju samo pristupni podaci i mount point.
- **Jednostavno upravljanje:** web sučelje za podešavanje, nadzor, pregled arhive i restore.
- **Ništa se ne gubi:** brisanje u M365 nikad ne briše podatke iz arhive.

**Izvan cilja (za sada):** višeklijentsko (multi-tenant) upravljanje iz jednog sučelja, Teams chatovi, online arhiva mailboxa (dok se novi Graph API ne stabilizira) i komercijalna podrška.

## Opseg

Pokriveni su mail, kalendar, kontakti, zadaci i SharePoint dokumenti svih korisnika, uključujući Kiosk/F3 licence. Ono što Graph API ne izlaže ostaje izvan opsega.

| Izvor | Podaci | Format | Pokriveno |
| --- | --- | --- | --- |
| Mailbox | Mail sa strukturom mapa i privitcima | `.eml` (MIME) | Da |
| Mailbox | Kalendar, kontakti, To Do zadaci | JSON (i `.ics`/`.vcf`) | Da |
| Mailbox | Online arhiva (In-Place Archive), Recoverable Items | – | Online arhiva: Graph podrška objavljena u prosincu 2026. (dijelom beta), planirano za kasniju fazu. Recoverable Items: ne |
| SharePoint | Datoteke u bibliotekama dokumenata, svi siteovi | originalne datoteke | Da |
| SharePoint | Starije verzije datoteka | originalne datoteke | Od trenutka uvođenja |
| SharePoint | Liste i metapodaci | JSON | Da (bez automatskog vraćanja) |
| SharePoint | Dozvole, stranice, struktura sitea | – | Ne |
| OneDrive | Datoteke korisnika | originalne datoteke | Opcionalno |
| Teams | Datoteke kanala | (u SharePointu) | Da |
| Teams | Chatovi i poruke kanala | – | Ne (naplatni API-ji) |

Podrška za online arhivu u Outlook mail API-ju i Import-Export API-ju objavljena je u prosincu 2026., dijelom kao beta ([Office 365 for IT Pros](https://office365itpros.com/2026/12/07/archive-mailbox-api/)). Treba je isprobati prije nego uđe u opseg.

## Arhitektura

Worker je jedini dio sustava koji za backup razgovara s Microsoftom i jedini piše u arhivu. Admin sučelje mijenja samo postavke, a arhivu i indeks samo čita.

*Diagram: Podaci idu jednim smjerom: iz Microsoft 365 na lokalne diskove klijenta (arhitektura · 2 kontejnera, indeks na SSD-u, arhiva na podatkovnom disku)*

Jedan Proxmox server po klijentu · strelice pokazuju smjer podataka\
Microsoft 365 (oblak)\
Entra ID · prijava certifikatom\
Exchange Online · mail, kalendar, · kontakti, zadaci\
SharePoint · dokumenti, liste, · OneDrive (opcija)\
Proxmox server kod klijenta\
Docker VM\
Worker (opv-worker) · dohvat po rasporedu, · delta upiti, retry, · zapis u /data i indeks\
Admin (opv-admin) · web sučelje: postavke, · nadzor, pretraga, · restore, izvoz\
Indeks (SQLite, SSD) · stavke, putanje, · pokretanja, delta\
Podatkovni disk /data · store/ – svaka verzija jednom · runs/ – manifesti po pokretanju · ext4, XFS, ZFS, Btrfs ili NFS\
/config, /secrets · postavke, · certifikati, · popis mailboxa\
Druga kopija · kasnije: druga lokacija\
Administrator · LAN/VPN, HTTPS\
Graph\
API\
piše

Podaci iz Exchange Onlinea i SharePointa preko Graph API-ja dolaze u worker, koji ih zapisuje na ZFS dataset i u indeks na SSD-u. Druga kopija ide replikacijom izvan servera.

## Komponente

Sustav čine dva obavezna kontejnera (worker i admin) i jedan opcionalni (izvoz u PST). Dijele mape `/config`, `/secrets` i `/data` te indeks bazu.

| Komponenta | Uloga | Tehnologija | Pristup podacima |
| --- | --- | --- | --- |
| **Worker** (`onpremvault-worker`) | Dohvaća podatke iz M365 po rasporedu, piše u `/data`, održava indeks | Python 3, `msal`, `requests` | `/data` rw, `/config` ro, `/secrets` ro |
| **Admin** (`onpremvault-admin`) | Web sučelje: postavke, nadzor, pregled i pretraga arhive, restore, izvoz | Python (FastAPI) + jednostavan HTML | `/config` rw, `/secrets` rw, `/data` ro |
| **Indeks** | SQLite baza (WAL) na brzom disku: što je preuzeto, gdje leži, povijest pokretanja, delta tokeni | SQLite + FTS5 za pretragu | Worker piše, admin čita |
| **PST izvoz** (opcionalno) | Iz `.eml` i JSON-a radi PST za Outlook | .NET 8, npr. PstBuilder (MIT), ili vlastiti | `/data` ro, izlaz u `/data/exports` |

**Worker** je jednostavan i nema web sučelje. Izložio bi samo mali interni API (status, pokreni, zaustavi) prema Docker mreži, ne prema van. Postavke čita iz `/config` prije svakog pokretanja, pa promjena ne traži restart.

**Admin** nikad ne razgovara s Microsoftom za backup. Za Microsoft koristi samo test veze i restore (zasebnom aplikacijom s pravom pisanja).

**Izvozi** su zasebni moduli jer ne utječu na dnevni backup. Neispravan PST ne kvari arhivu. Osnovni izvoz je MBOX ili ZIP s `.eml` datotekama, a PST je dodatak.

## Pohrana i struktura podataka

Povijest arhive vodi sam alat, ne datotečni sustav. Sadržaj se sprema jednom u `store/`, a svako pokretanje zapisuje manifest s potpunim stanjem M365 u tom trenutku. Isto radi na ext4, XFS, ZFS, Btrfs i NFS-u, a snapshotovi datotečnog sustava su samo opcionalni dodatni sloj zaštite.

```
/data
├── .system/                        ← sve za obnovu sustava, BEZ tajni
│   ├── RECOVERY.md                 ← upute za čovjeka
│   ├── install.json                ← ID arhive, verzija, putanje, opcije, klijent, Tenant ID, Client ID
│   ├── compose/                    ← docker-compose.yml + .env bez tajni
│   ├── config/                     ← postavke (raspored, mailboxi, isključenja)
│   ├── index/index-<pokretanje>.sqlite.gz   ← zadnjih 7 kopija indeksa
│   ├── history/history-<pokretanje>.sqlite.gz   ← zadnjih 7 kopija povijesti (statistika, neobavezno)
│   └── gc-<vrijeme>.log            ← što je obrisao opv gc --delete
├── store/                          ← sadržaj: svaka verzija zapisana JEDNOM, nikad mijenjana
│   ├── mail/<adresa>/<mapa>/<datum>_<predmet>_<hash>.eml
│   ├── pim/<adresa>/calendar/<kalendar>/…, contacts/<mapa>/…  (JSON + .ics/.vcf po stavci)
│   ├── sharepoint/<site>/<biblioteka>/<putanja>/<ime>.<ekst>    (prva verzija)
│   │   └── <ime>.<pokretanje>.<hash>.<ekst>      (kasnije verzije, u istoj mapi)
│   └── sharepoint-lists/<site>/<lista>.json
├── runs/
│   └── 2026-12-22_0030/            ← vrijeme početka u UTC-u
│       ├── manifest.jsonl.gz       ← potpuno stanje M365 u tom trenutku: što postoji, gdje, hash
│       ├── changes.jsonl           ← dodano, promijenjeno i obrisano u tom pokretanju
│       ├── added/                  ← hardlinkovi na novo (samo ako FS podržava hardlinkove)
│       └── run.json                ← zaglavlje, zapisuje se zadnje: s njim je pokretanje završeno
├── exports/                        ← MBOX/ZIP/PST izvozi na zahtjev
└── logs/
```

**Pravila pohrane**

1. **Svaka verzija zapisuje se jednom i nikad se ne mijenja.** Datoteke u `store/` su samo za čitanje. Nova verzija je nova datoteka u istoj mapi, s oznakom pokretanja i hashem u imenu, a prethodna ostaje gdje jest. Datoteka s običnim imenom zato je najstarija verzija; trenutno stanje pod običnim imenima prikazuje `opv view`. Preimenovanje u M365 mijenja samo putanju u manifestu, a datoteka u `store/` ostaje gdje je.
2. **Brisanje u M365 se bilježi, ne izvršava.** Stavka ostaje u `store/`, a nestaje iz manifesta sljedećeg pokretanja i zapisuje se u `changes.jsonl`.
3. **Pogled na datum** je manifest najbližeg pokretanja prije tog datuma koje još ima manifest. Admin sučelje ga prikazuje kao virtualno stablo mapa. Naredba `opv view <datum> <mapa>` gradi stvarnu mapu za pregled ili restore: od hardlinkova gdje ih datotečni sustav podržava, inače od kopija.
4. **Mapa `added/`** po pokretanju je praktičan pregled novog, ali nije nužna. Ista informacija je u `changes.jsonl`. Nastaje samo ako rade hardlinkovi, nikad od kopija.
5. **Zadržavanje pokretanja:** čuva se zadnjih 30 dnevnih, 52 tjedna i sva mjesečna pokretanja (podesivo). Kod starijih pokretanja brišu se samo manifest i `added/`, a `run.json`, `changes.jsonl` i sadržaj ostaju zauvijek, pa indeks i dalje zna cijelu povijest. `opv view` radi za pokretanja koja još imaju manifest. Sadržaj koji ne spominje nijedan manifest ni popis promjena prijavljuje `opv gc`, a uklanja samo `opv gc --delete`, nikad automatski.
6. **Indeks i konfiguracija** su uvijek na lokalnom disku, nikad na mrežnom, jer SQLite ne podnosi mrežne datotečne sustave.
7. **Vlasništvo:** worker piše kao vlastiti korisnik, grupa `opv`. Mape su 0750, a datoteke u `store/` 0444, pa admin kontejner preko grupe može čitati arhivu, ali ne i pisati.

Točan format opisuje [ADR 0001](adr/0001-storage-format.md).

**Podržani datotečni sustavi za `/data`**

| Datotečni sustav | Podrška | Napomena |
| --- | --- | --- |
| ext4, XFS | Puna | XFS dobro podnosi milijune malih datoteka; na ext4 provjeriti broj inodeova |
| ZFS, Btrfs | Puna | Njihovi snapshotovi i kompresija su opcionalni dodatak |
| NFS v3/v4 | Puna | Hardlinkovi rade; indeks ostaje lokalno |
| SMB/CIFS | Osnovna | Hardlinkovi ovise o serveru; bez njih nema mape `added/`, a `view` radi kopije |
| S3-kompatibilna pohrana | Kasnije | Manifest pristup omogućuje dodavanje S3 pohrane bez promjene logike |

**Indeks baza** (SQLite, WAL način, na lokalnom SSD-u)

| Tablica | Ključni stupci | Namjena |
| --- | --- | --- |
| `items` | ključ stavke, vrsta, putanja, mjesto u `store/`, SHA-256, veličina, datum, oznaka verzije iz M365, ostali podaci (npr. pošiljatelj, predmet), vrijedi od / vrijedi do | „Imam li ovo već“ bez diska, stanje na datum, povijest verzija |
| `mail_fts` | predmet, pošiljatelj, tijelo poruke | Pretraga punog teksta (FTS5), bez sadržaja privitaka |
| `runs` | ID, početak, kraj, nove, promijenjene i obrisane stavke, greške, status | Nadzorna ploča, povijest, zadržavanje |
| `delta` | ključ (mapa ili biblioteka), delta link | Inkrementalni dohvat |

Datoteke i manifesti na podatkovnom disku su izvor istine, a baza je samo indeks. Naredba `reindex` iz njih ponovno izgradi cijelu bazu, uključujući povijest, a tjedna provjera uspoređuje bazu s diskom.

## Oporavak nakon kvara računala

Podatkovni disk je samodostatan: s njim i internetskom vezom cijeli sustav se jednom naredbom vraća na novo računalo. Na disku nema nikakvih tajni, pa obnova uvijek počinje s novim certifikatom, a stari se poništava.

**Nakon svakog pokretanja** worker napravi konzistentnu kopiju indeksa (SQLite online backup), komprimira je u `.system/index/`, osvježi `config/` i `install.json` i zadrži zadnjih 7 kopija. Isto vrijedi za lokalnu povijest pokušaja backupa (`.system/history/`), koja služi samo statusnoj stranici: backup je nikad ne treba, a obnova sustava je može vratiti.

**Zaštita od pisanja na krivo mjesto:** arhivu stvara samo `opv init`, koji joj dodjeljuje nasumični ID. Očekivani ID čuva se izvan diska s podacima. Prije pisanja worker provjerava je li disk montiran, je li to prava arhiva pravog klijenta, može li se na disk pisati i ima li dovoljno mjesta; inače staje s greškom. Ako disk otkaže tijekom pokretanja, ono ostaje nedovršeno i ništa se ne briše.

**Što se ne sprema na disk:** privatni ključevi backup i restore aplikacije te admin računi sučelja (lozinke, TOTP). Ukraden ili izgubljen podatkovni disk zato ne daje pristup M365.

**Obnova** (`install-proxmox.sh --recover <disk ili putanja>`, ili `install.sh --recover` na bilo kojem Docker hostu):

1. Prepozna disk i prikaže klijenta, verziju, zadnje uspješno pokretanje i veličinu arhive.
2. Instalira istu verziju (ili noviju uz automatsku migraciju), s putanjama i opcijama iz `install.json`. Indeks ide na lokalni SSD novog računala.
3. Generira **novi certifikat** i dodaje ga postojećoj Entra aplikaciji (isti Client ID, iste dozvole, bez novog admin consenta): automatski uz prijavu M365 admina (device code) ili ručno, učitavanjem ispisanog `cert.pem`.
4. **Uklanja stari certifikat** iz aplikacije, da ključ sa starog računala više ne vrijedi. Kod ručnog načina skripta na to izričito upozori.
5. Vrati zadnji indeks i uskladi ga s diskom: manifesti noviji od kopije indeksa ponovno se učitaju. Bez indeksa ili s oštećenim indeksom radi se `reindex` iz `store/` i `runs/`.
6. Traži postavljanje novog admin računa za sučelje.
7. Testira vezu i dozvole, pokrene servise. Backup nastavlja delta upitima, a ako su tokeni istekli, radi punu usporedbu bez ponovnog skidanja onoga što je već u `store/`.

**Proba obnove:** `--recover --dry-run` provjeri sve bez promjena. Preporuka je jednom mjesečno na testnom VM-u s kopijom diska.

**Zamjena certifikata** prije isteka koristi isti mehanizam: `opv rotate-cert` doda novi certifikat, provjeri ga i ukloni stari.

Ovo pokriva kvar računala. Kvar samog podatkovnog diska pokriva tek druga kopija (planirani dodatak) ili disk u mirroru, a obnova s druge kopije ide istim postupkom.

## Autentikacija i dozvole

Sustav koristi dvije zasebne Entra ID aplikacije: backup aplikacija samo čita i radi svaku noć, a restore aplikacija smije pisati i uključuje se samo kad treba. Ukraden backup certifikat tako ne može ništa mijenjati ni brisati u M365.

|  | Backup aplikacija | Restore aplikacija |
| --- | --- | --- |
| Prijava | Certifikat (client credentials), bez lozinki | Certifikat, zaseban |
| Mail | `Mail.Read` | `Mail.ReadWrite` |
| Kalendar, kontakti | `Calendars.Read`, `Contacts.Read` | `Calendars.ReadWrite`, `Contacts.ReadWrite` |
| Zadaci | `Tasks.Read.All` | – |
| SharePoint | `Sites.Read.All` | `Sites.ReadWrite.All` |
| Popis mailboxa (opcija „svi“) | `User.Read.All` | – |
| Kad je aktivna | Stalno | Samo za vrijeme restorea, inače certifikat uklonjen |

**Napomene**

- Graph API nije zasebna licenca, dio je svake M365 pretplate. Za registraciju i admin consent treba uloga Global Administrator ili Privileged Role Administrator.
- EWS se ne koristi. Microsoft ga u Exchange Onlineu gasi (trajno 1. travnja 2027.), a za Kiosk/F1/F3 mailboxe blokiran je od 1. listopada 2026.
- Admin sučelje može generirati certifikat i prikazati javni dio za učitavanje u Entra ID. Privatni ključ nikad ne napušta server.
- Opcija za zahtjevnije klijente: RBAC for Applications u Exchange Onlineu, koji ograničava mail pristup na zadanu grupu mailboxa.

## Tokovi rada

Svako noćno pokretanje dohvaća samo promjene od prethodnog. Prvo pokretanje skida sve i može trajati satima ili danima, a prekid se nastavlja gdje je stao.

**Backup (worker, po rasporedu)**

1. Učita postavke iz `/config`, zaključa pokretanje (dva istovremena nisu moguća) i otvori mapu `runs/<datum_vrijeme>/`.
2. Prijavi se certifikatom i provjeri rok certifikata (upozorenje 30 dana prije isteka).
3. **Mail:** za svaki mailbox (paralelno, zadano 4) prođe mape i delta upitom dobije nove poruke. Indeks kaže što već postoji, bez čitanja diska. Nove poruke se spremaju kao `.eml` u `store/` i bilježe u manifestu i `runs/`.
4. **Kalendar i kontakti:** pun popis u svakom pokretanju, a sprema se samo novo i promijenjeno: JSON i iz njega izveden `.ics` ili `.vcf`. Serija događaja je jedna datoteka s iznimkama i otkazanim terminima. Zadaci (To Do) dolaze kasnije.
5. **SharePoint:** popis svih siteova (osim isključenih), za svaku biblioteku delta upit, promjena se prepoznaje po quickXorHashu iz Grapha. Nova verzija ide u `store/` kao nova datoteka, a prethodna ostaje netaknuta. Datoteka čiji se hash ni nakon drugog preuzimanja ne poklapa svejedno se sprema, uz oznaku `hash_verified: false`.
6. **Liste:** izvoz u JSON.
7. Delta oznaka pomiče se samo ako je sve uspjelo, inače se idući put pokuša ponovno.
8. Zapis u tablicu `runs`, kopija indeksa u `index-backup/`, obavijest o grešci (mail ili webhook).

**Restore**

1. U admin sučelju odaberete mailbox ili site, mapu i razdoblje (indeks vrati popis stavki).
2. Odaberete način:
   - **Preuzimanje** (`.eml`, datoteka, ZIP mape): bez ikakvih prava pisanja u M365.
   - **Izvoz** u MBOX ili PST za otvaranje u Thunderbirdu ili Outlooku.
   - **Vraćanje u M365** restore aplikacijom, uvijek u novu mapu `Restored-<datum>`, nikad preko postojećeg sadržaja.
3. Svaka restore akcija bilježi se u zapis aktivnosti (tko, što, kada).

Vraćanje maila u M365 iz MIME formata treba provjeriti na stvarnom tenantu, jer Exchange tako vraćene poruke može prikazati kao skice (draft). Do tada je preporučeni put preuzimanje ili izvoz.

**Održavanje**

- Tjedno: provjera indeksa prema disku i izvještaj o zauzeću.
- Mjesečno: probni restore jednog maila i jedne datoteke.
- Po pravilu zadržavanja: brisanje manifesta starih pokretanja. Sadržaj uklanja samo ručni `opv gc --delete`.
- Svake 2 godine: obnova certifikata.

## Implementacija na Proxmoxu

Isporuka je par Docker imageova s `docker-compose.yml`. Standardna instalacija je Docker VM na Proxmoxu, a klasični LXC i Proxmox OCI kontejneri su alternative.

| Način | Kada | Napomena |
| --- | --- | --- |
| **Docker VM** (Debian/Ubuntu) | Standard | Potpuno podržano, nadogradnja = novi image |
| **Klasični LXC** + mount point `mp0` | Bez Docker VM-a | Instalacija bez Dockera. Kod unprivileged LXC-a vlasnik mape na hostu je UID + 100000 |
| **Proxmox 9.1 OCI** (image kao LXC) | Kad sazrije | Tehnički pregled, nadogradnja imageom još nije podržana |

**Diskovi kod klijenta**

- **Podaci:** bilo koji datotečni sustav s hardlinkovima (ext4, XFS, ZFS, Btrfs, NFS), montiran u VM ili kontejner kao `/data`. Kapacitet je okvirno dvostruka trenutna veličina mailboxa i SharePointa, plus rast.
- **Indeks:** na SSD/NVMe (rootfs VM-a ili zaseban mali dataset).
- **Snapshotovi datotečnog sustava** (ZFS, Btrfs) su opcionalni dodatni sloj zaštite od brisanja i ransomwarea na samom serveru. Pogled "na datum" daje sam alat preko manifesta.
- **Druga kopija:** planirana funkcija alata (šalje samo ono što nedostaje), a do tada rsync ili Proxmox Backup Server na drugu lokaciju ili offline disk (pravilo 3-2-1).

**Konfiguracija po klijentu** (jedino što se razlikuje)

- `TENANT_ID`, `CLIENT_ID` (backup i restore aplikacija), certifikati u `/secrets`
- mount point za `/data`
- raspored, popis mailboxa ili `all`, isključeni siteovi, zadržavanje pokretanja
- adresa za obavijesti

**Mreža:** izlazni HTTPS prema `login.microsoftonline.com`, `graph.microsoft.com` i `*.sharepoint.com`. Admin sučelje dostupno samo iz LAN-a ili VPN-a, preko reverse proxyja s HTTPS-om.

## Sigurnost

Arhiva sadrži sav mail i dokumente tvrtke, pa su najosjetljiviji privatni ključ certifikata i pristup admin sučelju.

- **Najmanja prava:** backup aplikacija samo čita. Restore aplikacija s pravom pisanja aktivna je samo kad treba.
- **Tajne:** privatni ključevi u `/secrets` (dozvole 600, samo vlasnik), nikad u varijablama okruženja, logovima, Gitu ni na podatkovnom disku.
- **Odvojena prava kontejnera:** worker ne može mijenjati postavke, a admin ne može mijenjati ni brisati arhivu.
- **Admin sučelje:** lokalni račun s lozinkom i TOTP-om (kasnije opcionalno Entra ID prijava), samo LAN/VPN, HTTPS preko reverse proxyja, ograničenje pokušaja prijave.
- **Zapis aktivnosti:** svaka prijava, pregled, preuzimanje, izvoz i restore bilježi se s korisnikom i vremenom. Zapis se ne može brisati iz sučelja.
- **Enkripcija u mirovanju:** ZFS native encryption ili LUKS na podatkovnim diskovima.
- **Zaštita same arhive:** datoteke u store/ samo za čitanje, worker jedini piše, druga kopija izvan servera, opcionalno snapshotovi datotečnog sustava.
- **GDPR:** arhiva je obrada osobnih podataka, pa klijent treba definirati rok čuvanja i tko smije pristupati. Sučelje bi omogućilo i ciljano brisanje (npr. mailbox bivšeg zaposlenika nakon isteka roka).

## Ograničenja i rizici

Najveći rizici su ono što Graph API ne izlaže i promjene Microsoftovih API-ja, a ne sama tehnologija.

| Rizik ili ograničenje | Posljedica | Ublažavanje |
| --- | --- | --- |
| Recoverable Items nisu dostupni kroz Graph; podrška za online arhivu tek je objavljena (dijelom beta) | Dio maila nije u backupu | Popis korisnika s online arhivom u izvještaju, praćenje Graph novosti |
| Promjene Graph API-ja ili throttlinga | Backup sporiji ili prekinut | Retry s Retry-After, praćenje Microsoftovih najava, testovi na testnom tenantu |
| Istek certifikata | Backup tiho stane | Upozorenje 30 dana ranije, alarm ako backup ne uspije |
| Prvo pokretanje traje danima | Kasni prvi potpuni backup | Nastavak nakon prekida, paralelni mailboxi, praćenje napretka u sučelju |
| Vraćanje maila iz MIME-a možda kao skica | Lošiji restore u M365 | Test na stvarnom tenantu; do tada preuzimanje i MBOX/PST izvoz |
| PST knjižnice mlade (npr. PstBuilder) | Neispravan izvoz | PST samo kao opcionalni izvoz, ne utječe na arhivu |
| Neusklađen indeks i disk | Krivi rezultati pretrage ili duplikati | `reindex`, tjedna provjera, kopija indeksa |
| Kvar ili ransomware na serveru | Gubitak arhive | store/ samo za čitanje, druga kopija izvan servera, opcionalno FS snapshotovi |
| Premješten mail spremljen dvaput | Više zauzeća, duplikati u pretrazi | Indeks prepoznaje isti ImmutableId i povezuje kopije |
| Ovisnost o jednom održavatelju (open source) | Zastoj razvoja | Jednostavan kod, otvoreni formati, dokumentacija |

## Slični projekti

Nijedan pronađeni open source projekt nema točno ovu kombinaciju: mail i SharePoint, obične datoteke s inkrementima, jedan server po klijentu na Proxmoxu. Najbliži su BackupZit (široki backup alat s M365 modulom) i Open Archiver (samo mail, zreliji projekt). Stanje pregledano 15. 12. 2026.

| Projekt | Licenca | Opseg M365 | Pohrana | Napomena |
| --- | --- | --- | --- | --- |
| [BackupZit](https://backupzit.com/) | AGPLv3 | Mail, kalendar, kontakti, OneDrive, SharePoint (Graph, samo čitanje) | Nije opisano | Opći backup (VM, serveri) s M365 modulom; Docker i qcow2 appliance za Proxmox; komercijalna podrška opcionalna |
| [Open Archiver](https://github.com/LogicLabs-OU/OpenArchiver) | AGPL-3.0 | Samo mail (uz Google, IMAP, PST) | `.eml` uz deduplikaciju, kompresiju i enkripciju; PostgreSQL, Meilisearch, Redis | Arhiva i eDiscovery, oko 1.500 zvjezdica na GitHubu, aktivan razvoj |
| [Mail-Archiver](https://github.com/s1t5/mail-archiver) | GPLv3 | Samo mail (Graph, client credentials) | Metapodaci u PostgreSQL-u, originalni `.eml` opcionalno | .NET; izvoz u MBOX/EML, restore, zadržavanje, OIDC; dokumentacija tek nastaje |
| [Corso](https://github.com/alcionai/corso) | Apache 2.0 | Exchange, OneDrive, SharePoint (i liste) | Kriptirani Kopia repozitorij, ne obične datoteke | Izvorni projekt arhiviran nakon što je Veeam 2024. kupio Alcion; postoje forkovi (npr. [twyouens/corso](https://github.com/twyouens/corso)) |
| [Atlas](https://miikaok.github.io/atlas/self-hosting) | Apache 2.0 | Mail | S3 (MinIO) | Node.js CLI uz cron; na njemu se gradi konzola [backup365](https://github.com/run32dsl/backup365) (MVP) |
| [self-hosted-m365-backup](https://github.com/DualStackAdmin/self-hosted-m365-backup) | nije provjereno | Samo mail | `.eml` | Web sučelje, pretraga, pregled; manji projekt |
| [Microsoft365-Self-Hosted-Backup](https://github.com/segunolatoye/Microsoft365-Self-Hosted-Backup) | nije provjereno | Mail, OneDrive, SharePoint, kalendar, kontakti, Teams, Entra ID | Kriptirano (AES-256-GCM), lokalno ili S3 | Navodi verziju 1.4.0 i „production-ready“; nije detaljnije provjereno |
| [365-mailbox-backup](https://github.com/thefriendswemade/365-mailbox-backup) | open source | Mail u PST | PST | PST piše preko Aspose.Email, koji je komercijalna knjižnica |

**Što iz ovoga slijedi**

- Projekti s običnim datotekama (`.eml`) uglavnom pokrivaju samo mail. Oni koji pokrivaju i SharePoint pohranjuju u vlastitom formatu (Kopia, kriptirani blobovi). Kombinacija oboje, plus inkrementi kao obične mape, jest razlika ovog projekta.
- Mnogi su projekti nastali 2025. i 2026. i brzo se mijenjaju, pa je vrijedno pratiti ih.
- Prije odluke vrijedi na testnom tenantu isprobati **BackupZit** (za M365 i SharePoint) i **Open Archiver** (za mail). Ako jedan od njih pokriva potrebe, doprinos tom projektu može biti isplativiji od novog.

### Usporedba s BackupZitom i Open Archiverom

|  | BackupZit | Open Archiver | OnPremVault |
| --- | --- | --- | --- |
| Namjena | Opći backup (i VM-ovi, serveri) | Arhiva i pretraga maila | Backup M365 na lokalne diskove |
| Mail / kalendar / kontakti | Da / da / da | Da / ne / ne | Da / da / da |
| SharePoint, OneDrive | Da (bez lista i stranica) | Ne | Da (liste kao JSON) |
| Prijava | Client secret | Client secret | Certifikat |
| Format na disku | Deduplicirano i kriptirano | `.eml`, deduplicirano i kriptirano | Obične mape i datoteke |
| Čitljivo bez alata | Nije opisano | Ne | Da |
| Restore u M365 | Planirano, u novu mapu | Nije opisano | Faza 3, u novu mapu |
| Komponente | Konzola (VM) + agenti | 5 servisa (Node.js, PostgreSQL, Redis, Meilisearch, SvelteKit) | 2 kontejnera + SQLite |

Izvori: [BackupZit vodič za Microsoft 365](https://backupzit.com/guides/microsoft-365-backup/), [Open Archiver na GitHubu](https://github.com/LogicLabs-OU/OpenArchiver).

**Preuzete ideje** (unesene u faze razvoja)

- Kalendar i kontakti i kao `.ics`/`.vcf` (BackupZit).
- Svi računi automatski uz popis iznimaka (BackupZit).
- Provjera pristupa, dozvola, računa i siteova pri spremanju postavki (BackupZit).
- Hash svake stavke pri preuzimanju i izvještaj o nepromijenjenosti (Open Archiver).

Kriptiranje i deduplikacija u samom formatu namjerno se ne preuzimaju: zaštita ide na razini diska (ZFS ili LUKS), da arhiva ostane čitljiva bez alata.

## Faze razvoja

Razvoj ide u četiri faze. Svaka završava uvjetom koji mora biti ispunjen prije sljedeće, a postojeća skripta (v1) je polazište za prvu fazu.

1. **Faza 1: Worker u kontejneru (MVP)**
   - Docker image, konfiguracija preko varijabli okruženja i `/config`, interni raspored.
   - Struktura `store/` + `runs/` s manifestima po pokretanju, .system/ s kopijom indeksa nakon svakog pokretanja, SQLite indeks, view, `reindex`, zadržavanje pokretanja i `opv gc`.
   - Svi računi automatski (`all`, novi se dodaju sami) uz popis iznimaka, jedan po retku. Isto za SharePoint siteove.
   - quickXorHash za SharePoint, SHA-256 hash svake spremljene stavke u indeksu.
   - Kalendar i kontakti uz JSON i kao `.ics`/`.vcf`.
   - *Uvjet:* tjedan dana uspješnog rada na testnom tenantu i jednom stvarnom klijentu.
   - Statusna stranica `opv web` (lokalno, ili iz dopuštenih mreža preko HTTPS-a; prijava jednim lokalnim računom): stanje po mailboxu i siteu, povijest s grafikonima, pokretanje i zaustavljanje backupa. Starlette umjesto FastAPI-ja; za fazu 2 odlučuje se ponovno.
   - M6-lite: instalacijska skripta za Proxmox (`deploy/proxmox/`), mail obavijesti (jedan mail po problemu) i stranica s postavkama mail servera.
2. **Faza 2: Admin sučelje**
   - Prijava s TOTP-om, postavke, generiranje certifikata.
   - Provjera pristupnih podataka, dozvola, računa i siteova pri svakom spremanju postavki, s popisom nedostupnih računa.
   - Nadzorna ploča, povijest pokretanja, logovi, obavijesti.
   - Pregled i pretraga arhive, preuzimanje, ZIP i MBOX izvoz.
   - *Uvjet:* nova instalacija od nule do prvog backupa bez naredbenog retka.
3. **Faza 3: Obnova sustava, zadržavanje i integritet**
   - Zapis aktivnosti, tjedna provjera indeksa. Obnova s podatkovnog diska (--recover, --dry-run) i opv rotate-cert.
   - Izvještaj o nepromijenjenosti: usporedba hasha na disku s hashom zapisanim pri preuzimanju, po stavci i za cijelu arhivu.
   - *Uvjet:* uspješna proba obnove s podatkovnog diska na drugom računalu.
4. **Faza 4: Izvozi i objava**
   - PST izvoz kao opcionalni modul.
   - Javni repozitorij, licenca, dokumentacija, upute za Proxmox.
   - *Uvjet:* instalacija po dokumentaciji koju napravi netko izvan projekta.

**Kasnije (dodatne mogućnosti):** kopija na drugu lokaciju koja šalje samo ono što tamo nedostaje, online arhiva mailboxa kad se Graph API stabilizira, restore izravno u M365 (zasebna restore aplikacija, vraćanje u mapu Restored-\<datum>) tek kad sustav uđe u stabilnu fazu; do tada se podaci vraćaju preuzimanjem i izvozom.

## Donesene odluke

| Tema | Odluka |
| --- | --- |
| Ime projekta | OnPremVault, naredba `opv` |
| Nositelj | Aleksandar Zlatović, `github.com/azlatovic/onpremvault` |
| Licenca | MIT |
| Jezik | Kod, komentari, README i commit poruke na engleskom; hrvatski kao prijevod dokumentacije i drugi jezik sučelja |
| Doprinosi drugih | Bez DCO-a i CLA-a za početak |
| Povijest arhive | Vodi je alat (manifesti), neovisno o datotečnom sustavu |
| Tajne na podatkovnom disku | Nikad; pri obnovi se postavlja novi certifikat, stari se poništava |
| Restore u M365 | Tek kad sustav uđe u stabilnu fazu; do tada preuzimanje i izvoz |
| Telemetrija | Nikakva |

Ostala otvorena pitanja rješavaju se tijekom razvoja.

## Otvorena pitanja i odluke

Prije početka razvoja treba odlučiti o sljedećem:

- [x] Open source licenca (npr. MIT, Apache 2.0 ili AGPL-3.0, ako se želi da izmjene ostanu otvorene)
- [ ] Standardna platforma: Docker VM ili klasični LXC kao zadana instalacija (prva instalacija za test, M6-lite, je klasični LXC)
- [x] Pravilo zadržavanja pokretanja (manifesta) i starih verzija po defaultu (30 dnevnih, 52 tjedna, sva mjesečna; sadržaj se ne briše automatski)
- [ ] Indeksirati li tijelo poruka za pretragu punog teksta (veća baza, bolja pretraga)
- [x] Restore u M365 u prvoj verziji ili tek nakon testa sa skicama (draft)
- [ ] PST izvoz: suradnja s autorom PstBuildera ili vlastita implementacija
- [ ] Uključiti OneDrive po defaultu
- [ ] Kanal za obavijesti: mail je napravljen (M6-lite); Teams webhook po potrebi
- [ ] Testni M365 tenant za razvoj i automatske testove (npr. Microsoft 365 Developer Program, ako ste kvalificirani)
