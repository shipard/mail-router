# Operations runbook

Praktický průvodce pro administrátora. Předpokládá, že router běží podle
`deploy/README.md`. Všechno jde přes `sudo shpd-mail <verb>` — CLI se
pod uživatele služby přepíná samo; přehled verbů `shpd-mail --help`.

## Co udělat každé ráno (health check)

```bash
sudo shpd-mail status     # verze, git hash, unity, fronta, lookup
sudo shpd-mail doctor     # celé prostředí: OK / WARN / FAIL, exit 1 jen při FAIL
```

`status` vypíše mimo jiné:

```
Queue:
  pending 0, in_flight 0 (stale > 1 min: 0), delivered 12453, dead_letter 0
  oldest pending: -
```

- `pending` — malé číslo, roste a klesá; `oldest pending` v minutách
  znamená, že worker nestíhá nebo shpd neodpovídá.
- `in_flight` — téměř vždy 0; `stale > 1 min` > 0 = zablokovaný worker
  (viz níže). Počítá se od převzetí workerem (`picked_at`).
- `dead_letter` — ideálně 0; > 0 vyžaduje pozornost.

Sekce `Mail services` ukazuje Postfix, rspamd, Redis, unbound a (se
zapnutým antivirem) ClamAV — tytéž služby posílá report do hostingu.
U neaktivní služby je napsáno, co to znamená pro poštu; postup je
v [Antispam a antivir](#antispam-a-antivir).

Když `dead_letter > 0`, přečti si, co v DLQ uvízlo:

```bash
sudo shpd-mail dlq                  # = queue list --state dead_letter
sudo shpd-mail queue show 123       # metadata a historie pokusů jedné zprávy
```

`doctor` vrací 1 jen při skutečném problému, varování exit kód neshodí —
hodí se do monitoringu.

Reálné scénáře a řešení jsou níže v sekci [Dead-letter replay](#dead-letter-replay).

## Upgrade

```bash
sudo shpd-mail upgrade --dry-run   # příchozí commity a plán, nic nemění
sudo shpd-mail upgrade             # pull a jen ty kroky, které diff potřebuje
```

Restartuje jen při změně kódu, závislostí nebo unit; mountů nesahá.
Podrobně `deploy/README.md` → Upgrade.

### Upgrade OS

Upgrade mezi verzemi Ubuntu (`do-release-upgrade`) vymění systémový
Python a venv routeru tím přestane fungovat — služby padají
s `ModuleNotFoundError`, Postfix mezitím poštu odkládá. Hned po upgradu
OS proto:

```bash
sudo shpd-mail upgrade      # venv znovu pro nový Python, i bez nových commitů
sudo shpd-mail doctor
```

`status` a `doctor` zastaralý venv hlásí (`venv for Python 3.12, system
python3 is 3.14`). Podrobně `troubleshooting.md` → Služby padají
s `ModuleNotFoundError` po upgradu OS.

## Systemd management

Router se ovládá přes `shipard-mail-router.target`, který sdružuje všechny tři
služby (policy, receiver, worker). Target samotný běh nespouští — jen reprezentuje
celou skupinu.

Vazby: target služby chce (`Wants=`), služby jsou jeho součástí (`PartOf=`).
`start`, `stop` a `restart` targetu tedy působí na všechny tři a při bootu
se spustí všechny tři. Zastavení, restart nebo pád **jedné** služby ostatní
nechá běžet — hlavně worker může stát (údržba, výpadek hostingu) a příjem
dál plní frontu (`docs/architecture.md` → Tři procesy). Target přitom
zůstává `active`; zastavenou službu hlásí `shpd-mail doctor` jako FAIL.

```bash
# Vše najednou
systemctl start    shipard-mail-router.target
systemctl stop     shipard-mail-router.target
systemctl restart  shipard-mail-router.target

# Jednotlivě (když chceš oprášit jen worker kvůli hotfixu);
# policy a receiver běží dál — viz Zastavení jedné služby níže
systemctl restart  shipard-mail-router-worker

# Enable at boot
systemctl enable   shipard-mail-router.target

# Disable — jen vypne start po bootu, běžící router nezastaví
systemctl disable  shipard-mail-router.target
```

### Zastavení jedné služby

Typicky worker — při ladění doručení, výpadku shpd nebo zásahu do fronty.
Příjem běží dál: policy odpovídá a receiver zapisuje poštu do fronty jako
`pending`. Po spuštění ji worker doručí.

```bash
sudo systemctl stop shipard-mail-router-worker
sudo shpd-mail status        # worker inactive, "! stopped while … is active"
sudo shpd-mail queue list --state pending
sudo systemctl start shipard-mail-router-worker
```

Zastavenou službu vrátí i `systemctl start shipard-mail-router.target`
nebo `restart` targetu. Dokud stojí, `doctor` hlásí FAIL — stejně jako
službu, která se při startu targetu nespustila (target je i tak aktivní).

Zastavení policy nebo receiveru příjem zastaví: bez policy dostávají
odesílatelé dočasnou chybu (4xx), bez receiveru Postfix drží poštu ve své
frontě a zkouší ji znovu.

**Pořadí při potížích:** nikdy nerestartuj **receiver bez pozornosti k running LMTP**
— Postfix čeká na 250 OK. Pokud receiver zabiješ v půlce přenosu, Postfix retryuje
za pár minut, není to problém, jen to generuje warning v mail logu.

## Dorazila zpráva?

Odesílatel tvrdí, že poslal zprávu, a ve zdroji dat není. Jeden příkaz:

```bash
sudo shpd-mail trace alice@example.org          # odesílatel i příjemce
sudo shpd-mail trace firma-xyz --since 7d       # vše pro zdroj dat
sudo shpd-mail trace '<abc123@example.org>'     # Message-ID (z hlaviček u odesílatele)
sudo shpd-mail trace 192.0.2.10                 # IP odesílajícího serveru
sudo shpd-mail trace 4dQbXh0LkZz1r              # queue ID Postfixu (z jeho logu)
```

Výstup je po SMTP transakcích, nejnovější první:

```
2026-12-11 09:14:02  from alice@example.org  client 192.0.2.10 (mx.example.org)  [Postfix 4dQbXh0LkZz1r]
  → firma-xyz+faktury@shipard.email  OK  (data source firma-xyz / faktury)
      queue #812 delivered 2026-12-11 09:14:09 → id in data source: 4711
      attempt 09:14:03  HTTP 503  retry  INTERNAL_ERROR: …
      attempt 09:14:08  HTTP 201  delivered
  → neznamy@shipard.email  REJECT unknown_data_source  (data source neznamy)
```

Jak číst:

| Vidíš | Znamená | Co dál |
|---|---|---|
| `REJECT unknown_data_source` | adresa ukazuje na zdroj dat, který lookup nezná | `shpd-mail lookup show <adresa>`; zdroj dat bez mail tokenu na hostingu |
| `REJECT unknown_domain` / `malformed` | doména není v `hosts`, nebo local part není `<zdroj dat>[+\|--<schránka>]` | překlep u odesílatele |
| `DEFER error` | policy spadla, Postfix to zkusí znovu | `shpd-mail logs`, `policy_handler_error` |
| `OK`, `queue #… pending` | čeká na další pokus | řádek `attempt` ukáže chybu; `next attempt` kdy |
| `OK`, `queue #… dead_letter` | doručení vzdáno | [Dead-letter replay](#dead-letter-replay) |
| `OK`, `not in the queue` | policy přijala, receiver zprávu nemá (zatím nedoručil Postfix, nebo už je smazaná úklidem) | `shpd-mail logs --postfix` |
| `antispam (rspamd): reject, score … virus: …` / `symbols: …` | zprávu odmítl antispam při SMTP (spam nebo virus), odesílající server dostal `554` | [Proč byla zpráva odmítnuta](#proč-byla-zpráva-odmítnuta) |
| `antispam (rspamd): no action …` / `add header …` | antispam zprávu pustil, do routeru ale nedorazila | `mailq`; `trace --postfix` |
| `… never reached the router — most likely refused by the antispam` | Postfix zprávu převzal po DATA, do fronty se nedostala a v historii rspamd není (krátká historie, GTUBE se do ní nezapisuje) | `trace --postfix` ukáže `milter-reject` s důvodem |
| `(estimate: …)` | verdikt a zprávu nespojilo queue ID, jen odesílatel, příjemce a čas — jen u záznamů z doby před 0.4.0 (bez dotazu policy ve fázi DATA) nebo když `main.cf` nemá `smtpd_end_of_data_restrictions` | `shpd-mail postfix check` |
| `client ? (no policy verdict)` | zpráva přišla z `mynetworks` (localhost), Postfix se policy neptal | v pořádku u lokálních testů; jinak `shpd-mail logs` (`journal_write_failed`) |
| `nothing for …` | router o zprávě neví | `--postfix` níže |

**Router o zprávě neví:** Postfix ji mohl odmítnout dřív, než se zeptal
policy (cizí doména, velikost, TLS, blacklist) — o tom ví jen jeho journal:

```bash
sudo shpd-mail trace alice@example.org --postfix --since 2d
```

`--postfix` přidá řádky `journalctl -u 'postfix*'` s hledaným
textem. Když nenajde nic ani tam, zpráva na tento server vůbec nedorazila
(MX záznam domény, chyba u odesílatele).

`--since` bere `30m`, `24h` (výchozí), `7d` nebo datum ISO; deník sahá
nejdál `journal.retention_days` (30 dní). `--json` pro skripty.

**Zpráva pro jednoho příjemce** se páruje přesně: policy dostane druhý
dotaz ve fázi END-OF-MESSAGE (`smtpd_end_of_data_restrictions`), který
už queue ID má, a uloží ho k transakci (`docs/architecture.md` →
Propojení verdiktu a zprávy). Odpověď na ten dotaz je vždy `DUNNO`.

## Antispam a antivir

Před routerem běží rspamd jako milter Postfixu s Redisem, unboundem
a ClamAV (#208 D15–D22). Instalaci a soubory, které router vlastní,
popisuje `deploy/README.md` → Antispam a antivir.

### První instalace

```bash
sudo /opt/shipard-mail-router/src/bin/shpd-mail install   # balíky, rspamd, ClamAV, hook certbotu
sudo shpd-mail postfix check                               # co se v main.cf změní
sudo shpd-mail postfix apply                               # záloha main.cf, nastavení, reload
sudo shpd-mail doctor
```

Pak certifikát (TLS níže), do `config.yaml` `postfix.tls_cert`
a `postfix.tls_key` a znovu `postfix apply`.

### `postfix check` a `postfix apply`

`check` vypíše spravované klíče, které se liší (`klíč: teď → má být`),
a skončí exit 1. `apply` je nastaví: záloha
`/etc/postfix/main.cf.shpd-mail-<čas>`, `postconf -e` jen u rozdílů,
`postfix check` (při chybě vrátí zálohu), `systemctl reload postfix`.
Ruční změnu spravovaného klíče `apply` vrátí; vlastní nastavení patří
do ostatních klíčů `main.cf`. Spusť ho po:

- nové doméně v lookupu (lookup-sync zaloguje
  `postfix_domains_out_of_sync`, `doctor` hlásí rozdíl),
- změně sekce `postfix:` v `config.yaml` (certifikát, velikost),
- upgradu, který přidá spravovaný klíč (`doctor` to ukáže).

### TLS

Certifikát musí pokrýt jméno stroje (Postfix `myhostname`), přímo nebo
wildcardem o úroveň výš (`*.example.com` pokryje `mail.example.com`).
Router čte jen cesty v `config.yaml` — odkud certifikát pochází, mu je
jedno. Dvě cesty, jak ho na stroj dostat:

- **certbot na routeru** — certifikát na jméno stroje, obnova sama,
- **certifikát nasazený ručně** — typicky wildcard, který se spravuje
  jinde a na router se kopíruje.

V obou případech platí: `config.yaml` → `postfix.tls_cert`
a `postfix.tls_key`, pak `sudo shpd-mail postfix apply`. Klíče
`smtpd_tls_cert_file` a `smtpd_tls_key_file` nastavuje `apply` — ruční
úprava `main.cf` bez `config.yaml` funguje, ale `doctor` pak certifikát
nehlídá (WARN „TLS certificate not managed“) a další `apply` ji nechá
být, jen dokud v `config.yaml` cesty nejsou.

`doctor` čte certifikát (první v souboru, tedy certifikát stroje, ne
mezilehlý): po konci platnosti a méně než 14 dní do konce je FAIL, méně
než 30 dní WARN, certifikát, který nepokryje `myhostname`, WARN. Radu
k obnově volí podle cesty: certifikát pod `/etc/letsencrypt/` obnovuje
certbot, jinde jde o certifikát nasazený ručně a `doctor` radí „renew the
certificate and copy it to <cesta>, then systemctl reload postfix“.

#### Certbot na routeru

Certifikát se vydává na jméno stroje ručně a jednou; certbot ho pak sám
obnovuje (`certbot.timer`) a deploy hook
`/etc/letsencrypt/renewal-hooks/deploy/shpd-mail-postfix` reloadne
Postfix. Ověření jména jde přes port 80, ten musí být na chvíli
dosažitelný zvenku:

```bash
sudo certbot certonly --standalone -d <jméno stroje>
```

Do `config.yaml`:

```yaml
postfix:
  tls_cert: /etc/letsencrypt/live/<jméno stroje>/fullchain.pem
  tls_key:  /etc/letsencrypt/live/<jméno stroje>/privkey.pem
```

a `sudo shpd-mail postfix apply`. FAIL v `doctor` u blížícího se konce
platnosti tu znamená, že obnova nefunguje: `systemctl status
certbot.timer`, `certbot renew --dry-run`.

#### Certifikát nasazený ručně (wildcard)

Certifikát se spravuje mimo router (třeba wildcard pro celou doménu)
a na router se kopíruje. Certbot ani port 80 router nepotřebuje; hook
certbotu, který nainstaluje `install`, nevadí — bez certifikátu certbotu
se nespustí.

```bash
sudo install -d -m 0755 /etc/ssl/shpd/<doména>
# certifikát včetně mezilehlých, klíč jen pro root:
sudo install -m 0644 fullchain.pem /etc/ssl/shpd/<doména>/fullchain.pem
sudo install -m 0600 privkey.pem   /etc/ssl/shpd/<doména>/privkey.pem
```

Do `config.yaml`:

```yaml
postfix:
  tls_cert: /etc/ssl/shpd/<doména>/fullchain.pem
  tls_key:  /etc/ssl/shpd/<doména>/privkey.pem
```

a `sudo shpd-mail postfix apply`. Obnova je ruční: nové soubory na tatáž
místa a `sudo systemctl reload postfix` (cesty se nemění, `apply` není
potřeba). Kopie musí být **aktuální** certifikát — `doctor` ukáže konec
platnosti hned po nasazení. Upozornění 30 a 14 dní před koncem
platnosti je tu jediná připomínka obnovy; u cesty mimo
`/etc/letsencrypt/` `doctor` radí ruční obnovu, ne certbot.

### DNS

Záznamy, které doména z lookupu potřebuje (jména jsou příklady):

| Záznam | Hodnota | Proč |
|---|---|---|
| `MX` domény | `10 <jméno stroje>.` | pošta pro doménu chodí sem |
| `A`/`AAAA` jména stroje | veřejná adresa | cíl MX |
| `PTR` veřejné adresy | `<jméno stroje>.` | odesílající servery reverzní záznam nekontrolují, ale bez něj vypadá stroj jako domácí připojení |
| `TXT` domény (SPF) | `v=spf1 -all` | doména sama nic neposílá — cizí server, který se za ni vydává, neprojde |
| `TXT` `_dmarc.<doména>` | `v=DMARC1; p=reject` | totéž pro hlavičku `From:` |

SPF `-all` a DMARC `p=reject` platí pro doménu, která **neposílá**.
Odchozí pošta (#204) bude potřebovat jiné hodnoty.

`doctor` pro každou doménu z lookupu ověří přes `dig`, že MX ukazuje na
`myhostname`, a reverzní záznam veřejné adresy `myhostname`. Odchylka je
jen WARN — DNS se může spravovat jinde záměrně.

### Hosting hlásí `rspamd` nebo `clamd` neaktivní

Nález `router_service_down` znamená, že služba z reportu není `active`.
Co to dělá s poštou:

| Služba | Když neběží |
|---|---|
| `postfix` | stroj nepřijímá poštu, odesílatelé to zkoušejí znovu |
| `rspamd` | pošta prochází **bez kontroly** spamu a virů (`milter_default_action = accept`) |
| `redis` | rspamd jede bez cache a historie (`trace` antispam nenajde) |
| `unbound` | DNS kontroly rspamd (RBL, SPF) selhávají, skóre je méně přesné |
| `clamd` | přílohy se neskenují, zprávy procházejí (`CLAM_VIRUS_FAIL` v historii) |
| `freshclam` | signatury virů stárnou |

```bash
sudo shpd-mail status                         # Mail services
journalctl -u rspamd -n 100 --no-pager        # nebo clamav-daemon, redis-server, unbound
sudo systemctl restart rspamd                 # po opravě
sudo rspamadm configtest                      # po vlastní úpravě v override.d/
```

`clamd` nejčastěji spadne pro nedostatek paměti (ClamAV potřebuje kolem
1 GB) — viz `docs/troubleshooting.md` → ClamAV a paměť.

### Proč byla zpráva odmítnuta

```bash
sudo shpd-mail trace alice@example.org --postfix --since 2d
```

- Řádek `antispam (rspamd): reject, score 16.2 / 15  symbols: …` — spam;
  hlavní symboly říkají proč (RBL, Bayes, SPF, …). Falešně pozitivní
  zprávy: `docs/troubleshooting.md` → Falešně pozitivní spam.
- `virus: Eicar-Signature` — ClamAV našel virus v příloze.
- Zpráva v historii rspamd není (historie drží posledních 200 zpráv
  v Redisu, testovací vzor GTUBE se do ní nezapisuje): `--postfix`
  ukáže řádek `milter-reject: END-OF-MESSAGE … 5.7.1 <důvod>`.
- Celou historii vypíše controller rspamd jen z localhostu:
  `curl -s http://127.0.0.1:11334/history | python3 -m json.tool`.
  Obsahuje předměty zpráv — nikam ji neposílej.

Podrobný log rspamd (`/var/log/rspamd/rspamd.log`) má u každé zprávy
`qid` Postfixu, takže jde dohledat i starší zprávu:
`sudo grep <queue ID> /var/log/rspamd/rspamd.log`.

## Inspekce queue

```bash
sudo shpd-mail stats                       # počty, nejstarší čekající, zaseknuté in_flight, dnešek
sudo shpd-mail stats --by-ds --days 7      # denně po zdrojích dat: ok, reject, delivered, dead_letter
sudo shpd-mail queue list --state pending  # řádky fronty bez obsahu
sudo shpd-mail queue list --ds firma-xyz --since 7d
sudo shpd-mail queue show 123              # metadata, historie pokusů, poslední chyba
sudo shpd-mail queue show 123 --eml > /tmp/123.eml   # surová zpráva (osobní údaje!)
```

`stats --by-ds` počítá v UTC dnech: verdikty podle času verdiktu,
`delivered` / `dead_letter` zprávy přijaté ten den podle jejich
současného stavu. Výpisy s adresami (`trace`, `queue list/show`) jsou
jen pod rootem; obsah zprávy vypíše jedině `queue show --eml`.

Úklid dělá jednou denně `shipard-mail-router-prune.timer` ve dvou
úrovních: obsah doručených zpráv po `queue.prune_delivered_days`
(výchozí 7) vymaže a řádek nechá, metadata (řádky doručených, pokusy,
verdikty policy) smaže po `journal.retention_days` (výchozí 30).
`pending`, `in_flight` a `dead_letter` nemaže nikdy. Výsledek běhu:
`shpd-mail logs` (event `queue_pruned`).

Přímo SQLite pro ad-hoc dotazy (jen čtení; měnit stav přes verby):

```bash
sudo -u shipard-mail-router sqlite3 /var/lib/shipard-mail-router/queue.db
sudo -u shipard-mail-router sqlite3 /var/lib/shipard-mail-router/journal.db

sqlite> SELECT verdict, reason, COUNT(*) FROM rcpt_verdicts GROUP BY 1, 2;   -- journal.db
```

### Význam stavů

| Stav          | Co znamená                                                                 |
|---------------|----------------------------------------------------------------------------|
| `pending`     | Čeká na workera. Přirozeně se pohybuje `pending → in_flight → delivered`. |
| `in_flight`   | Worker právě volá shpd API. Obvykle jen desítky ms. Dlouhodobě > 1 min = zablokovaný worker (viz níže). |
| `delivered`   | Úspěšně zpracované shpd. Obsah se drží `queue.prune_delivered_days` (7 dní), metadata `journal.retention_days` (30 dní). |
| `dead_letter` | 4 neúspěchy, nebo permanentní 4xx. Vyžaduje manuální zásah.                |

**`in_flight` zasekne-li se** (`stale > 1 min` ve `stats`): nejčastěji kvůli
restartu workera uprostřed HTTP requestu. Worker při startu `in_flight` vrací
do `pending` sám, takže první krok je `sudo systemctl restart
shipard-mail-router-worker`. Rozpracovaný pokus se v historii
(`queue show`) uzavře jako `retry` / `worker restart`.

## Dead-letter replay

DLQ nemá automatickou retry logiku (záměrně — 4xx bývají permanentní). Když je v
DLQ mail, který tam neměl být (třeba 500 kvůli dočasné shpd chybě, kterou jsi
mezitím opravil), vrať ho do fronty:

```bash
sudo shpd-mail dlq                          # id a důvod
sudo shpd-mail queue show 123               # historie pokusů
sudo shpd-mail queue retry 123              # → pending, attempt_count 0, chyby smazané
```

Worker ji zpracuje při dalším tiku (`worker.poll_interval`, 5 s). Historie
pokusů zůstává, `trace` ukáže i ty před dead letterem.

**Bulk replay** (např. všechny z jednoho DS po jeho výpadku nebo opravě
tokenu):

```bash
sudo shpd-mail queue retry --ds firma-xyz         # jen vypíše počet, nic nezmění
sudo shpd-mail queue retry --ds firma-xyz --yes
```

**Zahození** zprávy, která doručit nejde a nemá (spam na platnou adresu,
zdroj dat zrušený):

```bash
sudo shpd-mail queue drop 123               # zeptá se; ze skriptu --yes
sudo shpd-mail queue drop --ds firma-xyz --yes
```

`retry` i `drop` pracují jen s dead letterem — doručenou ani čekající
zprávu nezmění. Každá akce se zapíše do journalu (`queue_retried`,
`queue_dropped` s id, zdrojem dat a důvodem) pod identifikátorem
`shipard-mail-router-admin`:

```bash
journalctl -t shipard-mail-router-admin --since today
```

**Varování:** Když důvod DLQ byl 422 VALIDATION_ERROR kvůli trvale chybnému
obsahu mailu (např. neexistující mailbox, malformed MIME), replay skončí
okamžitě zase v DLQ. Nejdřív oprav příčinu na shpd straně (např. doplň
mailbox, nebo `bin/shpd-ds mail-router-bootstrap`).

## Rotace API tokenu

**Router napojený na hosting (lookup-sync):** rotaci udělej na hostingu —
`shpd-ds mail-router-setup --force --json` na DS a nový token vlož do
evidence hostingu (admin form, pole Mail token); do 2 minut ho stáhne
timer. Ruční edit `lookup.json` by další sync přepsal.

**Ručně spravovaný router:**

1. **Na shpd straně:** `bin/shpd-ds mail-router-setup --force` — vygeneruje nový
   `shpd_ak_...` token. Starý **zůstane platný**, dokud ho nerevokneš.
2. Edituj `/etc/shipard-mail-router/lookup.json` — nahraď `api_token`.
3. Změna se načte při dalším requestu (mtime watch). Netřeba restart routeru.
4. Ověř: `sudo shpd-mail lookup show firma-xyz@shipard.email` (token jen
   prefixem — musí sedět s novým), pak `sudo shpd-mail logs -f` + pošli
   testovací mail.
   Úspěšné doručení = nový token funguje.
5. **Až teď** revokni starý token na shpd straně.

Kdyby krok 4 selhal (401 v logu), nerevokuj starý token a zjisti, proč nový
nefunguje (překlep, chybný scope, atd.).

## Přidání / přejmenování DS

Lookup tabulka podporuje více klíčů pro jeden DS. Při přidání:

```json
"data_sources": {
  "a3f2-b8c1-d4e7-f9a0": { "api_url": "...", "api_token": "..." },
  "firma-xyz":           { "api_url": "...", "api_token": "..." }
}
```

Oba klíče směřují na stejný DS — router nerozlišuje. Pro přejmenování stačí
přidat nový klíč a nechat starý ještě chvíli aktivní, po přechodu odstranit.

Záznam smí nést `target` — kam a jak se pošta doručí
(`shpd:docs/hosting.md` §5.3, [architektura](architecture.md#cíle-doručení-208-d23d29)):
`"shpd"` (Nový Shipard, platí i když pole chybí) nebo `"legacy"` (starý
Shipard). Jiná hodnota je chyba celého lookupu: `config-check` skončí FAIL
a lookup-sync takový lookup nezapíše.

### Zdroj dat starého Shipardu (`target: legacy`)

Hosting záznamy `legacy` zatím neposílá (čeká na evidenci starých zdrojů
dat, #208 D28), takže jdou jen do ručně spravovaného `lookup.json` — na
routeru s lookup-syncem by je další sync přepsal.

1. **Ve starém Shipardu**, v adresáři zdroje dat, vyrob poštovní klíč:
   `shpd-app mail-router-key` (vypíše ho jednou, tvar `shpd_mr_…`; zdroj
   dat drží jen hash). Existující klíč přepíše jen `--rotate` — starý tím
   přestane platit; `--status` řekne, jestli klíč existuje.
2. **Na routeru** přidej záznam; `api_url` je adresa zdroje dat ve starém
   systému (`urlApp`), router k ní přidá `/papi/mailRouter`:

   ```json
   "stara-firma": {
     "api_url": "https://stara-firma.example.com",
     "api_token": "shpd_mr_…",
     "target": "legacy"
   }
   ```

3. Ověř a pošli zkušební zprávu:

   ```bash
   sudo shpd-mail config-check        # OK lookup (… DS: N shpd, 1 legacy …)
   sudo shpd-mail lookup show stara-firma--faktury@shipard.email   # target legacy
   sudo shpd-mail trace stara-firma --since 1h   # pokus „HTTP 201 delivered → legacy“
   ```

Schránka (část za `+` / `--`) jde do starého systému jako `subAddress`
beze změny; neznámá schránka tam není chyba, zpráva skončí ve výchozí
sekci. Chyby: [troubleshooting](troubleshooting.md#starý-shipard-vrací-401-nebo-404).

Změny se načtou automaticky (mtime watch), bez restartu. Kontrola obsahu
a směrování:

```bash
sudo shpd-mail config-check
sudo shpd-mail lookup show firma-xyz@shipard.email
```

**Router napojený na hosting (lookup-sync):** nové DS přibývají samy —
hosting servíruje všechny aktivní DS s mail tokenem (ds_id i web-id
slug). Ruční zásahy do `lookup.json` další sync přepíše.

## Report do hostingu

Router každých 5 minut pošle hostingu stav a denní počty
(`POST /_hosting/mail/report`, kontrakt `shipard:docs/hosting.md` §5.3a,
#208 D9–D14). Hosting z nich hlídá provoz upozorněními (`router_silent`,
`router_service_down`, `router_dead_letter`, `router_queue_stuck`,
`router_lookup_stale`) a ukazuje je adminovi v detailu routeru a DS.
Hosting router nikdy nevolá. E-mailová upozornění routeru zůstávají jako
záloha pro případ, kdy report ani hosting nejdou.

**Zapnutí:**

1. Na hostingu: řádek routeru a klíč routeru `shpd_hk_`, typicky tentýž
   jako pro lookup-sync (`shipard:docs/operations/mail-router.md` §1):

   ```bash
   sudo shpd-ds hosting-router-key --router <ndx> --generate
   ```

   Nový klíč zneplatní starý. Když už router jede na lookup-sync, použij
   klíč z `lookup_sync.api_key`, nebo nový vlož do obou sekcí.
2. Na routeru do `/etc/shipard-mail-router/config.yaml`:

   ```yaml
   report:
     url:     https://portal.example.com/api/v1/_hosting/mail/report
     api_key: shpd_hk_XXXX
     timeout: 15            # nepovinné
   ```

   `journal.retention_days` musí být aspoň 7 (okno reportu), jinak
   `config-check` hlásí chybu.
3. Ověř a zapni:

   ```bash
   sudo shpd-mail config-check
   sudo shpd-mail report --print    # report, jak by odešel; nic neodešle
   sudo shpd-mail report            # jeden běh teď a jeho log
   sudo systemctl enable --now shipard-mail-router-report.timer
   ```

`install` timer jen nainstaluje, nezapne ho. `status` ukáže timer a
poslední běh reportu, `doctor` se sekcí `report:` hlídá zapnutý timer
a úspěšný poslední běh. Bez sekce vypíše `INFO report to hosting off`.

**Co report nese:** verzi a commit instalace (`/opt/shipard-mail-router/revision`,
zapisuje ho `install` a `upgrade`), schéma databází, stav služeb
(`systemctl is-active`), čítače fronty, stav lookupu včetně času posledního
úspěšného lookup-sync (`/var/lib/shipard-mail-router/lookup-sync.json`) a
denní počty za 7 dní UTC:

- po DS (klíč z `lookup.json`) jen `accepted` (verdikt policy `ok`),
  `delivered` a `deadLetter` (zprávy přijaté ten den podle současného
  stavu),
- odmítnutí jen po dni, verdiktu (`reject`, `defer`) a důvodu, bez DS.

**Co report nenese:** adresy, Message-ID, předměty, IP klientů ani klíč DS
z odmítnuté adresy (`unknown_data_source`). Kontrola: `sudo shpd-mail
report --print`. Stejné počty i s odmítnutými klíči ukáže lokálně
`shpd-mail stats --by-ds`.

**Chyby** (výpadek hostingu příjem ani doručování neovlivní):

| Odpověď | Log | Exit | Co dělat |
|---|---|---|---|
| 200 | `report_sent` (INFO) | 0 | nic |
| 200 s `unknownKeys` > 0 | `report_unknown_keys` (WARNING, `count`) | 0 | hosting nezná některé klíče DS (DS mimo hosting nebo už smazaný); hosting je přeskočí |
| síťová chyba, timeout, 5xx | `report_failed` (WARNING, `reason`) | 0 | dočasné; trvá-li, hosting po 15 min hlásí `router_silent` |
| 404 | `report_failed` (WARNING, `reason=endpoint_missing`) | 0 | hosting ještě nemá endpoint reportu (starší verze shpd) |
| 401 | `report_rejected` (ERROR, `status`, `code`) | 1 | špatný nebo revokovaný klíč routeru |
| 413 | `report_rejected` (ERROR) | 1 | tělo nad 256 KB; `bytes` v logu |
| 422 | `report_rejected` (ERROR, `code`, `details`) | 1 | hosting report odmítl; `details` nese cesty nálezů |

Klíč se do logu nikdy nedostane, ani prefixem. Unit s exit 1 skončí jako
`failed`, což ukáže `status` (`report last run: … (exit-code)`) i `doctor`.

## Kapacita a limity

**Disk — sleduj:**

```bash
df -h /var/lib/shipard-mail-router    # queue.db + journal.db + WAL
df -h /run                            # sockety, zanedbatelné
df -h /var/log                        # journald
```

Objem `queue.db` určuje obsah zpráv za posledních
`queue.prune_delivered_days` (7 dní) plus dead lettery; metadata
(30 dní) a `journal.db` (jeden řádek na RCPT, ~300 B) jsou proti tomu
malé. Úklid uvolní místo uvnitř souboru, soubor sám se nezmenší —
SQLite volné stránky znovu použije.

**Queue size alerty:** `alerts.queue_size_threshold` v `config.yaml` (default 100).
Když `pending > 100`, pošle se mail admin-adresám. Throttle 30 min.

**Message size limit:** 25 MB (Postfix, `message_size_limit = 26214400`). Mail
větší → Postfix ho odmítne v SMTP.

**Počet příloh:** bez limitu, ale warning v logu při > 50. Praktický limit dá
shpd při uploadu.

## Přidání dalšího workera (škálování)

Default je 1 worker. SQLite `BEGIN IMMEDIATE` v `dequeue_batch` zabrání
double-fetch. Přidání N-tého workera:

```bash
# /etc/systemd/system/shipard-mail-router-worker-2.service
# (zkopíruj shipard-mail-router-worker.service a přejmenuj)

systemctl daemon-reload
systemctl enable --now shipard-mail-router-worker-2
```

Ověř, že oba zpracovávají:

```bash
sudo shpd-mail logs -f
```

Kopie si ponechá `PartOf=shipard-mail-router.target` (stop a restart
targetu, tedy i `upgrade`, ji zastaví a restartuje) a `WantedBy=` v sekci
`[Install]` (`enable` ji přidá do `shipard-mail-router.target.wants/`, takže
ji target spustí při bootu i při `systemctl start`). Zastavení nebo pád
jednoho workera ostatní služby nezastaví. Takový unit není
v `deploy/systemd/` a `doctor` ho nekontroluje.

Doporučená hranice pro uvažování o druhém workeru: trvalý `pending > 50`.

## Backup a restore

### Backup

Před major ops (upgrade, velká úprava queue):

```bash
sudo -u shipard-mail-router sqlite3 /var/lib/shipard-mail-router/queue.db \
    ".backup /tmp/queue-backup-$(date +%F).db"
sudo -u shipard-mail-router sqlite3 /var/lib/shipard-mail-router/journal.db \
    ".backup /tmp/journal-backup-$(date +%F).db"

# Konfigurace:
cp -a /etc/shipard-mail-router /tmp/shipard-mail-router-config-$(date +%F)
```

### Restore

```bash
systemctl stop shipard-mail-router.target
cp /tmp/queue-backup-YYYY-MM-DD.db /var/lib/shipard-mail-router/queue.db
chown shipard-mail-router:shipard-mail-router /var/lib/shipard-mail-router/queue.db
systemctl start shipard-mail-router.target
```

`journal.db` se obnovuje stejně; ztráta deníku pošty nevadí (jen
`trace` přijde o historii verdiktů), ztráta `queue.db` ano.

**Pozor:** SQLite má WAL soubory `queue.db-wal` a `queue.db-shm` vedle
hlavního souboru. Backup pomocí `.backup` je konzistentní, plain `cp` není.

Záloha ze starší verze schématu se po startu sama zmigruje; záloha z
novější verze než nasazený kód se odmítne (`schema_too_new`) — nasaď
nejdřív odpovídající kód.

## Logy

Všechny služby logují do journaldu jako JSON, jeden záznam na řádek:

```bash
sudo shpd-mail logs -f              # všechny unity shipard-mail-router*
sudo shpd-mail logs -n 500          # posledních 500 řádků
sudo shpd-mail logs -f --postfix    # + Postfix (postfix.service, starší postfix@-.service)

# jedna služba nebo časové okno — přímo journalctl:
journalctl -u shipard-mail-router-worker --since "1 hour ago"
```

Klíčové eventy (hledej `msg=...`):

| Event              | Význam                                                      |
|--------------------|-------------------------------------------------------------|
| `mail_enqueued`    | Přijato LMTP, zapsáno do queue.                             |
| `mail_duplicate`   | Přišlo znovu, idempotency zabránilo duplikátu.              |
| `processing`       | Worker začal zpracovávat.                                   |
| `delivered`        | Úspěch — zdroj dat vrátil 201 (`target` = `shpd` / `legacy`, `message_id`, `replay`). |
| `retry_scheduled`  | 5xx, timeout nebo síť, zařadí se za N minut zpět.           |
| `shpd_timeout`, `shpd_http_error` | Nový Shipard neodpověděl v `http_timeout` / síťová chyba (`ds_id`, `err`) — retry. |
| `legacy_timeout`, `legacy_http_error` | Totéž pro starý Shipard (`target: legacy`). |
| `dead_letter`      | Překročen max_attempts nebo 4xx.                            |
| `policy_verdict`   | Verdikt RCPT: `reject` a `defer` na INFO (s `reason`, `recipient`, `sender`, `client_address`), `ok` jen na DEBUG. Úplný záznam je v `journal.db` (`trace`). |
| `policy_handler_error` | Výjimka při vyhodnocení — Postfix dostal `DEFER_IF_PERMIT`. |
| `journal_write_failed` | Zápis verdiktů do `journal.db` selhal nebo nestíhá; `dropped` záznamů zahozeno. Verdikty to neovlivní. [Troubleshooting](troubleshooting.md#deník-se-nezapisuje-journal_write_failed). |
| `lookup_loaded`    | Lookup reload po změně `lookup.json`.                       |
| `lookup_invalid`   | `lookup.json` neprošel validací — reload odmítnut, policy odpovídá DEFER (Postfix zkusí znovu); `shpd-mail config-check` ukáže proč. |
| `alert_sent`       | Alert mail odeslán adminovi.                                |
| `lookup_sync_unchanged` | lookup-sync: hosting vrátil 304, soubor beze změny.    |
| `lookup_sync_updated`   | lookup-sync: nový obsah atomicky zapsán.               |
| `lookup_sync_failed`    | lookup-sync: síť/HTTP/validace selhala — jede se na stale lookup. |
| `lookup_sync_empty_data_sources` | lookup-sync: hosting poslal prázdný seznam DS (zapsáno, ale podezřelé). |
| `lookup_sync_state_write_failed` | lookup-sync: čas posledního úspěšného ověření (`lookup-sync.json`) nešel zapsat; synchronizace proběhla. |
| `report_sent`      | Report do hostingu přijat (`bytes`, `data_sources`, `refusals`). |
| `report_unknown_keys` | Hosting nezná `count` klíčů DS z reportu a přeskočil je. |
| `report_failed`    | Report neodešel: síť, timeout, 5xx nebo 404 (`reason`, `status`) — exit 0, příště znovu. |
| `report_rejected`  | Hosting report odmítl (401, 413, 422; `status`, `code`, `details`) — exit 1. [Report do hostingu](#report-do-hostingu). |
| `report_build_failed` | Report nešel sestavit (databáze, schéma) — exit 1. |
| `queue_pruned`     | Denní úklid: `content_pruned` zpráv bez obsahu (starší než `content_days`), `rows_deleted` řádků a `attempts_deleted` pokusů, `verdicts_deleted` verdiktů a `eod_records_deleted` záznamů fáze DATA (starší než `retention_days`). `deleted` = `rows_deleted` (dřívější název pole). |
| `policy_end_of_message` | Dotaz policy ve fázi END-OF-MESSAGE (`instance`, `queue_id`, `recipient_count`, `size`) — jen na DEBUG; odpověď vždy `DUNNO`. |
| `postfix_domains_out_of_sync` | lookup-sync: `hosts` nového lookupu a `virtual_mailbox_domains` Postfixu se liší (`missing_in_postfix`, `extra_in_postfix`) — `sudo shpd-mail postfix apply`. |
| `postfix_domains_unknown` | lookup-sync nemohl zjistit domény Postfixu (`postconf` chybí) — jen DEBUG. |
| `postfix_applied`  | `shpd-mail postfix apply` změnil klíče `main.cf` (`keys`, `backup`). Identifikátor `shipard-mail-router-admin`. |
| `postfix_apply_failed` | `postfix apply` selhal (`err`); `main.cf` vrácen ze zálohy. Identifikátor `shipard-mail-router-admin`. |
| `rspamd_config_installed` | `install`/`upgrade` přepsal soubory v `/etc/rspamd/local.d/` (`files`). Identifikátor `shipard-mail-router-admin`. |
| `queue_retried`    | Správce vrátil dead letter do fronty (`id`, `ds_id`, `reason`). Identifikátor `shipard-mail-router-admin`. |
| `queue_dropped`    | Správce smazal dead letter (`id`, `ds_id`, `reason`). Identifikátor `shipard-mail-router-admin`. |
| `schema_too_new`   | Databáze má novější schéma než kód (návrat na starší verzi) — proces skončil. |

`queue_retried`, `queue_dropped`, `postfix_applied`, `postfix_apply_failed`
a `rspamd_config_installed` zapisuje CLI, ne služba — `shpd-mail logs` je
neukáže, hledej `journalctl -t shipard-mail-router-admin`.

**Zdravý log při provozu** vypadá jako: `lookup_loaded` (při startu), pak stream
`mail_enqueued`, `processing`, `delivered`, sem tam `policy_verdict` s odmítnutím.
Nic varovného.

**Nezdravý log:** opakovaný `retry_scheduled` na stejném id, `dead_letter`,
`alert_sent`, nebo `WARNING`/`ERROR` level.

## Chaos testing checklist (před produkcí)

Před tím, než pustíš na router externí maily, projdi tyto scénáře:

- [ ] **shpd down během doručení** — `systemctl stop shpd` na shpd straně,
      pošli mail, zkontroluj, že jde do `pending` s rostoucím `attempt_count`.
      Po `systemctl start shpd` se během 1–30 min doručí.
- [ ] **Worker restart uprostřed** — pošli mail, rychle `systemctl restart worker`.
      Mail buď ještě nebyl odeslán (zůstane `pending`) nebo byl odeslán a shpd
      ho díky idempotency klíči nezduplikuje.
- [ ] **Neplatný token** — dočasně zneplatni token v shpd, pošli mail, nech
      worker 4× retrynout → DLQ → e-mail alert dorazí.
- [ ] **25 MB attachment** — pošli velký mail, zkontroluj že projde plnou pipeline.
- [ ] **Mail bez Message-ID** — pošli raw přes netcat bez Message-ID, zkontroluj,
      že projde (idempotency se jen neaplikuje).
- [ ] **Policy reject** — mail na neznámé DS → `550` během SMTP, neenqueue.
- [ ] **Prune** — ručně posuň `delivered_at` o 10 dní zpátky, spusť
      `sudo systemctl start shipard-mail-router-prune.service`, ověř, že
      `queue show` hlásí vymazaný obsah a metadata zůstala
      (`queue_pruned` v `shpd-mail logs`).
- [ ] **Trace** — pošli zprávu na existující a na neexistující zdroj dat;
      `shpd-mail trace <odesílatel>` ukáže doručení i odmítnutí s důvodem.
- [ ] **Spam a virus** — GTUBE a EICAR z cizího stroje (`deploy/README.md`
      → Smoke test) skončí `554` při SMTP, `trace` řekne proč.
- [ ] **Podvržené hlavičky** — zpráva s `X-Spam: No` a vlastním
      `X-Spamd-Result` dorazí do zdroje dat jen s hlavičkami rspamd.
- [ ] **clamd stojí** — `systemctl stop clamav-daemon`, zpráva s přílohou
      projde, `status` a report hlásí `clamd` neaktivní.

## Deinstalace (pro potřeby čisté re-instalace)

```bash
# 1. Zastavit a disable services a timery
systemctl disable --now shipard-mail-router.target \
    shipard-mail-router-lookup-sync.timer shipard-mail-router-prune.timer \
    shipard-mail-router-report.timer

# 2. Postfix: vrátit main.cf z první zálohy `postfix apply`, nebo ručně
#    odebrat spravované klíče (deploy/README.md → Postfix)
ls /etc/postfix/main.cf.shpd-mail-*
systemctl reload postfix

# 2a. Konfigurace rspamd a hook certbotu, které patří routeru
#     (balíky rspamd, ClamAV, … zůstanou; apt purge podle potřeby)
rm -f /etc/rspamd/local.d/{actions,greylist,redis,milter_headers,antivirus}.conf \
      /etc/rspamd/local.d/{options,worker-proxy}.inc
rm -f /etc/letsencrypt/renewal-hooks/deploy/shpd-mail-postfix
systemctl restart rspamd

# 3. Backup queue a deníku, kdyby něco (služby stojí, cp stačí):
cp /var/lib/shipard-mail-router/queue.db /tmp/queue-$(date +%F).db
cp /var/lib/shipard-mail-router/journal.db /tmp/journal-$(date +%F).db

# 4. Odmontovat bind mount (pokud existuje)
umount /var/spool/postfix/var/run/shipard-mail-router 2>/dev/null
sed -i '/shipard-mail-router/d' /etc/fstab

# 5. Smazat
rm -rf /opt/shipard-mail-router
rm -rf /etc/shipard-mail-router
rm -rf /var/lib/shipard-mail-router
rm -f  /etc/systemd/system/shipard-mail-router-*.service
rm -f  /etc/systemd/system/shipard-mail-router-*.timer
rm -f  /etc/systemd/system/shipard-mail-router.target
rm -f  /usr/bin/shpd-mail
systemctl daemon-reload

# 6. Uživatel (opce)
userdel shipard-mail-router
```

Po tomhle jde bootstrap z `README.md` (`git clone` + `shpd-mail install`)
pustit znovu na zelené louce.
