# Deník příjmu, `trace` a verby fronty (#208 etapa 2)

**Stav:** hotovo — etapa 2 z #208 D8, ověřeno na Ubuntu 26.04 s Postfixem 3.10

> PRD pro jednu Claude Code session. Design issue
> [#208](https://github.com/shipard/shipard/issues/208) v hlavním repu,
> rozhodnutí **D3** (deník příjmu na routeru), D2 (verby `shpd-mail`).
> Navazuje na `tasks/standard-compliance.md` (etapa 1, hotovo).

## Cíl

Správce má na otázku „dorazila zpráva od X pro zdroj dat Y?“ odpověď jedním
příkazem: `sudo shpd-mail trace <dotaz>` řekne, jestli ji router odmítl
a proč, jestli čeká, kolik pokusů o doručení proběhlo a jak skončily, nebo
pod jakým id ji zdroj dat uložil. Dead letter se řeší verby, ne ručním SQL.

Etapa 3 (telemetrie do hostingu, D4) bude z deníku počítat denní počty po
zdrojích dat — data se proto ukládají tak, aby šla agregovat bez dalšího
zdroje.

## Výchozí stav

- Policy server (`mail_router/policy.py`) verdikt jen vrátí a zaloguje na
  úrovni DEBUG — **odmítnutí po sobě nenechá stopu**. Do žádné databáze
  nesahá (záměr: odpovídat okamžitě).
- Receiver zapisuje do `queue` (`mail_router/queue.py`) odesílatele,
  příjemce, zdroj dat, schránku, idempotency klíč a celé `.eml`. Klientskou
  IP ani Message-ID jako sloupec neuchovává.
- Worker přepisuje `attempt_count` / `last_error` — **historie pokusů se
  ztrácí**, zůstane jen poslední chyba.
- `prune-delivered` po 7 dnech maže doručené řádky celé, metadata zmizí
  s obsahem.
- `Queue.health()` odhaduje „in_flight déle než 1 min“ z `next_attempt_at`,
  protože fronta nemá čas převzetí.
- Replay dead letter je v `docs/operations.md` ruční SQL nad `queue.db`.
- Schéma fronty se zakládá `CREATE TABLE IF NOT EXISTS` bez verze.

## Upřesnění (U8–U15)

Navazují na #208 D3 a U1–U7 z etapy 1.

- **U8 — Dvě úrovně uchování.** Metadata (verdikty, zprávy, pokusy) drží
  router `journal.retention_days` (výchozí 30). Obsah zprávy (`raw_eml`)
  jen do doručení + `queue.prune_delivered_days` (dál 7) — pak se obsah
  vymaže a řádek zůstane. Dead letter si obsah drží, dokud ho správce
  nevyřeší (jako dnes). Úklid dělá dosavadní denní timer.
- **U9 — Verdikty policy v samostatné databázi** `journal.db` vedle
  `queue.db` (cesta `journal.db` v configu, výchozí
  `/var/lib/shipard-mail-router/journal.db`). Policy nesmí čekat na zámek
  fronty ani na disk: verdikty si drží v paměti a zapisuje je dávkou
  z úlohy na pozadí (každou sekundu nebo po 100 záznamech). **Chyba zápisu
  deníku nikdy nezmění verdikt** ani nezdrží odpověď — jen
  `event=journal_write_failed` a zahození dávky. Pád procesu smí ztratit
  poslední sekundu verdiktů.
- **U10 — Co se zapisuje o verdiktu:** čas, `client_address`,
  `client_name`, `helo_name`, odesílatel, příjemce, rozpoznaný zdroj dat
  a schránka (i u odmítnutí, je-li adresa rozpoznatelná), verdikt (`ok`,
  `reject`, `defer`), důvod (`unknown_domain`, `malformed`,
  `unknown_data_source`, `empty_recipient`, `error`), `queue_id` Postfixu,
  pokud ho Postfix pošle. **Předmět ani obsah se do deníku nezapisují.**
- **U11 — Fronta dostane metadata a historii.** Nové sloupce `queue`:
  `message_id`, `size`, `postfix_queue_id`, `picked_at` (převzetí
  workerem — nahradí odhad v `health()`), `content_pruned_at`. Nová tabulka
  `attempts` (`queue_id`, `started_at`, `finished_at`, `status_code`,
  `outcome` `delivered` / `retry` / `dead_letter`, `error`,
  `idempotent_replay`) — jeden řádek na volání zdroje dat. Pokus se zapisuje
  ve stejné transakci jako změna stavu řádku.
- **U12 — Verze schématu** přes `PRAGMA user_version` a číslované migrace
  (jen `ALTER TABLE ADD COLUMN` a nové tabulky — formát existujících dat se
  nemění). Migraci provede první proces, který databázi otevře, pod
  `BEGIN IMMEDIATE`; ostatní počkají. Stejně `journal.db`. `doctor` hlásí
  verzi schématu a FAIL, když je databáze novější než kód (návrat
  `upgrade` na starší verzi).
- **U13 — Propojení verdiktu a zprávy** přes queue ID Postfixu. Ověř na
  Postfixu 3.10 (Ubuntu 26.04 LTS), kdy policy dostává atribut `queue_id`
  (u prvního příjemce transakce bývá prázdný) a jak ho získá receiver —
  `XFORWARD` (`lmtp_send_xforward_command`), nebo hlavička `Received:`
  s `id <queue id>`, kterou Postfix přidá. Rozhodni podle toho, co je
  spolehlivé, a zapiš do `docs/architecture.md`. Kde ID chybí, `trace`
  páruje podle odesílatele, příjemce a času (±2 min) a výsledek označí
  jako odhad.
- **U14 — `queue drop` záznam maže jen v dead letter**, po potvrzení
  (`--yes` pro skripty), a zapíše `event=queue_dropped` s id, zdrojem dat
  a důvodem dead letteru. Hromadné operace (`retry --ds`, `drop --ds`)
  vypíšou počet a bez `--yes` nic nezmění.
- **U15 — Výstup s osobními údaji jen pod rootem.** Adresy ukazují `trace`
  a `queue list/show`, protože je spouští správce přes `sudo`. Obsah zprávy
  vypíše jen `queue show <id> --eml` (surové `.eml` na stdout) — pro ladění
  s vědomým rozhodnutím; nikdy ho nevypisuje nic jiného.

## Co je potřeba udělat

### 1. Schéma a migrace (U11, U12)

- Migrace v `mail_router/queue.py` (nebo nový `mail_router/schema.py`):
  verze 1 = dnešní schéma, verze 2 = sloupce a `attempts` z U11.
- `journal.db` (nový `mail_router/journal.py`): tabulka `rcpt_verdicts`
  podle U10, indexy pro dotazy `trace` (příjemce, odesílatel, zdroj dat,
  čas, `queue_id`, `client_address`).
- Test migrace: databáze ze schématu verze 1 s daty → otevření → data
  zachovaná, nové sloupce `NULL`, druhé otevření nic nemění; souběžné
  otevření ze dvou procesů.

### 2. Zápis deníku

- **Policy** (U9, U10): buffer verdiktů + flush úloha; `event=policy_verdict`
  do journalu na INFO jen pro `reject` a `defer` (OK zůstává DEBUG — jinak
  zbytečný šum). Měření: verdikt se vrátí stejně rychle jako dnes i se
  zaseknutým diskem (test s blokovaným zápisem).
- **Receiver**: `message_id`, `size`, `postfix_queue_id` při `enqueue`.
- **Worker**: `picked_at` při převzetí (`dequeue_batch`), řádek `attempts`
  při každém výsledku (U11), `requeue_in_flight` uzavře rozpracovaný pokus
  jako `retry` s chybou `worker restart`.
- `Queue.health()` počítá `in_flight` déle než 1 min z `picked_at`.

### 3. Úklid (U8)

- `prune` (dosavadní `prune-delivered`, starý název zůstane jako alias):
  obsah doručených po `queue.prune_delivered_days` → `raw_eml` prázdný,
  `content_pruned_at`; řádky `queue` (kromě `pending`, `in_flight`,
  `dead_letter`), `attempts` a `rcpt_verdicts` po `journal.retention_days`
  smazat. Vypíše počty.
- Config: sekce `journal` (`db`, `retention_days` ≥ `prune_delivered_days`
  — jinak chyba validace), šablona `deploy/config.example.yaml`
  s komentářem, co se kde drží.

### 4. Admin podpříkazy a `shpd-mail`

| Verb | Chování |
|---|---|
| `trace <dotaz> [--since 24h] [--limit N] [--json] [--postfix]` | Dotaz = e-mailová adresa (odesílatel i příjemce), `<message-id>`, id zdroje dat nebo web id, IP klienta, queue ID Postfixu. Výpis po transakcích, nejnovější první: čas, odesílatel → příjemce, verdikt s důvodem, stav ve frontě, pokusy (čas, HTTP status, výsledek), id zprávy ve zdroji dat. `--postfix` přidá řádky z journalu Postfixu (`journalctl -u postfix@-.service --since … -g <hledaný text>`) — tam jsou odmítnutí dřív, než se ptá policy (cizí doména, velikost, TLS). Exit 0 i bez výsledku. |
| `queue list [--state S] [--ds ID] [--since 7d] [--limit N] [--json]` | Řádky fronty s metadaty, bez obsahu. |
| `queue show <id> [--eml]` | Metadata, historie pokusů, poslední chyba; `--eml` = surová zpráva na stdout (U15). |
| `queue retry <id> \| --ds ID [--yes]` | Jen `dead_letter` → `pending`, `attempt_count` 0, chyby smazané; `event=queue_retried`. Nahrazuje SQL z runbooku. |
| `queue drop <id> \| --ds ID [--yes]` | U14. |
| `stats [--by-ds] [--days N]` | Dnešní souhrn + s `--by-ds` počty za posledních N dní po zdrojích dat: verdikty `ok` / `reject`, doručeno, dead letter. Stejný výpočet později použije telemetrie (etapa 3) — dej ho do samostatné funkce. |
| `dlq` | Zůstává jako zkratka `queue list --state dead_letter`. |

`--since` přijímá `30m`, `24h`, `7d` i datum ISO. `--help` dál dělí
standardní verby od vlastních.

### 5. Dokumentace

- `docs/architecture.md` — deník, dvě databáze a proč (U9), propojení
  verdiktu se zprávou (U13), uchování (U8), migrace (U12).
- `docs/operations.md` — ruční SQL nahradit verby; nová kapitola „Dorazila
  zpráva?“ s postupem přes `trace` a `--postfix`; tabulka log eventů
  (`policy_verdict` na INFO, `journal_write_failed`, `queue_retried`,
  `queue_dropped`, `pruned`).
- `docs/troubleshooting.md` — deník se nezapisuje (`journal_write_failed`),
  `trace` nenajde zprávu, kterou odesílatel poslal.
- `CLAUDE.md` — architektura (`journal.py`, `schema.py`) a konvence
  „chyba deníku nezmění verdikt“.

## Mimo rozsah

Telemetrie do hostingu (etapa 3), antispam a úprava `main.cf` (D7),
doručení do starého systému (D6), webové UI (D5), změna kontraktu
`/_mail/incoming` nebo lookupu.

## Hotovo když

- [x] `pytest`, `ruff check` a `shellcheck bin/shpd-mail` zelené; nové testy:
      migrace (bod 1), zápis verdiktu včetně odmítnutí s rozpoznaným
      i nerozpoznaným zdrojem dat, chyba zápisu deníku nezmění verdikt,
      historie pokusů (úspěch, retry, dead letter, restart workeru),
      `prune` (obsah vs. metadata, dead letter zůstává), `trace` (adresa,
      Message-ID, zdroj dat, odhad bez queue ID), `queue retry` / `drop`
      jen nad dead letter.
- [x] Na čistém kontejneru **Ubuntu 26.04 LTS** s Postfixem a zdrojem dat
      s třídou `free`: zpráva na existující adresu → `trace` ukáže verdikt,
      doručení a id ve zdroji dat; zpráva na neexistující zdroj dat →
      `trace` ukáže odmítnutí s důvodem; zpráva pro cizí doménu → najde ji
      jen `trace --postfix`; vynucený dead letter (špatný token) →
      `queue retry` po opravě doručí.
- [x] Upgrade existující instalace s daty ve frontě (schéma verze 1)
      přes `shpd-mail upgrade` proběhne bez ztráty zpráv; `doctor` ukáže
      verzi schématu.
- [x] U13 ověřené a popsané v `docs/architecture.md`.
- [x] Commity česky s prefixem typu a oblasti a `#208`. **Push jen na pokyn.**
- [x] Hlavička `**Stav:**` tohoto tasku a `python3 scripts/tasks-index.py`
      ve stejném commitu jako poslední kód.

## Výsledek (2026-12-11)

Testy 161, `ruff` a `shellcheck` čisté. Ověřeno na testovacím kontejneru
Ubuntu 26.04 (Postfix 3.10.6) se zdrojem dat vývojového serveru, na
kterém běžela instalace z etapy 1 (`b594129`):

- **Upgrade se schématem 1:** 5 zpráv ve frontě (doručené i dead letter)
  a jedna `pending` (worker zastavený) → `shpd-mail upgrade` → všech
  6 řádků zachovaných, `queue.db` ve verzi 2, čekající zpráva se po
  restartu doručila a má v historii pokus. `doctor` ukazuje verzi
  schématu obou databází.
- **U13:** viz `docs/architecture.md` → Propojení verdiktu a zprávy —
  hypotéza sedí (prázdný `queue_id` u prvního RCPT, společné `instance`,
  queue ID v hlavičce `Received:`). Důsledek: zpráva pro jediného
  příjemce se s verdiktem páruje vždy odhadem (±2 min); přesně by šlo
  jen s druhým dotazem na policy ve fázi DATA (úprava `main.cf`).
- **Scénáře:** zpráva na existující adresu → `trace` ukáže verdikt,
  doručení a id ve zdroji dat; neexistující zdroj dat → `REJECT
  unknown_data_source`; cizí doména → jen `trace --postfix` (`Relay access
  denied`); špatný token → dead letter `HTTP 401` → oprava →
  `queue retry` doručí, historie má oba pokusy. `trace` funguje i podle
  queue ID, IP, Message-ID a zdroje dat. `retry` / `drop` odmítnou
  nedead-letter, hromadně jen s `--yes`, `drop` bez terminálu bez `--yes`
  nic nezmění; `queue_retried` / `queue_dropped` v
  `journalctl -t shipard-mail-router-admin`. Prune timer vymazal obsah
  řádku ze schématu 1 a metadata nechal (`queue show --eml` → exit 1).

**Nalezeno a opraveno při ověření:**

- Postfix na Ubuntu 26.04 je `postfix.service`, ne `postfix@-.service` —
  `trace --postfix` i dřívější `logs --postfix` by nenašly nic; teď glob
  `postfix*`.
- Pošta z `mynetworks` se policy neptá (žádný verdikt) — `trace` takové
  řádky seskupí podle queue ID; popsané v architektuře a runbooku.
- Policy otevírá `journal.db` hned při startu (dřív až s prvním
  verdiktem), aby ho `doctor` po upgradu viděl.
- `trace` u zprávy pro jednoho příjemce vypsal verdikt a doručení jako
  dvě transakce — teď jedna, označená jako odhad. Ověřeno druhým
  upgradem (`98d8790` → `342567b` a dál), který už běžel z nového
  skriptu včetně kroku `schema-migrate`.

**Nalezeno, mimo rozsah:** `systemctl stop shipard-mail-router-worker`
zastaví celý router včetně příjmu — target má na službu `Requires=`
a policy s receiverem jsou `PartOf=` targetu. Opraveno samostatným
commitem `fix(systemd)` (`Wants=`).

Rozhodnutí oproti zadání:

- Verdikty ukládají navíc atribut `instance` (výpis po transakcích,
  queue ID i pro prvního příjemce).
- Dead letter bez volání API (zdroj dat mimo lookup, chyba parseru) nemá
  řádek v `attempts`; důvod je v `dead_letter_reason`.
- Event úklidu zůstává `queue_pruned` (stabilní název), přibyly počty.
- `doctor` nemigruje (`schema-info` čte jen pro čtení); `upgrade` migruje
  explicitně před restartem (první upgrade na tuto verzi běží ještě ze
  starého skriptu, migraci tehdy udělají procesy při startu).
- `queue_retried` / `queue_dropped` zapisuje CLI do journalu pod
  `shipard-mail-router-admin` — `shpd-mail logs` je neukazuje.
- Pokusy se mažou jen s řádkem fronty; dead letter si historii drží.
