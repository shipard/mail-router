# Shipard mail-router — CLAUDE.md

## Projekt

Runtime služba, která přijímá poštu pro zdroje dat Shipardu
(`<zdroj dat>[+|--<schránka>]@<doména>`) a doručuje ji do nich přes HTTP
API. Python 3.11+, `aiosmtpd` (LMTP), `httpx`, `pyyaml`; Postfix před ní
s rspamd jako milterem (Redis, unbound, ClamAV), SQLite fronta mezi
příjmem a doručením. Standard komponenty:
`shipard:docs/services.md` (runtime služba, kap. 2–9, 12–13).

Design issue: [#208](https://github.com/shipard/shipard/issues/208)
v hlavním repu (D1–D8); souvisí #191 D11, D15 (ostrý provoz pošty).

## Vztah k `shpd` — kontrakty

Kontrakty žijí **v hlavním repu**, tady se nekopírují a nemění:

| Kontrakt | Kde | Co v něm je |
|---|---|---|
| Doručení zprávy | `shipard:docs/mail/api-contract.md` (verze 2.0) | `POST /api/v1/_mail/incoming`, pole, odpovědi, idempotence (`X-Idempotency-Key`) |
| Lookup zdrojů dat | `shipard:docs/hosting.md` §5.3 | `GET /_hosting/mail/lookup` (klíč routeru `shpd_hk_`, ETag) → tvar `lookup.json` |
| Report do hostingu | `shipard:docs/hosting.md` §5.3a | `POST /_hosting/mail/report` (klíč routeru): stav a denní počty za 7 dní, bez osobních údajů |
| Provoz s hostingem | `shipard:docs/operations/mail-router.md` | řádek routeru, klíč, lookup-sync, backfill tokenů |
| Doručení do starého Shipardu | `shipard-old:modules/wkf/core/docs/mail-router.md` (repo `shipard/shipard-old`, větev `devel`) | `POST /papi/mailRouter?subAddress=`, surové `.eml`, poštovní klíč `shpd_mr_`, odpovědi jako Nový Shipard |
| Standard komponenty | `shipard:docs/services.md` | struktura repa, CLI, config, systemd, verze, testy |

- **Změna kontraktu = nejdřív v hlavním repu**, pak klient tady
  (`services.md` §12). Aplikace nesmí implementovat nic, co v kontraktu
  není; rozpor mezi kontraktem a potřebou routeru = zastav se a řekni to.
- Commity na obou stranách nesou stejné číslo issue (`#208`).
- Každý kontrakt má test proti falešnému serveru (dnes `httpx.MockTransport`
  v `tests/integration/test_end_to_end.py` a `tests/unit/test_client.py`).

## Dokumentace

**Přečti PŘED implementací** to, co se týká tvé práce.

| Dokument | Co v něm je |
|---|---|
| `docs/README.md` | index dokumentace a kontraktů |
| `docs/architecture.md` | tři procesy, adresy, idempotence, retry a dead letter, durabilita |
| `docs/operations.md` | runbook správce: health check, fronta, replay, rotace tokenu, zálohy, logy (`event=…`) |
| `docs/troubleshooting.md` | známé chyby (sockety v chrootu Postfixu, sandbox systemd, stožené mounty) |
| `deploy/README.md` | `shpd-mail install`, Postfix, TLS, upgrade, převod ze staré instalace |
| `tasks/` | zadání; `tasks/phase1.md` = původní MVP |

## Architektura

```
bin/shpd-mail        # CLI pro správce (bash): install, upgrade, status, doctor, …
mail_router/
├── policy.py        # policy server Postfixu (verdikt RCPT, jen lookup, žádná síť;
│                    #   END-OF-MESSAGE → vždy DUNNO, queue ID do deníku)
├── receiver.py      # LMTP receiver → zápis do fronty, 250 až po COMMIT
├── worker.py        # fronta → parser → client, backoff, dead letter, upozornění
├── queue.py         # SQLite fronta (WAL, BEGIN IMMEDIATE, idempotence, historie pokusů)
├── journal.py       # deník verdiktů policy (journal.db) a buffer s dávkovým zápisem
├── schema.py        # verze schématu (user_version) a migrace obou databází
├── trace.py         # shpd-mail trace: spojení verdiktů, fronty a pokusů
├── stats.py         # denní počty po zdrojích dat (stats --by-ds, report do hostingu)
├── status.py        # stav fronty a lookupu, Stores (status, config-check, report)
├── address.py       # rozbor adresy <zdroj dat>[+|--<schránka>]@doména
├── lookup.py        # lookup.json s reloadem podle mtime
├── lookup_sync.py   # oneshot: lookup z hostingu, validace, atomický zápis
├── report.py        # oneshot: report stavu a denních počtů do hostingu (§5.3a);
│                    #   seznam služeb stroje (Postfix, rspamd, …) pro report/status/doctor
├── postfix.py       # spravované klíče main.cf: postfix check|apply, doctor, lookup-sync
├── rspamd.py        # soubory /etc/rspamd/local.d/ z repa, historie rspamd pro trace
├── tls.py, dns.py   # doctor: certifikát Postfixu (openssl), MX a PTR (dig)
├── parser.py        # MIME → ParsedEmail
├── client.py        # HTTP klienti: ShpdClient (/_mail/incoming), LegacyClient
│                    #   (starý Shipard /papi/mailRouter); výběr podle lookupu (target)
├── alerts.py        # e-mailová upozornění s throttlingem
├── config.py        # config.yaml → validace (jediná) → dataclassy
├── cli.py           # entry pointy procesů
├── admin.py         # shipard-mail-router-admin: datové podpříkazy pro shpd-mail
└── models.py, logging_setup.py
deploy/              # packages.txt, šablony configu a lookupu, systemd unity, fstab,
                     # rspamd/local.d/ (vlastní router), letsencrypt/ (deploy hook)
scripts/             # tasks-index.py, check-sensitive.py (kopie z hlavního repa)
tests/unit/, tests/integration/, tests/fakes/
```

Mimo repo router zapisuje jen do vyjmenovaných souborů: `/etc/rspamd/local.d/`
(soubory z `deploy/rspamd/local.d/`), deploy hook certbotu
`/etc/letsencrypt/renewal-hooks/deploy/shpd-mail-postfix`, spravované klíče
`/etc/postfix/main.cf` (jen `shpd-mail postfix apply`, se zálohou), fstab
bind mount a skupinu `postfix`.

Závislosti tečou jedním směrem: `bin/shpd-mail` → `admin` / systemd;
`cli`, `admin` → procesy (`policy`, `receiver`,
`worker`, `lookup_sync`, `report`), `trace`, `stats`, `status` → `queue`, `journal`, `lookup`,
`client`, `parser`, `address` → `schema`, `models`, `config`. Procesy spolu
mluví jen přes frontu, deník a `lookup.json`, nikdy přímo.

## Klíčové konvence

- **Tři procesy záměrně** (`docs/architecture.md`): policy musí odpovídat
  okamžitě, receiver potvrzuje až po zápisu, worker dělá pomalé věci.
  Nespojovat.
- **Žádná ztráta pošty**: receiver nesmí vrátit 250 před COMMITem; chyba
  zápisu = 451 a Postfix to zkusí znovu. Lookup-sync nikdy nepřepíše
  funkční `lookup.json` neplatným obsahem.
- **Chyba deníku nezmění verdikt**: policy zapisuje do `journal.db` jen
  přes `JournalBuffer` (paměť → dávka z vlákna); selhání = event
  `journal_write_failed`, nikdy výjimka v cestě verdiktu ani čekání na disk.
- **Schéma jen přidává**: nová verze = nová položka v `MIGRATIONS`
  (`queue.py`, `journal.py`) s `ADD COLUMN` / `CREATE TABLE` / `CREATE INDEX`;
  existující sloupce se nemění ani nemažou. Test migrace z předchozí verze
  s daty (`tests/unit/test_schema.py`).
- **Hosting router nikdy nevolá** — router si stahuje (lookup-sync)
  a posílá (report, #208 D9–D14).
- **Osobní údaje zůstávají na routeru**: adresy a předměty jen v logu,
  frontě a deníku na stroji, ven nanejvýš agregované počty (#208 D3, D4).
  Předmět ani obsah se do deníku nezapisují; obsah zprávy vypisuje jedině
  `queue show --eml`.
- **Tokeny**: do logů, dokumentace ani výpisů CLI nikdy celá hodnota,
  jen prefix (`shpd_ak_abcd…`).
- **Logy** jsou JSON do journalu, jeden záznam na řádek s `event=<název>`;
  názvy eventů jsou anglicky a stabilní — správce na ně grepuje
  (`docs/operations.md` → Logy). Nový event zapiš do té tabulky.
- **`shpd-mail` je bash** a musí fungovat bez venv (`install`, `doctor`,
  `logs`, `--help`); co potřebuje data, patří do `admin.py`. Celý skript
  je ve funkcích s `main "$@"` na posledním řádku — `upgrade` přepisuje
  skript, který zrovna běží. `shellcheck` bez nálezů.
- **Config** se validuje jen v `config.check()`; nová volba = klíč ve
  schématu `config.py`, default, šablona `deploy/config.example.yaml`.
- **Jazyk**: dokumentace, tasky a commity česky; identifikátory, log eventy
  a komentáře v kódu anglicky.
- **Commity** s prefixem typu a oblasti a číslem issue
  (`feat(cli): … #208`). **Push jen na výslovný pokyn.**
- **Testy proti serveru** jen se zdrojem dat s třídou `free` vývojového
  serveru — doručení zprávy je zápis do zdroje dat. Nikdy alfa ani stroj
  s reálnou poštou.
- **Veřejné texty** bez reálných zdrojů dat, firem, osob a adres; jen
  syntetické (`firma-xyz`, `test-test-test-test`).

## Příkazy pro vývoj

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest                    # všechny testy
.venv/bin/pytest tests/unit/test_address.py -q   # cíleně
.venv/bin/ruff check .
.venv/bin/shellcheck bin/shpd-mail .githooks/pre-commit
git config core.hooksPath .githooks # pre-commit: citlivé údaje + tasks-index
python3 scripts/tasks-index.py      # po změně hlavičky **Stav:**
```

Na stroji (`sudo` stačí, CLI se přepne pod uživatele služby):

```bash
sudo shpd-mail status               # verze, git hash, unity, fronta, lookup
sudo shpd-mail doctor               # OK / WARN / FAIL
sudo shpd-mail lookup show firma-xyz+faktury@shipard.email
sudo shpd-mail trace alice@example.org --since 7d   # dorazila zpráva?
sudo shpd-mail queue list --state dead_letter
sudo shpd-mail logs -f
sudo shpd-mail upgrade --dry-run
```

Instalace a upgrade jen z klonu v `/opt/shipard-mail-router/src`. Ověřovat
na čistém kontejneru Ubuntu 26.04 LTS, nikdy na stroji s reálnou poštou.

### Testovací server a zdroj dat — `CLAUDE.local.md`

**Na začátku session přečti `CLAUDE.local.md` v kořeni checkoutu, pokud
existuje.** Je negitovaný (vzor `CLAUDE.local.example.md`) a popisuje stroj
vývojáře: kde je testovací server pro ověření (instalace, upgrade,
Postfix, `shpd-mail`) a který zdroj dat s třídou `free` smíš použít pro
zkoušky doručení. Ověření z „Hotovo když“ tasku na něm dělej sám, bez
ptaní. Když soubor chybí, ověření na serveru vynech a řekni to.
Konkrétní adresy strojů a id zdrojů dat do commitovaných souborů nepiš.

## Otevřené úkoly

`tasks/` — pořadí etap podle #208 D8:

1. ~~`tasks/standard-compliance.md` — soulad se standardem a CLI `shpd-mail`~~
   (hotovo; zbývá převod testovací instance podle `deploy/README.md` §8)
2. ~~`tasks/receipt-journal.md` — deník příjmu, `trace`, verby fronty (D3)~~
   (hotovo)
3. ~~`tasks/hosting-report.md` — report stavu a denních počtů do hostingu (D4, D9–D14)~~
   (hotovo)
4. ~~`tasks/antispam-postfix.md` — antispam, antivir a správa Postfixu (D7, D15–D22)~~
   (hotovo; nasazení s doménou `shpd.cz` zbývá — člověk s chatem)
5. ~~`tasks/legacy-delivery.md` — doručení do starého Shipardu (D6, D23–D29)~~
   (hotovo; záznamy `legacy` z hostingu čekají na evidenci starých zdrojů dat, D28)
