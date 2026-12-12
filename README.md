# shipard-mail-router

Mail-router pro [Shipard](https://shipard.com). Přijímá poštu pro zdroje
dat (`<zdroj dat>[+|--<schránka>]@<doména>`) z Postfixu přes LMTP,
příjemce ověřuje proti lookup tabulce (policy server) a zprávy doručuje
do zdrojů dat přes HTTP API — Nového Shipardu (`POST
/api/v1/_mail/incoming`) nebo starého Shipardu (`POST /papi/mailRouter`,
surové `.eml`); kam která adresa patří, říká `target` v lookupu. Mezi
příjmem a doručením stojí SQLite fronta s retry a dead letterem — výpadek
serveru poštu neztratí.

```
Internet → Postfix(:25)
             ├─(check_policy_service)→ policy server ─┐
             └─(lmtp)────────────────→ LMTP receiver  │  lookup.json
                                         │            │
                                         ↓            │
                                       queue.db ←─────┘
                                         │
                                         ↓ poll
                                       worker ──HTTP──→ shpd (target: shpd)
                                              └─HTTP──→ starý Shipard (target: legacy)
```

## Instalace

Na čistém Ubuntu 26.04 LTS:

```bash
sudo apt-get install -y git
sudo git clone https://github.com/shipard/mail-router /opt/shipard-mail-router/src && sudo /opt/shipard-mail-router/src/bin/shpd-mail install
```

`install` je idempotentní a službu nestartuje — na konci vypíše další
kroky (config, `shpd-mail postfix apply` pro `main.cf`, start). Pak už jen `sudo shpd-mail
<verb>`: `status`, `doctor`, `upgrade`, `logs`, `stats`, … (`--help`).

Podrobně: [`deploy/README.md`](deploy/README.md).

## Odkazy

- [`docs/README.md`](docs/README.md) — index dokumentace (architektura, runbook, troubleshooting)
- [`CLAUDE.md`](CLAUDE.md) — pro vývojáře a agenty: kontrakty vůči `shpd`, konvence, příkazy
- [`tasks/`](tasks/README.md) — zadání a jejich stav
- Standard komponenty: `shipard:docs/services.md`; design: [#208](https://github.com/shipard/shipard/issues/208)

## Vývoj

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest && .venv/bin/ruff check . && .venv/bin/shellcheck bin/shpd-mail
git config core.hooksPath .githooks
```

## Licence

MIT — viz [`LICENSE`](LICENSE).
