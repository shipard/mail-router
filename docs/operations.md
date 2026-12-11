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
| `(estimate: …)` | verdikt a zprávu nespojilo queue ID, jen odesílatel, příjemce a čas — u zprávy pro jednoho příjemce vždy (policy queue ID nedostane) | běžné; při pochybnosti porovnej Message-ID přes `queue show` |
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
  "4l3j-z0bz-kz39-echj": { "api_url": "...", "api_token": "..." },
  "firma-xyz":           { "api_url": "...", "api_token": "..." }
}
```

Oba klíče směřují na stejný DS — router nerozlišuje. Pro přejmenování stačí
přidat nový klíč a nechat starý ještě chvíli aktivní, po přechodu odstranit.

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
| `delivered`        | Úspěch — shpd vrátil 201.                                   |
| `retry_scheduled`  | shpd 5xx, zařadí se za N minut zpět.                        |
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
| `queue_pruned`     | Denní úklid: `content_pruned` zpráv bez obsahu (starší než `content_days`), `rows_deleted` řádků a `attempts_deleted` pokusů, `verdicts_deleted` verdiktů (starší než `retention_days`). `deleted` = `rows_deleted` (dřívější název pole). |
| `queue_retried`    | Správce vrátil dead letter do fronty (`id`, `ds_id`, `reason`). Identifikátor `shipard-mail-router-admin`. |
| `queue_dropped`    | Správce smazal dead letter (`id`, `ds_id`, `reason`). Identifikátor `shipard-mail-router-admin`. |
| `schema_too_new`   | Databáze má novější schéma než kód (návrat na starší verzi) — proces skončil. |

`queue_retried` a `queue_dropped` zapisuje CLI, ne služba — `shpd-mail
logs` je neukáže, hledej `journalctl -t shipard-mail-router-admin`.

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

## Deinstalace (pro potřeby čisté re-instalace)

```bash
# 1. Zastavit a disable services a timery
systemctl disable --now shipard-mail-router.target \
    shipard-mail-router-lookup-sync.timer shipard-mail-router-prune.timer \
    shipard-mail-router-report.timer

# 2. Postfix back to default (otevři main.cf, odstraň blok shipard-mail-router)
systemctl reload postfix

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
