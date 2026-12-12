# Tasks — pracovní zadání pro Claude Code

Každý soubor je samostatný úkol pro jednu Claude Code session, případně
PRD větší fáze. Tasky se po dokončení **nemažou** — jsou historickým
záznamem designu a rozhodnutí. Když narazíš na nesoulad mezi taskem
a kódem, věř kódu (kód je živý, task je momentka).

Zkrácená kopie konvencí z `shipard:tasks/README.md`. Design mail-routeru
se rozhoduje v issue [#208](https://github.com/shipard/shipard/issues/208)
hlavního repa; čísla rozhodnutí (D…) a upřesnění v taskách (U…) na ně
navazují.

---

<!-- STAV:BEGIN — generováno scripts/tasks-index.py, needituj ručně -->

## Stav

Celkem 8 tasků: **naplánováno** 1 · **hotovo** 7.

Zdroj pravdy je řádek `**Stav:**` v hlavičce každého tasku; tato
tabulka je generovaná (`scripts/tasks-index.py`). Hotové tasky se
nevypisují — níže je jen to, co není dokončené.

| Task | Stav | Poznámka |
|------|------|----------|
| `legacy-delivery.md` | naplánováno |  |

<!-- STAV:END -->

## Index

| Task | Co |
|---|---|
| [`phase1.md`](phase1.md) | MVP: policy, receiver, worker, SQLite fronta |
| [`standard-compliance.md`](standard-compliance.md) | #208 etapa 1 — soulad se standardem, CLI `shpd-mail` |
| [`receipt-journal.md`](receipt-journal.md) | #208 etapa 2 — deník příjmu, `trace`, verby fronty (D3) |
| [`systemd-target-wants.md`](systemd-target-wants.md) | zastavení workeru nesmí zastavit příjem (`Wants=` v targetu) |
| [`hosting-report.md`](hosting-report.md) | #208 etapa 3 — report stavu a denních počtů do hostingu (D9–D14) |
| [`antispam-postfix.md`](antispam-postfix.md) | #208 etapa 4 — rspamd a ClamAV, `shpd-mail postfix check\|apply`, policy ve fázi DATA, TLS a DNS v `doctor` (D15–D22) |
| [`venv-python-upgrade.md`](venv-python-upgrade.md) | venv po upgradu Pythonu v OS — `status`, `doctor`, `install` a `upgrade` ho poznají a opraví |
| [`legacy-delivery.md`](legacy-delivery.md) | #208 etapa 5 — doručení do starého Shipardu, `target` v lookupu (D23–D29) |

---

## Konvence

### Hlavička se stavem

Každý task má hned za nadpisem H1 řádek:

```
**Stav:** hotovo
**Stav:** částečně — krátká poznámka, co zbývá
**Stav:** naplánováno — krátká poznámka
**Stav:** zrušeno — proč
```

Tento řádek je **zdroj pravdy**; souhrn nahoře se z něj generuje:

```bash
python3 scripts/tasks-index.py          # přegeneruje souhrn
python3 scripts/tasks-index.py --check  # jen ověří (pre-commit hook)
```

**Poslední krok každé implementace je aktualizace hlavičky tasku**, ve
stejném commitu jako kód.

### Pojmenování souborů

- Fázové PRD `<oblast>-phase<N>.md`, jednorázové úkoly popisným
  kebab-case (`standard-compliance.md`).
- Jen ASCII, bez diakritiky.

### Struktura

Task má cíl, výchozí stav, upřesnění (U…), „Co je potřeba udělat“,
„Mimo rozsah“ a check-list „Hotovo když“. Otevřené otázky na konci; po
rozhodnutí `## Rozhodnutí k designu (potvrzená)` s `✓` u každého bodu.

### Citlivé údaje

Repozitář je veřejný. Tasky, dokumentace, testy ani commit messages
nesmí obsahovat reálné zdroje dat (ID ani názvy), firmy, osoby, e-mailové
adresy, tokeny ani id záznamů — jen syntetické příklady (`firma-xyz`,
`test-test-test-test`).

`pre-commit` hook spouští `scripts/check-sensitive.py` (kopie z hlavního
repa): hlídá vzor ID zdroje dat a vlastní termíny z `.git/sensitive-terms`
(mimo git, jeden termín na řádek). Hook se v klonu zapíná jednou:

```bash
git config core.hooksPath .githooks
python3 scripts/check-sensitive.py --all   # audit celého stromu
```

### Odkazy do jiných repozitářů

Prefix `<projekt>:cesta` podle mapy projektů v `shipard:tasks/README.md`
— `shipard:docs/services.md`, `mail_router:tasks/phase1.md`.
