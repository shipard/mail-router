# Report stavu a denních počtů do hostingu (#208 etapa 3)

**Stav:** hotovo — 2026-12-11, #208 D9–D14, ověřeno E2E proti hostingu vývojového serveru

> **Výsledek (2026-12-11).** Report, `report_counts()`, stavový soubor
> lookup-sync, `revision`, unity a verby `shpd-mail` jsou hotové, verze
> 0.3.0. Testovací server dosáhne na hosting vývojového serveru přímo,
> `curl` nebyl potřeba. E2E: 200 s `accepted.dataSources` 1 a
> `unknownKeys` 1 (jeden ze dvou klíčů DS hosting nezná), klíč není
> v journalu, zastavený worker → nový nález `router_service_down`, po
> startu vyřešený; zastavený timer reportu → po 16 min nový nález
> `router_silent`, po dalším reportu vyřešený. Zkušební zpráva (`deploy/test-mail.sh`,
> lokálně bez policy) zvedla `delivered`, `accepted` ne. Detail DS a tab
> Stav v UI hostingu jsem neotevřel, zápis potvrdila odpověď endpointu
> a nálezy `alerts-run`. Ruční zestárnutí `last_report_at` neproběhlo
> (bez přístupu k databázi hostingu), místo něj zastavený timer na 16 min.
> `report --print` na testovacím serveru: žádná adresa, Message-ID ani
> klíč z odmítnuté adresy.
>
> Odchylky od zadání:
> - Unit reportu má `ReadWritePaths` na `/var/lib`, ne jen čtení: SQLite
>   ve WAL zapisuje `-shm` i při čtení a `Stores` může migrovat (U12).
> - Retence pod 7 dní je chyba jen se sekcí `report:`.
> - Ostatní 4xx (400, 403) jsou jako 401/422 chyba s exit 1.
> - Hosting odpověď obaluje do `{"success": true, "data": {…}}`
>   (`Response::success`), kontrakt §5.3a ukazuje jen vnitřek. Klient
>   bere `data`, když tam je.
> - **První `upgrade` na 0.3.0 `revision` nezapíše**: běží stará verze
>   skriptu načtená před `git pull`. Zapíše ji až druhý běh („Already up
>   to date“), do té doby `status` bere commit z gitu
>   (`deploy/README.md` → Upgrade).

