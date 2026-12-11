# Soulad se standardem a CLI `shpd-mail` (#208 etapa 1)

**Stav:** hotovo — etapa 1 z #208 D8, ověřeno na čistém Ubuntu 26.04

> PRD pro jednu Claude Code session. Design issue
> [#208](https://github.com/shipard/shipard/issues/208) v hlavním repu
> (D1–D8). Standard: `shipard:docs/services.md` (runtime služba, kap. 2–9,
> 12–13). Hlavní repo jako mělký klon jen ke čtení (most: projekt `shipard`).

## Cíl

Uvést repozitář do souladu s `shipard:docs/services.md` **bez změny chování
mail-routeru** (příjem, fronta, doručení, lookup-sync zůstávají, jak jsou)
a dát správci jediný vstupní bod `shpd-mail` místo dnešních příkazů typu
`sudo -u shipard-mail-router /opt/shipard-mail-router/venv/bin/shipard-mail-router-admin stats`.

Deník příjmu a `trace` (D3), verby fronty, telemetrie (D4), antispam (D7)
a doručení do starého systému (D6) jsou **další etapy** — tady jen nezavřít
jim cestu.

## Výchozí stav

- Instalace `install.sh` z libovolného klonu: `pip install <klon>` do
  `/opt/shipard-mail-router/venv`, šablony z `deploy/config/`, unity
  `cp`, bind mount socketů do chrootu Postfixu, zbytek (skupina `postfix`,
  `main.cf`) jako ruční pokyny na konci výpisu.
- Admin operace: `shipard-mail-router-admin stats|list-dlq|prune-delivered`
  (`mail_router/cli.py`), nic nespouští `prune-delivered` pravidelně.
- `Config.load()` (`mail_router/config.py`) config nevaliduje — chybějící
  klíč spadne `KeyError` při startu démona; `lookup.json` validuje jen
  `lookup_sync.validate_payload()`.
- `CLAUDE.md` už existuje (napsaný před tímto taskem); chybí `AGENTS.md`, `bin/`, `deploy/packages.txt`,
  `docs/README.md`, `tasks/README.md`, `scripts/tasks-index.py`;
  `tasks/phase1.md` nemá hlavičku `**Stav:**`. Commity anglicky.
- **Na začátku zjisti `git status`**; cizí necommitnuté změny nepřepisuj
  a řekni o nich.

## Upřesnění (U1–U7)

Rozhodnutí na úrovni tasku, navazují na #208 D1, D2, D8.

- **U1 — Klon v `/opt/shipard-mail-router/src`**, vlastník uživatel služby
  (tabulka cest `services.md` §2). Git nad klonem běží pod uživatelem
  služby (`runuser -u shipard-mail-router -- git …`), ne pod rootem — jinak
  git hlásí *dubious ownership*.
- **U2 — Balík se instaluje needitovatelně** (`pip install --no-deps <src>`
  při změně kódu, s závislostmi při změně `pyproject.toml`). Editovatelná
  instalace by vázala běžící démony na pracovní strom uprostřed pullu.
- **U3 — `shpd-mail` se přepíná pod uživatele služby sám.** Spuštěný pod
  rootem volá pythonové podpříkazy přes `runuser -u shipard-mail-router --`;
  pod uživatelem služby přímo; jinak skončí chybou „spusť přes sudo“.
  `install` a `upgrade` jen pod rootem. Správce tedy píše jen
  `sudo shpd-mail <verb>`.
- **U4 — `install` neupravuje `main.cf` Postfixu.** Dělá to, co dnes
  `install.sh` (bind mount socketů do chrootu, záznam ve `fstab`) a navíc
  idempotentně `usermod -aG shipard-mail-router postfix`, je-li Postfix
  nainstalovaný. Nastavení `main.cf` zůstává ruční krok z `deploy/README.md`;
  bind mount se připojuje jen když není připojený (`mountpoint -q`), nikdy
  `mount -a` přes běžící služby (`docs/troubleshooting.md` → stohované
  mounty) a `upgrade` mountů nesahá;
  `main.cf` kontroluje `doctor` (`postconf -h virtual_transport`,
  `smtpd_recipient_restrictions`, `virtual_mailbox_domains` proti `hosts`
  z lookupu). Úpravu `main.cf` přinese až D7.
- **U5 — Denní úklid doručených zpráv** — timer
  `shipard-mail-router-prune.timer` (1× denně, `Persistent=true`) se
  službou, která volá `prune-delivered --days <config>`; nová volba configu
  `queue.prune_delivered_days` (výchozí 7). Runbook to dnes jen doporučuje
  a nikdo to nedělá.
- **U6 — `install.sh` a `deploy/config/` zanikají.** Šablony se přesunou na
  `deploy/config.example.yaml` a `deploy/lookup.example.json` (§2). Bootstrap
  je v `README.md`:
  `git clone https://github.com/shipard/mail-router /opt/shipard-mail-router/src && sudo /opt/shipard-mail-router/src/bin/shpd-mail install`.
- **U7 — Jména zůstávají podle komponenty** (#208 D2): repo, `/opt`,
  `/etc`, `/var/lib`, `/run`, systémový uživatel a unity
  `shipard-mail-router*`; pythonové entry pointy `shipard-mail-router-*`
  zůstávají (volají je unity a `shpd-mail`). Jen CLI pro člověka je
  `/usr/bin/shpd-mail` → symlink na `…/src/bin/shpd-mail`.

## Co je potřeba udělat

### 1. Validace configu na jednom místě

- `Config.load()` → načtení + **validace** se seznamem všech chyb
  (`ConfigError` s cestami klíčů: chybějící povinný klíč, špatný typ,
  záporné hodnoty, prázdný `backoff`, `log_level` mimo známé úrovně,
  neznámý klíč nejvyšší úrovně = varování). Volá se ze tří míst (§5):
  start démonů, `config-check`, `doctor`.
- Validace `lookup.json` jednou funkcí, kterou použije `LookupTable`,
  `lookup_sync` (dnešní `validate_payload`) i `config-check`.
- Python podpříkaz `shipard-mail-router-admin config-check [--json]` vrací
  0 / 1, nesahá na síť ani systemd.

### 2. Pythonové podpříkazy pro CLI

Do `shipard-mail-router-admin` (nebo nového modulu `mail_router/admin.py`,
volba je na tobě) přidat, co `shpd-mail` potřebuje a nejde v bashi rozumně:

- `stats [--json]` — dnešní výstup + nejstarší čekající zpráva (věk),
  počet `in_flight` starších než 1 min.
- `status-data --json` — strojový podklad pro `status` (fronta, lookup:
  počet DS, `hosts`, čas změny souboru, ETag poslední synchronizace).
- `lookup show <adresa>` — rozbor adresy (`address.parse_recipient`),
  povolená doména?, nalezený DS, `api_url`, **token jen prefixem**
  (`shpd_ak_abcd…`), verdikt, který by vrátila policy. Nic nevolá.
- `list-dlq` a `prune-delivered` zůstávají.

### 3. `bin/shpd-mail` (bash)

Podle `services.md` kap. 4. `--help` dělí standardní verby od vlastních.

| Verb | Chování |
|---|---|
| `install` | root; idempotentní: `deploy/packages.txt` (chybějící přes `apt-get install -y`) → uživatel → adresáře (§2) → venv → `pip install` → symlink `/usr/bin/shpd-mail` → šablony configu a lookupu jen pokud chybí (0640) → unity z `deploy/systemd/` (vč. U5) → `daemon-reload` → bind mount a skupina (U4). Službu nestartuje, na konci vypíše další kroky. |
| `upgrade [--dry-run] [--full]` | root; sekvence `services.md` §4: čistý worktree a ne detached HEAD → `git fetch` + výpis příchozích commitů → `git pull --ff-only` → podmíněně: `packages.txt` změněn → doinstalovat; `pyproject.toml` → `pip install` se závislostmi; `mail_router/**` → `pip install --no-deps`; `deploy/systemd/**` → unity + `daemon-reload`; kód nebo unity → `systemctl restart shipard-mail-router.target` (timery jen reload) → `status`. Závěr `Upgraded <old> → <new> (<N> commits)`. `--dry-run` nic nemění. |
| `status` | `shipard-mail-router <verze> (<hash>)`, stav targetu, tří služeb a timerů (lookup-sync: poslední běh a výsledek), fronta a lookup z `status-data`. |
| `doctor` | Bez zásahu: uživatel, adresáře a práva, balíčky z `packages.txt`, venv a import balíčku, config a lookup (validace z bodu 1), unity nainstalované a shodné s repem, bind mount aktivní, `postfix` ve skupině, `main.cf` (U4), sockety existují, když služby běží, dosažitelnost URL lookup-sync (je-li nakonfigurovaný; jen spojení, bez zápisu). Řádky `OK` / `WARN` / `FAIL`; exit 1 jen při `FAIL`. |
| `config-check` | Bod 1; exit 0 / 1. |
| `logs [-f] [-n N] [--postfix]` | `journalctl -u 'shipard-mail-router*'`; `--postfix` přidá `postfix@-.service`. |
| `stats`, `lookup show <adresa>`, `lookup-sync`, `dlq` | Vlastní verby — tenký obal nad pythonovými podpříkazy (`lookup-sync` = `systemctl start shipard-mail-router-lookup-sync.service` a výpis výsledku z journalu, ne přímé volání). |

Bash musí fungovat i bez venv (`install`, `doctor`, `logs`, `--help`).
`set -euo pipefail`, `shellcheck` bez nálezů.

### 4. Repozitář podle §2–3, §9

- `CLAUDE.md` existuje — na konci session aktualizuj sekce Dokumentace
  (přidat `docs/README.md`), Architektura (`bin/`), Příkazy pro vývoj
  (`shpd-mail` místo plných cest) a Otevřené úkoly. `AGENTS.md` jako
  symlink.
- `docs/README.md` (index), `architecture.md`, `operations.md`,
  `troubleshooting.md` — všechny příkazy přepsat na `shpd-mail`; ruční SQL
  v runbooku zůstává jen tam, kde verb zatím není (replay dead letter —
  přijde v etapě 2), s poznámkou. Log eventy (`event=…`) beze změny.
- `README.md` jako rozcestník (co to je, bootstrap U6, odkazy).
- `deploy/packages.txt` (python3, python3-venv, git, postfix, sqlite3, …;
  ověřit na čistém kontejneru), `deploy/README.md` aktualizovat na
  `shpd-mail install`.
- `tasks/README.md` — zkrácená kopie konvencí jako `shipard_app:tasks/README.md`
  (číslování D/U pokračuje v #208 hlavního repa); `scripts/tasks-index.py`
  kopií z hlavního repa; `tasks/phase1.md` dostane `**Stav:** hotovo`.
- `scripts/check-sensitive.py` (kopie z hlavního repa) a `.githooks/pre-commit`
  (check-sensitive + `tasks-index.py --check`), jako v `shipard-app`.
- `deploy/test-mail.sh` volá `shpd-mail stats`.
- Verze v `pyproject.toml` → `0.2.0`.

### 5. Hlavní repo (most: `shipard`, jen soubory, necommitovat)

- `shipard:docs/operations/mail-router.md` — příkazy na `shpd-mail`.
- Nic dalšího; `docs/services.md` §2 / §4 / §14 už upravil chat.

## Mimo rozsah

Deník příjmu a `trace`, `queue retry|drop` (etapa 2), telemetrie do hostingu
(etapa 3), antispam a úprava `main.cf` (D7), doručení do starého systému (D6),
CI workflow, změny formátu fronty nebo lookupu.

## Hotovo když

- [x] `pytest` a `ruff check` zelené; nové testy pro validaci configu
      a lookupu (chybějící klíč, špatný typ, neznámý klíč = varování)
      a pro `lookup show` (povolená / nepovolená doména, `+` i `--`,
      neznámý DS, token jen prefixem).
- [x] `shellcheck bin/shpd-mail` bez nálezů.
- [x] Na **čistém kontejneru Ubuntu 24.04** (projekt `test_ubuntu24` nebo
      nový kontejner — ne alfa, ne stroj s reálnou poštou): bootstrap
      z `README.md` → `shpd-mail install` → `shpd-mail doctor` hlásí
      jen očekávaná varování (nevyplněný config) a s vyplněným configem
      a lookupem 0; druhý `install` nic nezmění.
- [x] Rozbitý config (smazaný povinný klíč) → `config-check` i `doctor`
      exit 1 s cestou klíče.
- [x] `upgrade --dry-run` vypíše příchozí commity a plán, nic nezmění;
      `upgrade` po commitu jen do `docs/` služby nerestartuje.
- [x] `status` vypíše verzi i git hash.
- [x] Testovací zpráva přes `deploy/test-mail.sh` projde stejně jako před
      změnou (proti zdroji dat s třídou `free`).
- [x] Checklist `services.md` §13 splněný bod po bodu — výsledek vypiš
      v závěru session.
- [x] Commity česky s prefixem typu a oblasti a `#208`
      (`chore(repo): …`, `feat(cli): …`, `docs: …`). **Push jen na pokyn.**
- [x] Hlavička `**Stav:**` tohoto tasku a `python3 scripts/tasks-index.py`
      ve stejném commitu jako poslední kód.

## Výsledek (2026-12-11)

- Ověřeno na čistém kontejneru **Ubuntu 26.04** (Python 3.14, Postfix
  3.10), ne 24.04 — jiný kontejner nebyl k dispozici. Bootstrap šel
  z holého repa na stroji místo GitHubu (commity ještě nebyly pushnuté).
- `doctor` po instalaci 0 FAIL a varování jen pro nespuštěný router,
  `main.cf` a nevyplněné šablony; s vyplněným configem, lookupem
  a běžícími službami 0 / 0. Druhý `install` nezměnil žádný soubor.
- Testovací zpráva doručená do zdroje dat s třídou `free`
  (`delivered`). Výchozí odesílatel `deploy/test-mail.sh`
  (`uživatel@hostname`) kontrakt odmítal 422 — výchozí je teď platná
  adresa.
- **Nalezeno a opraveno navíc:** restart služeb mazal sdílený
  `RuntimeDirectory` a bind mount v chrootu Postfixu pak ukazoval na
  smazaný adresář (příčina „stohovaných mountů“ z troubleshootingu).
  Unity mají `RuntimeDirectoryPreserve=yes`, `doctor` stav hlásí.
  Bez toho by `upgrade` při každé změně kódu shodil příjem pošty.
- Rozhodnutí: `in_flight` starší než 1 min je odhad (fronta nemá čas
  převzetí, formát fronty se neměnil); zástupné hodnoty šablon jsou
  varování `config-check` / `doctor`, ne chyba.

## Převod testovací instance

Dnešní testovací instance (výpadek nevadí) se převede po dokončení: klon do
`/opt/shipard-mail-router/src`, `sudo …/bin/shpd-mail install` (config,
lookup a fronta zůstanou), `systemctl restart shipard-mail-router.target`,
`shpd-mail doctor`. Starý `pip`-instalovaný balík ve venv se přepíše.
Postup zapiš do `deploy/README.md` jako „Převod instalace z `install.sh`“.
