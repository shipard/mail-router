# Shipard mail-router — CLAUDE.md

## Projekt

Runtime služba, která přijímá poštu pro zdroje dat Shipardu
(`<zdroj dat>[+|--<schránka>]@<doména>`) a doručuje ji do nich přes HTTP
API. Python 3.11+, `aiosmtpd` (LMTP), `httpx`, `pyyaml`; Postfix před ní,
SQLite fronta mezi příjmem a doručením. Standard komponenty:
`shipard:docs/services.md` (runtime služba, kap. 2–9, 12–13).

Design issue: [#208](https://github.com/shipard/shipard/issues/208)
v hlavním repu (D1–D8); souvisí #191 D11, D15 (ostrý provoz pošty).

## Vztah k `shpd` — kontrakty

Kontrakty žijí **v hlavním repu**, tady se nekopírují a nemění:

| Kontrakt | Kde | Co v něm je |
|---|---|---|
| Doručení zprávy | `shipard:docs/mail/api-contract.md` (verze 2.0) | `POST /api/v1/_mail/incoming`, pole, odpovědi, idempotence (`X-Idempotency-Key`) |
| Lookup zdrojů dat | `shipard:docs/hosting.md` §5.3 | `GET /_hosting/mail/lookup` (klíč routeru `shpd_hk_`, ETag) → tvar `lookup.json` |
| Provoz s hostingem | `shipard:docs/operations/mail-router.md` | řádek routeru, klíč, lookup-sync, backfill tokenů |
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
| `docs/architecture.md` | tři procesy, adresy, idempotence, retry a dead letter, durabilita |
| `docs/operations.md` | runbook správce: health check, fronta, replay, rotace tokenu, zálohy, logy (`event=…`) |
| `docs/troubleshooting.md` | známé chyby (sockety v chrootu Postfixu, sandbox systemd, stožené mounty) |
| `deploy/README.md` | nasazení na čistý kontejner, Postfix, TLS |
| `tasks/` | zadání; `tasks/phase1.md` = původní MVP |

## Architektura

```
mail_router/
├── policy.py        # policy server Postfixu (verdikt RCPT, jen lookup, žádná síť)
├── receiver.py      # LMTP receiver → zápis do fronty, 250 až po COMMIT
├── worker.py        # fronta → parser → client, backoff, dead letter, upozornění
├── queue.py         # SQLite fronta (WAL, BEGIN IMMEDIATE, idempotence)
├── address.py       # rozbor adresy <zdroj dat>[+|--<schránka>]@doména
├── lookup.py        # lookup.json s reloadem podle mtime
├── lookup_sync.py   # oneshot: lookup z hostingu, validace, atomický zápis
├── parser.py        # MIME → ParsedEmail
├── client.py        # HTTP klient /_mail/incoming
├── alerts.py        # e-mailová upozornění s throttlingem
├── config.py        # config.yaml → dataclassy
├── cli.py           # entry pointy procesů a admin podpříkazy
└── models.py, logging_setup.py
deploy/              # systemd unity, příklad main.cf, fstab, šablony configu
tests/unit/, tests/integration/, tests/fakes/
```

Závislosti tečou jedním směrem: `cli` → procesy (`policy`, `receiver`,
`worker`, `lookup_sync`) → `queue`, `lookup`, `client`, `parser`,
`address` → `models`, `config`. Procesy spolu mluví jen přes frontu
a `lookup.json`, nikdy přímo.

## Klíčové konvence

- **Tři procesy záměrně** (`docs/architecture.md`): policy musí odpovídat
  okamžitě, receiver potvrzuje až po zápisu, worker dělá pomalé věci.
  Nespojovat.
- **Žádná ztráta pošty**: receiver nesmí vrátit 250 před COMMITem; chyba
  zápisu = 451 a Postfix to zkusí znovu. Lookup-sync nikdy nepřepíše
  funkční `lookup.json` neplatným obsahem.
- **Hosting router nikdy nevolá** — router si stahuje (lookup-sync)
  a v dalších etapách posílá (telemetrie, #208 D4).
- **Osobní údaje zůstávají na routeru**: adresy a předměty jen v logu
  a frontě na stroji, ven nanejvýš agregované počty (#208 D3, D4).
- **Tokeny**: do logů, dokumentace ani výpisů CLI nikdy celá hodnota,
  jen prefix (`shpd_ak_abcd…`).
- **Logy** jsou JSON do journalu, jeden záznam na řádek s `event=<název>`;
  názvy eventů jsou anglicky a stabilní — správce na ně grepuje
  (`docs/operations.md` → Logy). Nový event zapiš do té tabulky.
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
```

Na stroji (dnes, než vznikne `shpd-mail` — viz otevřené úkoly):

```bash
sudo -u shipard-mail-router /opt/shipard-mail-router/venv/bin/shipard-mail-router-admin stats
journalctl -u 'shipard-mail-router*' -f
```

## Otevřené úkoly

`tasks/` — pořadí etap podle #208 D8:

1. `tasks/standard-compliance.md` — soulad se standardem a CLI `shpd-mail`
2. deník příjmu, `trace`, verby fronty (D3)
3. telemetrie do hostingu (D4)
4. nasazení s doménou `shpd.cz` a antispam (D7)
5. doručení do starého Shipardu (D6)