> PRD pro jednu Claude Code session. Design issue
> [#208](https://github.com/shipard/shipard/issues/208) v hlavním repu,
> rozhodnutí **D9–D14**. Kontrakt je `shipard:docs/hosting.md` **§5.3a**
> a je zdrojem pravdy. Tady se nekopíruje a nemění. Rozpor mezi kontraktem
> a potřebou routeru = zastav se a řekni to. Navazuje na
> `tasks/receipt-journal.md` (deník, `stats.py`).
>
> Hosting stranu dělá `shipard:tasks/hosting-mail-router-report.md`.
> Spusť tenhle task, až je tamten hotový. Proti hostingu bez endpointu
> se dá ověřit jen `report --print`.

## Cíl

Hosting má o routeru přehled, aniž by se správce přihlašoval na stroj.
Router každých 5 minut pošle `POST /_hosting/mail/report` (§5.3a) s:

- verzí a commitem,
- stavem služeb,
- frontou,
- stavem lookupu,
- denními počty za 7 dní po zdrojích dat,
- odmítnutími podle důvodu.

Výpadek hostingu nesmí příjem ani doručování nijak ovlivnit. Report
nenese osobní údaje: žádné adresy, Message-ID ani klíč DS z odmítnuté
adresy.

## Výchozí stav

- `stats.daily_counts()` počítá po dnech a DS verdikty `ok` / `reject`
  z deníku a stavy `delivered` / `dead_letter` z fronty. U odmítnutí
  `unknown_data_source` ale nese cizí klíč DS z adresy, takže tak, jak
  je, do reportu nesmí.
- `admin._queue_summary()` a `_lookup_status()` dávají frontu a lookup
  pro `status --json`.
- `lookup_sync.py` při 304 nic nezapisuje. Čas posledního úspěšného
  ověření u hostingu se nikde nedrží. Mtime `lookup.json` se mění jen
  při změně obsahu.
- Commit instalace zná jen `bin/shpd-mail` přes git v `src/`. Služba pod
  uživatelem routeru git nad adresářem roota nespustí (dubious
  ownership).

## Upřesnění (U23–U29)

Navazují na #208 D9–D14 a U16–U22 hostingu.

- **U23 — konfigurace.** Nová volitelná sekce `report:` s klíči `url`
  (celá adresa endpointu, http(s) se stejnou kontrolou jako
  `lookup_sync.url`), `api_key` (klíč routeru `shpd_hk_`, typicky
  stejný jako v `lookup_sync`) a nepovinný `timeout` (výchozí 15 s). Bez sekce je report vypnutý.
  `config-check` hlásí chybu, když je sekce neúplná nebo když je
  `journal.retention_days` menší než 7 (okno reportu). Zástupná hodnota
  klíče ze šablony = varování jako u `lookup_sync`.
- **U24 — počty jen na jednom místě.** `stats.report_counts(queue_conn,
  journal_conn, days=7)` vrací `dataSources` a `refusals` přesně podle
  §5.3a.
  - Po DS jen `accepted` (verdikt `ok`), `delivered` a `deadLetter`.
  - Odmítnutí jen podle dne, verdiktu (`reject`, `defer`) a důvodu,
    bez DS.
  - Řádky s nulami se neposílají.
  - Dny jsou UTC.

  Sémantika `delivered` a `deadLetter` je stejná jako dnes v
  `daily_counts()`. Sdílené dotazy se nekopírují.
- **U25 — čas posledního úspěšného ověření lookupu.** `lookup-sync` po
  každém 200 i 304 atomicky zapíše stavový soubor `lookup-sync.json`
  (`{"lastOkAt": "…"}`) do adresáře stavu, tedy vedle `queue_db`.
  Unit `lookup-sync` k tomu dostane `ReadWritePaths` na
  `/var/lib/shipard-mail-router`. Selhání zápisu stavu = varování, ne
  pád synchronizace. Report z něj bere `lookup.lastSyncOkAt`. `status`
  ho ukáže taky.
- **U26 — commit instalace.** `shpd-mail install` a `upgrade` (při každém
  běhu, i bez změny kódu) zapíší `git rev-parse --short HEAD` do
  `/opt/shipard-mail-router/revision` (root, 0644). Report ho čte. Chybí
  = `revision: null`. `status` bere commit odsud a git volá jen jako
  zálohu.
- **U27 — služby.** `systemctl is-active` pro `policy`, `receiver`,
  `worker` (služby) a `lookup-sync.timer` a `prune.timer` (jména podle
  §5.3a). Report posílá text, který `is-active` vrátí. Timer
  `lookup-sync` se posílá, jen když je `lookup_sync` nakonfigurovaný.
  Selhání `systemctl` = `"unknown"`.
- **U28 — odeslání a chyby.** Oneshot `shipard-mail-router-report`
  s timerem `OnBootSec=1min`, `OnUnitActiveSec=5min` a
  `RandomizedDelaySec=30s`. Unit má stejné zabezpečení jako
  `lookup-sync` a čte `/var/lib/shipard-mail-router`. Databáze otevírá
  stejně jako admin verby (`_Stores`), migraci nechá na procesech.
  - Síťová chyba, 5xx a 404 (hosting endpoint ještě nemá) = varování
    v logu a exit 0.
  - 401, 413 a 422 = chyba v logu s kódem a `details` a exit 1, aby to
    ukázal `status` a `doctor`.
  - Odpověď 200 s `unknownKeys` > 0 = varování s počtem.
  - Klíč se nikdy neloguje, ani prefixem.
- **U29 — ovládání.**
  - `sudo shpd-mail report`: jeden běh přes systemd a výpis z journalu,
    stejně jako verb `lookup-sync`.
  - `sudo shpd-mail report --print`: sestaví report a vypíše JSON, nic
    neodešle. Slouží ke kontrole, že v něm nejsou osobní údaje.
  - `status` ukáže poslední běh reportu a jeho výsledek.
  - `doctor`: se sekcí `report` musí být timer zapnutý a poslední běh
    v pořádku, bez sekce informace „report vypnutý“.
  - `install` timer jen nainstaluje. Zapnutí je v návodu, stejně jako
    u `lookup-sync`.

## Co je potřeba udělat

### 1. Počty a stav (`stats.py`, nový `report.py`)

`report_counts()` (U24). `report.build(config, now)` složí celý report
podle §5.3a: `format`, `generatedAt`, `router`, `services`, `queue`,
`lookup`, `window`, `dataSources`, `refusals`.
- `schemaVersion` je `user_version` databází. Když se fronta a deník
  liší, posílá se nižší.
- `queue` je `_queue_summary()` přejmenovaný na klíče kontraktu.
  Funkce se přesune tam, kde ji použije admin i report.

### 2. Odeslání (`report.py`, `cli.py`, `pyproject.toml`)

`send_once(config, client=None)` (U28), vstupní bod
`shipard-mail-router-report`. Struktura jako `lookup_sync.sync_once`,
včetně seamu pro `httpx` klienta v testech.

### 3. Lookup-sync (U25)

Stavový soubor, `ReadWritePaths` v unitu, čtení v `_lookup_status()`.

### 4. Systemd a `shpd-mail` (U26, U27, U29)

- `deploy/systemd/shipard-mail-router-report.{service,timer}`.
- `bin/shpd-mail`: `revision`, verb `report [--print]`, `status`,
  `doctor`.
- Šablona `deploy/config.example.yaml` se sekcí `report:` (zakomentovaná,
  zástupný klíč).

### 5. Dokumentace

- `docs/operations.md`: zapnutí reportu (klíč routeru z hostingu přes
  `hosting-router-key`, sekce `report:`, `systemctl enable --now …`),
  co report nese a co ne, chyby z U28.
- `docs/architecture.md`: report jako čtvrtý oneshot, tok dat, U25
  a U26.
- `docs/troubleshooting.md`: hosting hlásí „router mlčí“, co zkontrolovat
  na routeru.
- `deploy/README.md`, pokud vyjmenovává unity.
- `CLAUDE.md`, pokud vyjmenovává procesy nebo unity.

## Mimo rozsah

Antispam a úprava `main.cf` (D7), dotaz policy ve fázi DATA (U13),
doručení do starého systému (D6), web UI (D5), cokoli na straně
hostingu, změna kontraktu §5.3a.

## Hotovo když

- [x] `pytest`, `ruff check` a `shellcheck bin/shpd-mail` zelené. Nové
      testy:
      - `report_counts()`: odmítnutí `unknown_data_source` nenese klíč
        DS, nuly se neposílají, okno 7 dní UTC, dead letter doručený
        později je `delivered`;
      - `build()` proti ukázce z §5.3a, tedy klíče a typy;
      - `send_once()`: 200, 200 s `unknownKeys`, 404, 5xx, síťová chyba
        → exit 0; 401 a 422 → exit 1; klíč není v logu;
      - stavový soubor lookup-sync při 200 i 304 a selhání jeho zápisu;
      - `config-check` sekce `report` a retence pod 7 dní.
- [x] `report --print` na testovacím serveru (viz `CLAUDE.local.md`)
      neukáže žádnou adresu, Message-ID ani klíč DS mimo lookup.
- [x] E2E proti hosting DS vývojového serveru (třída `free`,
      `install.hosting`):
      - klíč routeru přes `hosting-router-key`, drž ho jen v konfiguraci
        routeru, ne ve výstupu;
      - po zaslané zprávě do zkušebního DS (`CLAUDE.local.md`) hosting
        ukáže stav routeru a počet v detailu DS;
      - zastavený worker → v hostingu nález `router_service_down`;
      - zastavený timer reportu → po 15 min nález `router_silent`, nebo
        zkráceně ručním zestárnutím `last_report_at` v hosting DS.

      Když testovací server na hosting vývojového serveru nedosáhne,
      pošli report z `report --print` na hosting `curl`em z vývojového
      serveru a ve výsledku napiš, co z E2E proběhlo a co ne.
- [x] `shpd-mail upgrade` existující instalace zapíše `revision`, timer
      reportu se objeví v `status` a `doctor`.
- [x] Commity česky s prefixem typu a oblasti a `#208`. **Push jen na
      pokyn.**
- [x] Hlavička `**Stav:**` tohoto tasku a `python3 scripts/tasks-index.py`
      ve stejném commitu jako poslední kód.
