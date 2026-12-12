# Architektura

## Přehled

```
                    Internet
                       ↓
               ┌───────────────┐
               │   Postfix     │  :25 (SMTP)
               │   (smtpd)     │
               └───────┬───────┘
                       │ smtpd_recipient_restrictions
                       │ check_policy_service
                       ↓
               ┌───────────────┐   unix:/var/run/shipard-mail-router/
               │ policy server │   policy.sock  (text protocol)
               └───────┬───────┘── verdikty (dávkou) → journal.db
                       │ lookup.json → OK / REJECT
                       ↓
               ┌───────────────┐   DATA
               │   Postfix     │── smtpd_end_of_data_restrictions → policy
               │               │   (vždy DUNNO, queue ID → journal.db)
               │               │── smtpd_milters → rspamd :11332
               └───────┬───────┘   (Redis, unbound, ClamAV) → 554 / X-Spam*
                       │ virtual_transport = lmtp:unix:…/lmtp.sock
                       │ LMTP
                       ↓
               ┌───────────────┐
               │ LMTP receiver │   durable write → queue.db
               │               │   2xx ACK až po COMMIT
               └───────┬───────┘
                       │
                       ↓
              ┌─────────────────┐
              │   queue.db      │   SQLite WAL
              │ (pending|       │   UNIQUE(idempotency_key)
              │  in_flight|     │
              │  delivered|     │
              │  dead_letter)   │
              └────────┬────────┘
                       │ poll every 5s
                       ↓
               ┌───────────────┐
               │    worker     │   klient podle lookupu (target)
               │               │   backoff [0, 60, 300, 1800]s, MAX=4
               └───────┬───────┘
          target: shpd │            target: legacy
            ┌──────────┴──────────┐
            ↓                     ↓
   Nový Shipard               starý Shipard
   POST /api/v1/_mail/        POST /papi/mailRouter
   incoming (multipart)       (surové .eml)
```

## Tři procesy — proč

Vše běží jako tři samostatné systemd services (jeden codebase, různé entry pointy):

- **policy server** — Postfix drží SMTP session otevřenou a čeká na verdict do
  ~5 s. Policy server musí odpovídat sub-ms, proto je to samostatný lehký
  asyncio proces bez síťových závislostí (jen čte lookup.json).
- **LMTP receiver** — Postfix čeká na `250 OK`. My nesmíme ACK dokud není mail
  v SQLite (jinak ztratíme mail při crashi). Durable write před ACK.
- **worker** — Dělá pomalé věci (HTTP, retry, backoff). Pokud worker crashne
  nebo restartuje, příjem dál běží. Queue je nárazník.

Monolitní verze byla zvažovaná a zamítnutá: jeden crash (HTTP timeout v 500)
by zastavil příjem.

Totéž platí pro vazbu unit: `shipard-mail-router.target` služby spouští
přes `Wants=` (ne `Requires=`) a služby jsou `PartOf=` targetu. Stop
a restart targetu tak ovládají všechny tři, ale ruční zastavení workeru
nezastaví target ani příjem (`docs/operations.md` → Zastavení jedné služby).

## Oneshoty z timerů

Vedle tří služeb běží krátké oneshoty ze systemd timerů. Se službami
mluví jen přes soubory a databáze, nikdy přímo:

| Oneshot | Timer | Co dělá |
|---|---|---|
| `lookup-sync` | à 2 min, volitelný | `GET /_hosting/mail/lookup` → validace → atomický zápis `lookup.json` (D4) |
| `prune` | denně | úklid obsahu a metadat podle uchování (U8) |
| `report` | à 5 min, volitelný | stav a denní počty → `POST /_hosting/mail/report` (#208 D9–D14) |

## Antispam před routerem (#208 D15–D22)

Kontrolu spamu a virů dělá **rspamd jako milter Postfixu**, ne router:
router zůstává bez obsahové logiky a zprávu dostane až po verdiktu.

- **Kdy:** milter vyhodnotí zprávu po DATA, ještě během SMTP. Spam
  (skóre ≥ 15) a virus Postfix odmítne `554 5.7.1` — odesílající server
  dostane odmítnutí, žádná zpráva se neztratí potichu. Skóre ≥ 6 projde
  s `X-Spam: Yes` (D15). Greylisting je vypnutý.
- **Hlavičky (D22):** rspamd přidá `X-Spamd-Result`, `X-Spamd-Bar`
  a `X-Spam` a jejich stejnojmenné kopie ze vstupu odstraní. Shipard jim
  proto může věřit (#211).
- **Antivir (D16):** modul `antivirus` přes socket `clamd`, jen přílohy.
  Selhání skeneru zprávu neodmítne. `antispam.antivirus: false` ho vypne
  bez změny `main.cf`.
- **Výpadek:** `milter_default_action = accept` — když rspamd neběží,
  pošta prochází neskenovaná místo toho, aby stála. Hosting to uvidí
  v reportu (`services`, D20).
- **Konfigurace** je v repu (`deploy/rspamd/local.d/`), `install`
  a `upgrade` ji kopírují, `doctor` hlídá rozdíl. Prahy jsou
  v `actions.conf`, ne v kódu. Klíče `main.cf` počítá
  `mail_router.postfix.desired_keys()` pro `postfix check`, `apply`
  i `doctor` (D17).
- **Pořadí v Postfixu** (ověřeno na 3.10.6): `smtpd_end_of_data_restrictions`
  se vyhodnotí **před** verdiktem milteru. Policy tedy zapíše
  END-OF-MESSAGE i pro zprávu, kterou rspamd vzápětí odmítne — podle
  toho `trace` pozná zprávu odmítnutou antispamem (zápis z fáze DATA bez
  řádku fronty).

Router se rspamd nemluví při příjmu vůbec; jen `trace` čte historii
z controlleru `127.0.0.1:11334` (`mail_router/rspamd.py`, U38). rspamd
3.8 v historii queue ID nemá, `trace` zprávu hledá podle odesílatele,
příjemců, času a velikosti (`size` z dotazu END-OF-MESSAGE se shoduje
s velikostí v historii — rozliší i zprávy odeslané v téže sekundě).

### Report do hostingu (#208 D9–D14)

Kontrakt `shipard:docs/hosting.md` §5.3a. Směr zůstává push od routeru,
hosting router nikdy nevolá. Tok dat:

```
queue.db, journal.db ──→ stats.report_counts() ─┐  (dny UTC, 7 dní)
queue.db ───────────────→ status.queue_summary() ├→ report.build() → POST /_hosting/mail/report
lookup.json, lookup-sync.json → status ──────────┤   klíč routeru shpd_hk_
systemctl is-active, /opt/…/revision ────────────┘
```

- **Počty jen na jednom místě.** `stats.report_counts()` a
  `daily_counts()` (`shpd-mail stats`) stojí na stejných dvou dotazech.
  Report posílá po DS jen `accepted`, `delivered` a `deadLetter`;
  odmítnutí jen po dni, verdiktu a důvodu. U `unknown_data_source` je
  klíč DS cizí řetězec z adresy, a ten router neopustí (D3, D11).
- **Čas posledního úspěšného lookup-sync (U25).** Mtime `lookup.json` se
  mění jen se změnou obsahu, takže neříká, jestli hosting ještě odpovídá.
  Proto lookup-sync po každém 200 i 304 zapíše
  `/var/lib/shipard-mail-router/lookup-sync.json` (`{"lastOkAt": …}`).
  Selhání zápisu je varování, ne chyba synchronizace.
- **Commit instalace (U26).** Služba git nad checkoutem spustit nemusí,
  proto `install` a `upgrade` při každém běhu zapíší
  `/opt/shipard-mail-router/revision` (root, 0644). Report z něj bere
  `router.revision`, `status` taky, git je jen záloha.
- **Databáze** otevírá report jako admin verby (`status.Stores`), takže
  případnou migraci udělá stejně jako kterýkoli proces. Proto má unit
  `ReadWritePaths=/var/lib/shipard-mail-router`; SQLite ve WAL navíc
  i při čtení zapisuje do `-shm`.
- **Výpadek hostingu** příjem ani doručování neovlivní: síťová chyba, 5xx
  a 404 jsou varování s exit 0, odmítnutí (401, 413, 422) chyba s exit 1,
  aby ji ukázal `status` a `doctor`.

## Adresová logika

Formát: `<ds-id>[{+|--}mailbox]@<domain>`

- **ds-id** je hash-id (`4l3j-z0bz-kz39-echj`) nebo web-id slug (`firma-xyz`).
- **Separátor** — první výskyt `+` nebo `--` v local-part ukončuje ds-id; zbytek
  je mailbox (volitelný).

Důvod pro dva separátory: `+` funguje všude, ale některé spam filtry ho
normalizují pryč. `--` je bezpečný fallback. Viz diskuzi ze 17. 4. 2026.

Implementace: `mail_router.address.parse_recipient()`.

## Cíle doručení (#208 D23–D29)

Záznam zdroje dat v `lookup.json` nese `target` (`shpd:docs/hosting.md`
§5.3): `shpd` (Nový Shipard, chybějící pole) nebo `legacy` (starý Shipard).
Worker podle něj vybere klienta na jednom místě (`Worker._process`,
slovník `clients` sestavený v `cli._run_worker`):

| `target` | Klient | Požadavek | Kontrakt |
|---|---|---|---|
| `shpd` | `ShpdClient` | `POST <api_url>/api/v1/_mail/incoming`, multipart s rozebranými poli a přílohami | `shipard:docs/mail/api-contract.md` |
| `legacy` | `LegacyClient` | `POST <api_url>/papi/mailRouter?subAddress=<schránka>`, tělo surové `.eml` (`message/rfc822`) | `shipard-old:modules/wkf/core/docs/mail-router.md` |

Oba klienti mají stejné rozhraní (`send(...) -> DeliveryResult`), posílají
`Authorization: Bearer <api_token>` a odpověď (stejný tvar na obou
stranách) čte jedna funkce `client.interpret_response`. Fronta, deník,
retry, dead letter, upozornění a report jsou společné; `attempts.target`
zaznamená, kam pokus šel, a ukáže ho `trace` i `queue show`. Report do
hostingu počítá doručení pod klíčem zdroje dat beze změny formátu — staré
zdroje dat hosting zatím nezná (`unknownKeys`), spáruje je evidence
(#208 D28).

Jiná hodnota `target` je chyba celého lookupu (`lookup_problems`):
lookup-sync ho nezapíše a router jede na posledním platném.

## Idempotence

Klíč: `sha256(domain + "/" + local_part + "/" + message_id)`.

- Generuje ho LMTP receiver při enqueue.
- SQLite `UNIQUE(idempotency_key)` zabrání duplicitní enqueue, pokud Postfix
  retryuje kvůli 451 po DB selhání.
- Klíč se posílá i v HTTP headeru `X-Idempotency-Key` → shpd vrátí uloženou
  odpověď při replay (`idempotent_replay: true`) bez duplikátu záznamu.
- Mail bez RFC `Message-ID` → stabilní klíč nevznikne; interně ukládáme
  `nomid-<uuid4>` pro unikátní index. Nový Shipard ho v headeru nedostane
  (header je tam volitelný), starý Shipard header vyžaduje, takže dostane
  `nomid-…` — opakování téže položky fronty je pak replay.

## Retry / dead-letter

- 201 → `delivered` (i `idempotent_replay`); jiné 2xx a 3xx → `dead_letter`.
- 4xx → `dead_letter` ihned (retry nepomůže).
- 5xx, timeout, connection error → retry s backoff `[0, 60, 300, 1800]` s.
  Po `max_attempts` (default 4) → `dead_letter`.

Dead-letter neexpiruje — admin ho řeší přes `shpd-mail queue retry`
nebo `queue drop` (jen nad dead letterem, hromadně jen s `--yes`).
Úklid doručených dělá jednou denně `shipard-mail-router-prune.timer`
ve dvou úrovních — viz [Uchování](#uchování-u8).

## Durability

- SQLite v `journal_mode=WAL`, `synchronous=NORMAL`.
- `BEGIN IMMEDIATE` v `dequeue_batch` — žádná race mezi více workery.
- Crash workera během HTTP calla → řádek zůstane `in_flight`. Při startu
  worker `requeue_in_flight()` vrátí vše zpět na `pending` a rozpracovaný
  pokus uzavře v historii jako `retry` / `worker restart`. Idempotency na
  shpd straně chrání před duplikátem.
- Pokus o doručení (`attempts`) se zapisuje ve stejné transakci jako změna
  stavu řádku — historie a stav se nemůžou rozejít.

## Deník příjmu (#208 D3)

Na otázku „dorazila zpráva od X pro zdroj dat Y?“ odpovídá
`shpd-mail trace` (`mail_router/trace.py`) ze dvou databází.

### Dvě databáze — proč (U9)

| Databáze | Kdo píše | Co v ní je |
|---|---|---|
| `queue.db` | receiver, worker | `queue` (zpráva + metadata), `attempts` (každé volání zdroje dat) |
| `journal.db` | policy | `rcpt_verdicts` (verdikt každého RCPT TO, i odmítnutí), `eod_records` (dotaz END-OF-MESSAGE: queue ID, počet příjemců, velikost) |

Policy musí odpovídat okamžitě; kdyby psala do `queue.db`, čekala by na
zámek fronty (`BEGIN IMMEDIATE` workera) i na disk. Proto má vlastní
databázi a ani do ní nepíše v cestě verdiktu: `JournalBuffer`
(`mail_router/journal.py`) drží verdikty v paměti a úloha na pozadí je
zapíše dávkou (každou sekundu nebo po 100) z vlákna. Zaseknutý disk
blokuje jen to vlákno; buffer drží nejvýš 10 000 záznamů, přebytek zahodí.

**Chyba deníku nikdy nezmění verdikt** ani ho nezdrží: selhaný zápis =
`event=journal_write_failed` a zahozená dávka. Pád procesu smí ztratit
poslední sekundu verdiktů. `journal.db` otevírá až vlákno při prvním
zápisu — rozbitý deník nezabrání policy startovat.

### Co se zapisuje (U10)

Verdikt: čas, `instance`, `queue_id`, `client_address`, `client_name`,
`helo_name`, odesílatel, příjemce, rozpoznaný zdroj dat a schránka (i u
odmítnutí, je-li adresa rozpoznatelná), `ok` / `reject` / `defer`
a důvod: `unknown_domain`, `malformed`, `unknown_data_source`,
`empty_recipient`, `error`. Fronta navíc drží `message_id`, velikost,
queue ID Postfixu, `picked_at` a historii pokusů (čas, HTTP status,
výsledek, chyba, `idempotent_replay`).

**Předmět ani obsah se do deníku nezapisují.** Obsah zprávy je jen ve
frontě a vypíše ho jedině `shpd-mail queue show <id> --eml` (U15). Nic
z toho neopouští stroj — ven půjdou nanejvýš agregované počty
(`mail_router/stats.py`, etapa 3).

### Propojení verdiktu a zprávy (U13)

Klíčem je **queue ID Postfixu**:

- **Policy** ho dostává v atributu `queue_id`, ale u prvního příjemce
  transakce je prázdný: s výchozím `smtpd_delay_open_until_valid_rcpt = yes`
  Postfix otevírá frontový soubor až po prvním přijatém RCPT. Od druhého
  RCPT dál `queue_id` chodí. Všechny požadavky jedné SMTP transakce sdílí
  atribut `instance` — přes něj `trace` přenese queue ID i na prvního
  příjemce a výpis seskupí po transakcích.
- **Receiver** ho čte z nejvyšší hlavičky `Received:`, kterou přidá
  Postfix při přijetí (`… by <host> (Postfix) with ESMTPS id <queue ID> …`).
  `XFORWARD` (`lmtp_send_xforward_command`) by vyžadoval rozšířit LMTP
  server o ohlášení `XFORWARD` v odpovědi na `LHLO` a nepřinesl by nic
  navíc; hlavička je k dispozici vždy, když zprávu přijal náš Postfix.
  Když nejvyšší `Received:` není od Postfixu (např. jiný filtr před
  routerem), queue ID je `NULL`.

**Zpráva pro jediného příjemce** (nejčastější případ) queue ID
z fáze RCPT nemá — není žádný další RCPT, který by ho přinesl. Proto se
Postfix ptá policy podruhé, ve fázi END-OF-MESSAGE
(`smtpd_end_of_data_restrictions`, #208 D19, U37):

- Tam `queue_id` už je, se stejným `instance` jako verdikty RCPT. Policy
  zapíše `instance`, `queue_id`, `recipient_count` a `size` do tabulky
  `eod_records` (tímtéž dávkovým bufferem jako verdikty) a **vždy**
  odpoví `DUNNO` — o zprávě jako celku router nerozhoduje, chyba deníku
  odpověď nemění.
- `trace` vezme queue ID transakce z `eod_records` a spáruje každý
  verdikt s řádkem fronty přesně.
- Stejně tak `DUNNO` dostane každý jiný stav než RCPT.

Kde ID na jedné ze stran chybí (zpráva bez Postfixové hlavičky, záznamy
z doby před 0.4.0), `trace` páruje podle odesílatele, příjemce a času
(±2 min) a výsledek označí jako odhad. Řádek fronty, jehož queue ID
patří jiné transakci, se odhadem nepřiřadí.

Ověřeno 2026-12-11 (Postfix 3.10.6): zpráva pro jednoho příjemce dává
dotaz END-OF-MESSAGE s `queue_id`, `recipient=<adresa>`,
`recipient_count=1` a `size`; pro více příjemců je `recipient` prázdný.

Ověřeno na Postfixu 3.10.6 (Ubuntu 26.04 LTS, 2026-12-11): zpráva pro
tři příjemce → tři verdikty se stejným `instance`, `queue_id` prázdné
u prvního, `4F6A6A265` u dalších dvou; obě zprávy ve frontě mají
`postfix_queue_id` `4F6A6A265` z hlavičky
`Received: … by <host> (Postfix) with ESMTP id 4F6A6A265`.

**Pošta z `mynetworks` se policy neptá:** `smtpd_recipient_restrictions`
začíná `permit_mynetworks`, takže zpráva z localhostu (`swaks` na
stroji, lokální skripty) nemá v deníku žádný verdikt — neznámého
příjemce pak odmítne až receiver v LMTP (`550 5.1.1`, Postfix pošle
bounce). `trace` takovou zprávu ukáže z fronty, seskupenou podle queue
ID, s „no policy verdict“. Testovat policy je proto nutné z adresy mimo
`mynetworks`.

### Uchování (U8)

| Co | Jak dlouho | Kdo maže |
|---|---|---|
| obsah doručené zprávy (`raw_eml`) | doručení + `queue.prune_delivered_days` (7) | prune: obsah vymaže, nastaví `content_pruned_at`, řádek zůstane |
| řádek doručené zprávy + jeho pokusy | doručení + `journal.retention_days` (30) | prune (pokusy přes `ON DELETE CASCADE`) |
| verdikty policy a záznamy fáze DATA | `journal.retention_days` (30) | prune |
| `pending`, `in_flight`, `dead_letter` | dokud se nevyřeší | nikdy automaticky; dead letter jen `queue retry` / `queue drop` |

`journal.retention_days` musí být ≥ `queue.prune_delivered_days` (jinak
chyba validace): obsah bez metadat by `trace` nenašel. Úklid dělá
`shipard-mail-router-admin prune` z denního timeru (starý název
`prune-delivered` funguje dál).

### Verze schématu (U12)

`PRAGMA user_version` a číslované migrace (`mail_router/schema.py`;
seznamy `MIGRATIONS` v `queue.py` a `journal.py`). Migrace jen přidávají
(`CREATE TABLE`, `CREATE INDEX`, `ALTER TABLE … ADD COLUMN`) — formát
existujících dat se nemění a stará verze kódu nad novou databází dál
funguje. Migraci provede první proces, který databázi otevře, pod
`BEGIN IMMEDIATE`; ostatní počkají na zámek a najdou hotovo. Databáze
z doby před verzováním má `user_version = 0` a migrace 1 ji díky
`IF NOT EXISTS` jen označí.

| Databáze | Verze | Obsah |
|---|---|---|
| `queue.db` | 1 | původní schéma |
| `queue.db` | 2 | `message_id`, `size`, `postfix_queue_id`, `picked_at`, `content_pruned_at`, tabulka `attempts`, indexy pro `trace` |
| `queue.db` | 3 | `attempts.target` — druh cíle doručení (#208 U49) |
| `journal.db` | 1 | `rcpt_verdicts` |
| `journal.db` | 2 | tabulka `eod_records` (U37) |

`shpd-mail upgrade` migruje explicitně (`admin schema-migrate`) před
restartem. Databázi **novější než kód** (návrat na starší commit) procesy
odmítnou (`event=schema_too_new`, exit 1) a `doctor` hlásí FAIL;
`doctor` sám nikdy nemigruje (`schema-info` otevírá jen pro čtení).

## Správa: `shpd-mail`

Jediný vstupní bod pro správce je `bin/shpd-mail` (bash, symlink
`/usr/bin/shpd-mail`; `shipard:docs/services.md` §4). Bash proto, aby
`install`, `doctor`, `logs` a `--help` fungovaly i bez venv. Datové
operace volá přes `venv/bin/shipard-mail-router-admin`
(`mail_router/admin.py`) pod uživatelem služby — z roota přes `runuser`.

- **Validace configu** je jedna (`mail_router.config.check`) a volá se při
  startu každého procesu, z `config-check` a z `doctor`. Validace
  `lookup.json` je taky jedna (`mail_router.lookup.lookup_problems`) pro
  `LookupTable`, lookup-sync i `config-check`.
- **Verdikt policy** počítá `mail_router.policy.evaluate()` (verdikt
  a důvod) — stejná funkce pro policy server i `shpd-mail lookup show`.
- **Denní počty** po zdrojích dat počítá `mail_router.stats` —
  `daily_counts()` pro `shpd-mail stats --by-ds`, `report_counts()` pro
  report do hostingu; oba nad stejnými dotazy.
- **Stav fronty a lookupu** (`mail_router.status`) sdílí `status`,
  `config-check` a report do hostingu.
- **Klíče `main.cf`** počítá `mail_router.postfix.desired_keys()` —
  jednou pro `postfix check`, `postfix apply` i `doctor`.
- **Služby stroje** (Postfix, rspamd, Redis, unbound, ClamAV) vyjmenovává
  `mail_router.report.antispam_services()` — pro report, `status`
  i `doctor`.
- **Konfiguraci rspamd** (`mail_router.rspamd`) zapisuje `install`
  a `upgrade` a porovnává `doctor`; `antivirus.conf` jediný závisí na
  `config.yaml`.
- **Instalace** je needitovatelná (`pip install <src>`): běžící procesy
  nikdy nevidí pracovní strom uprostřed `git pull`. `upgrade` podle diffu
  rozhodne, co přeinstalovat a jestli restartovat.

## Co je mimo MVP

Viz `tasks/phase1.md` §1. Klíčové odložené položky:

- IMAP poll (jen SMTP v MVP)
- Prometheus metrics (alerty místo nich)
- Outbound mail (samostatná fáze)
- Scope‑limited API keys (shpd follow-up)
- Učení Bayes, DKIM a odchozí pošta (#204).
